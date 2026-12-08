"""Tests for the per-room quarantine buffer."""
from datetime import UTC, datetime, timedelta

import pytest

from custom_components.threadsense.core.calibration_buffer import (
    BufferTuning,
    CommittedWindow,
    QuarantineBuffer,
    empty_bootstrap_satisfied,
    isolated_rooms,
)
from custom_components.threadsense.core.calibration_labels import (
    EMPTY,
    OCCUPIED_ACTIVE,
    OCCUPIED_QUIET,
    UNKNOWN,
    LabelDecision,
)

T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
DEC_EMPTY = LabelDecision(EMPTY, "house_away")
DEC_EMPTY_MANUAL = LabelDecision(EMPTY, "manual")
DEC_ACTIVE = LabelDecision(OCCUPIED_ACTIVE, "room_active")
DEC_QUIET = LabelDecision(OCCUPIED_QUIET, "closed_room_motion")
DEC_UNKNOWN = LabelDecision(UNKNOWN, "no_evidence")


def _tuning(**overrides) -> BufferTuning:
    base = {"quarantine_delay": timedelta(minutes=30),
            "min_window_empty": timedelta(minutes=10),
            "min_window_occupied": timedelta(minutes=3),
            "transition_trim": timedelta(minutes=1),
            "max_gap": timedelta(minutes=5),
            "confirm_tolerance": timedelta(minutes=15),
            "max_samples": 100,
            "contamination_rank": 0.8,
            "contamination_fraction": 0.2}
    base.update(overrides)
    return BufferTuning(**base)


def _feed(buffer, decision, values, start=T0, step=timedelta(seconds=30)):
    for i, value in enumerate(values):
        buffer.add(start + i * step, decision, value,
                   link_evidence=(("link-a", value),))


def _friendly() -> BufferTuning:
    """Tuning under which a ~15 min empty window commits cleanly."""
    return _tuning(transition_trim=timedelta(0),
                   min_window_empty=timedelta(minutes=5))


def _closed_empty(buffer, *, confirmed=False, minutes=20):
    """Build one closed empty window ending ~T0+minutes on ``buffer``."""
    _feed(buffer, DEC_EMPTY, [0.1] * 30, start=T0)
    # A non-None value is required: None returns before the label check.
    buffer.add(T0 + timedelta(minutes=minutes), DEC_UNKNOWN, 0.0)
    if confirmed:
        buffer.confirm(EMPTY, T0 + timedelta(minutes=minutes))
    return buffer


# -- add() basics ------------------------------------------------------------

def test_naive_and_regressing_timestamps_rejected():
    buffer = QuarantineBuffer("r")
    with pytest.raises(ValueError):
        buffer.add(datetime(2026, 1, 1), DEC_EMPTY, 0.1)
    buffer.add(T0, DEC_EMPTY, 0.1)
    with pytest.raises(ValueError):
        buffer.add(T0 - timedelta(seconds=1), DEC_EMPTY, 0.1)
    buffer.add(T0, DEC_EMPTY, 0.1)  # equal is allowed


def test_none_value_is_ignored_and_closes_nothing():
    buffer = QuarantineBuffer("r")
    buffer.add(T0, DEC_EMPTY, 0.1)
    buffer.add(T0 + timedelta(seconds=30), DEC_EMPTY, None)
    buffer.add(T0 + timedelta(seconds=60), DEC_EMPTY, 0.1)
    assert buffer.stored_samples == 2
    assert buffer.pending_windows == 1


def test_unknown_label_closes_window_without_storing():
    buffer = QuarantineBuffer("r")
    _feed(buffer, DEC_EMPTY, [0.1] * 5)
    buffer.add(T0 + timedelta(minutes=3), DEC_UNKNOWN, 0.9)
    assert buffer.stored_samples == 5
    assert buffer.pending_windows == 1  # closed window waits for quarantine


def test_label_or_reason_change_splits_windows():
    buffer = QuarantineBuffer("r")
    _feed(buffer, DEC_EMPTY, [0.1] * 4)
    _feed(buffer, DEC_ACTIVE, [0.8] * 4, start=T0 + timedelta(minutes=3))
    assert buffer.pending_windows == 2  # closed empty + open active
    buffer.add(T0 + timedelta(minutes=7), DEC_UNKNOWN, 0.0)
    assert buffer.pending_windows == 2  # two closed windows now


def test_max_gap_closes_open_window():
    buffer = QuarantineBuffer("r", _tuning(max_gap=timedelta(minutes=2)))
    buffer.add(T0, DEC_EMPTY, 0.1)
    buffer.add(T0 + timedelta(minutes=3), DEC_EMPTY, 0.1)
    assert buffer.pending_windows == 2  # gap split into two windows


def test_max_samples_eviction_drops_oldest_samples():
    buffer = QuarantineBuffer("r", _tuning(max_samples=10))
    _feed(buffer, DEC_EMPTY, [0.1] * 8)
    _feed(buffer, DEC_ACTIVE, [0.9] * 8, start=T0 + timedelta(minutes=5))
    # 16 samples stored, cap 10 -> the 6 oldest (empty) samples are evicted.
    assert buffer.stored_samples == 10
    assert buffer.pending_windows == 2  # shrunken empty window + open active


def test_overflow_emptied_window_counts_rejected():
    # A closed window fully evicted by overflow is counted once.
    buffer = QuarantineBuffer("r", _tuning(max_samples=4))
    _feed(buffer, DEC_EMPTY, [0.1] * 3, start=T0)
    buffer.add(T0 + timedelta(minutes=1), DEC_UNKNOWN, 0.0)  # close window
    _feed(buffer, DEC_ACTIVE, [0.9] * 4, start=T0 + timedelta(minutes=2))
    # stored=7 > 4: evict oldest -> the 3-sample empty window empties.
    assert buffer.rejected.get("overflow") == 1
    assert buffer.stored_samples == 4


# -- confirm / invalidate -----------------------------------------------------

def test_confirm_marks_newest_matching_window_within_tolerance():
    buffer = QuarantineBuffer("r", _friendly())
    _closed_empty(buffer, confirmed=False)
    # Last sample is T0+14.5min; confirm 14 min later is inside tolerance.
    buffer.confirm(EMPTY, T0 + timedelta(minutes=28, seconds=30))
    windows = buffer.pop_ready(T0 + timedelta(hours=2),
                               empty_baseline=[0.1] * 30)
    assert any(w.label == EMPTY for w in windows)


def test_confirm_outside_tolerance_does_nothing():
    buffer = QuarantineBuffer("r", _friendly())
    _closed_empty(buffer)
    last_sample = T0 + timedelta(minutes=14, seconds=30)
    buffer.confirm(EMPTY, last_sample + timedelta(minutes=16))
    windows = buffer.pop_ready(T0 + timedelta(hours=2),
                               empty_baseline=[0.1] * 30)
    assert windows == []
    assert buffer.rejected.get("unconfirmed") == 1


def test_confirm_only_targets_newest_unconfirmed():
    buffer = QuarantineBuffer("r", _friendly())
    _closed_empty(buffer)  # window A closed
    # second empty window B closed later
    _feed(buffer, DEC_EMPTY, [0.1] * 30,
          start=T0 + timedelta(minutes=25))
    buffer.add(T0 + timedelta(minutes=40), DEC_UNKNOWN, 0.0)
    # Confirm just after B's last sample (T0+39.5min) only.
    buffer.confirm(EMPTY, T0 + timedelta(minutes=40))
    ready = buffer.pop_ready(T0 + timedelta(hours=3),
                             empty_baseline=[0.1] * 30)
    assert len(ready) == 1
    assert ready[0].start > T0 + timedelta(minutes=20)


def test_invalidate_drops_all_windows_of_label_only():
    buffer = QuarantineBuffer("r")
    _feed(buffer, DEC_EMPTY, [0.1] * 5)
    buffer.add(T0 + timedelta(minutes=3), DEC_UNKNOWN, 0.0)
    _feed(buffer, DEC_ACTIVE, [0.9] * 8, start=T0 + timedelta(minutes=4))
    buffer.add(T0 + timedelta(minutes=9), DEC_UNKNOWN, 0.0)
    buffer.invalidate(EMPTY, "away_contradicted")
    assert buffer.stored_samples == 8
    assert buffer.rejected == {"away_contradicted": 1}
    ready = buffer.pop_ready(T0 + timedelta(hours=2))
    assert len(ready) == 1 and ready[0].label == OCCUPIED_ACTIVE


def test_invalidate_open_window_counts_too():
    buffer = QuarantineBuffer("r")
    _feed(buffer, DEC_EMPTY, [0.1] * 5)
    buffer.invalidate(EMPTY, "isolated_room")
    assert buffer.stored_samples == 0
    assert buffer.pending_windows == 0
    assert buffer.rejected == {"isolated_room": 1}


# -- pop_ready ---------------------------------------------------------------

def test_pop_ready_waits_for_quarantine():
    buffer = QuarantineBuffer("r", _friendly())
    _closed_empty(buffer, confirmed=True)
    end = T0 + timedelta(minutes=14, seconds=30)
    early = end + timedelta(minutes=29)
    assert buffer.pop_ready(early, empty_baseline=[0.1] * 30) == []
    late = end + timedelta(minutes=31)
    windows = buffer.pop_ready(late, empty_baseline=[0.1] * 30)
    assert len(windows) == 1
    assert buffer.pop_ready(late, empty_baseline=[0.1] * 30) == []


def test_stale_open_window_is_closed_by_pop_ready():
    buffer = QuarantineBuffer("r", _tuning(quarantine_delay=timedelta(0),
                                          min_window_empty=timedelta(0),
                                          transition_trim=timedelta(0)))
    _feed(buffer, DEC_EMPTY_MANUAL, [0.1] * 30)
    # No close event; the open window's last sample is > max_gap old.
    windows = buffer.pop_ready(T0 + timedelta(hours=1))
    assert len(windows) == 1
    assert windows[0].label == EMPTY


def test_empty_window_requires_confirmation_unless_manual():
    buffer = QuarantineBuffer("r", _tuning(transition_trim=timedelta(0),
                                          min_window_empty=timedelta(minutes=5)))
    _feed(buffer, DEC_EMPTY, [0.1] * 30)
    buffer.add(T0 + timedelta(minutes=20), DEC_UNKNOWN, 0.0)
    assert buffer.pop_ready(T0 + timedelta(hours=2),
                            empty_baseline=[0.1] * 30) == []
    assert buffer.rejected.get("unconfirmed") == 1


def test_manual_empty_window_needs_no_confirmation():
    buffer = QuarantineBuffer("r", _tuning(transition_trim=timedelta(0),
                                          min_window_empty=timedelta(minutes=5)))
    _feed(buffer, DEC_EMPTY_MANUAL, [0.1] * 30)
    buffer.add(T0 + timedelta(minutes=20), DEC_UNKNOWN, 0.0)
    windows = buffer.pop_ready(T0 + timedelta(hours=2),
                               empty_baseline=[0.1] * 30)
    assert len(windows) == 1 and windows[0].reason == "manual"


def test_occupied_windows_need_no_confirmation():
    buffer = QuarantineBuffer("r", _tuning(min_window_occupied=timedelta(minutes=2)))
    _feed(buffer, DEC_ACTIVE, [0.9] * 10)
    buffer.add(T0 + timedelta(minutes=6), DEC_UNKNOWN, 0.0)
    windows = buffer.pop_ready(T0 + timedelta(hours=1))
    assert len(windows) == 1 and windows[0].label == OCCUPIED_ACTIVE


def test_closed_room_motion_reason_requires_confirmation():
    buffer = QuarantineBuffer("r", _tuning(min_window_occupied=timedelta(minutes=2)))
    _feed(buffer, DEC_QUIET, [0.4] * 10)
    buffer.add(T0 + timedelta(minutes=6), DEC_UNKNOWN, 0.0)
    assert buffer.pop_ready(T0 + timedelta(hours=1)) == []
    assert buffer.rejected.get("unconfirmed") == 1


def test_transition_trim_removes_edge_samples():
    tuning = _tuning(transition_trim=timedelta(minutes=2),
                     min_window_empty=timedelta(minutes=5),
                     quarantine_delay=timedelta(0))
    buffer = QuarantineBuffer("r", tuning)
    # 20 min of samples every 30 s; trim removes first/last 2 min.
    _feed(buffer, DEC_EMPTY_MANUAL, [0.1] * 40)
    buffer.add(T0 + timedelta(minutes=20), DEC_UNKNOWN, 0.0)
    windows = buffer.pop_ready(T0 + timedelta(hours=1),
                               empty_baseline=[0.1] * 30)
    assert len(windows) == 1
    window = windows[0]
    assert window.start == T0 + timedelta(minutes=2)
    assert window.end == T0 + timedelta(minutes=17, seconds=30)
    assert len(window.values) == 32


def test_too_short_empty_window_rejected():
    buffer = QuarantineBuffer("r", _tuning(min_window_empty=timedelta(minutes=10),
                                          transition_trim=timedelta(0)))
    _feed(buffer, DEC_EMPTY_MANUAL, [0.1] * 10)  # 4.5 min span
    buffer.add(T0 + timedelta(minutes=5), DEC_UNKNOWN, 0.0)
    assert buffer.pop_ready(T0 + timedelta(hours=1),
                            empty_baseline=[0.1] * 30) == []
    assert buffer.rejected.get("too_short") == 1


def test_first_empty_window_needs_double_length():
    tuning = _tuning(min_window_empty=timedelta(minutes=10),
                     transition_trim=timedelta(0))
    buffer = QuarantineBuffer("r", tuning)
    # 12 min span: enough with baseline, not enough for bootstrap (x2).
    _feed(buffer, DEC_EMPTY_MANUAL, [0.1] * 25)
    buffer.add(T0 + timedelta(minutes=13), DEC_UNKNOWN, 0.0)
    assert buffer.pop_ready(T0 + timedelta(hours=1)) == []
    assert buffer.rejected.get("too_short") == 1
    # Same window with a baseline present commits.
    buffer2 = QuarantineBuffer("r2", tuning)
    _feed(buffer2, DEC_EMPTY_MANUAL, [0.1] * 25)
    buffer2.add(T0 + timedelta(minutes=13), DEC_UNKNOWN, 0.0)
    windows = buffer2.pop_ready(T0 + timedelta(hours=1),
                                empty_baseline=[0.1] * 30)
    assert len(windows) == 1


def test_occupied_window_too_short_rejected():
    buffer = QuarantineBuffer("r", _tuning(min_window_occupied=timedelta(minutes=5)))
    _feed(buffer, DEC_ACTIVE, [0.9] * 6)  # 2.5 min
    buffer.add(T0 + timedelta(minutes=4), DEC_UNKNOWN, 0.0)
    assert buffer.pop_ready(T0 + timedelta(hours=1)) == []
    assert buffer.rejected.get("too_short") == 1


# -- contamination ------------------------------------------------------------

def _contaminated_buffer(values):
    tuning = _tuning(transition_trim=timedelta(0),
                     min_window_empty=timedelta(minutes=5))
    buffer = QuarantineBuffer("r", tuning)
    _feed(buffer, DEC_EMPTY_MANUAL, values)
    buffer.add(T0 + timedelta(minutes=20), DEC_UNKNOWN, 0.0)
    return buffer


def test_contamination_rank_rejects_occupied_looking_empty():
    # Baseline ~0.1; window values ~0.9 rank above contamination_rank.
    buffer = _contaminated_buffer([0.9] * 30)
    windows = buffer.pop_ready(T0 + timedelta(hours=1),
                               empty_baseline=[0.1] * 40)
    assert windows == []
    assert buffer.rejected.get("looks_occupied") == 1


def test_clean_empty_window_passes_contamination():
    buffer = _contaminated_buffer([0.1, 0.12, 0.08] * 10)
    windows = buffer.pop_ready(T0 + timedelta(hours=1),
                               empty_baseline=[0.1] * 40)
    assert len(windows) == 1


def test_boundary_fraction_rejects():
    tuning = _tuning(transition_trim=timedelta(0),
                     min_window_empty=timedelta(minutes=5),
                     contamination_fraction=0.2)
    buffer = QuarantineBuffer("r", tuning)
    # Half the values above the boundary (>20% allowed) -> reject.
    _feed(buffer, DEC_EMPTY_MANUAL, [0.05] * 15 + [0.9] * 15)
    buffer.add(T0 + timedelta(minutes=20), DEC_UNKNOWN, 0.0)
    windows = buffer.pop_ready(T0 + timedelta(hours=1),
                               empty_baseline=[0.05] * 40,
                               occupied_boundary=0.5)
    assert windows == []
    assert buffer.rejected.get("looks_occupied") == 1


def test_nearer_occupied_reference_rejects():
    buffer = QuarantineBuffer("r", _tuning(
        transition_trim=timedelta(0), min_window_empty=timedelta(minutes=5)))
    # Mixed baseline (median 0.25) keeps ranks mid-range; window values sit
    # clearly nearer the occupied reference median (0.33) than the baseline.
    _feed(buffer, DEC_EMPTY_MANUAL, [0.35] * 30)
    buffer.add(T0 + timedelta(minutes=20), DEC_UNKNOWN, 0.0)
    baseline = [0.1] * 20 + [0.4] * 20
    windows = buffer.pop_ready(T0 + timedelta(hours=1),
                               empty_baseline=baseline,
                               occupied_reference=[0.33] * 20)
    assert windows == []
    assert buffer.rejected.get("nearer_occupied") == 1


def test_contamination_skipped_without_baseline():
    buffer = _contaminated_buffer([0.9] * 30)
    # No baseline -> bootstrap rules only, no contamination check. But the
    # doubled min length applies; 20 min span >= 2*5min passes.
    windows = buffer.pop_ready(T0 + timedelta(hours=1))
    assert len(windows) == 1


def test_occupied_windows_never_contamination_checked():
    buffer = QuarantineBuffer("r", _tuning(min_window_occupied=timedelta(minutes=2)))
    _feed(buffer, DEC_ACTIVE, [0.99] * 10)
    buffer.add(T0 + timedelta(minutes=6), DEC_UNKNOWN, 0.0)
    windows = buffer.pop_ready(T0 + timedelta(hours=1),
                               empty_baseline=[0.0] * 40,
                               occupied_boundary=0.5,
                               occupied_reference=[0.0] * 10)
    assert len(windows) == 1


# -- helpers ------------------------------------------------------------------

def test_isolated_rooms():
    assert isolated_rooms({}) == set()
    assert isolated_rooms({"a": 0.9}) == set()
    assert isolated_rooms({"a": 0.9, "b": 0.7}) == set()  # b not <= low
    assert isolated_rooms({"a": 0.9, "b": 0.5, "c": 0.4}) == {"a"}
    assert isolated_rooms({"a": 0.9, "b": 0.5, "c": 0.9}) == set()  # two high
    assert isolated_rooms({"a": 0.7, "b": 0.5}) == set()  # none >= high


def test_empty_bootstrap_satisfied_needs_two_days():
    w1 = CommittedWindow(EMPTY, "house_away",
                         T0, T0 + timedelta(minutes=10), (0.1,) * 3, ())
    w2 = CommittedWindow(OCCUPIED_ACTIVE, "room_active",
                         T0 + timedelta(days=1), T0 + timedelta(days=1, minutes=5),
                         (0.9,) * 3, ())
    assert empty_bootstrap_satisfied([w1]) is False
    same_day = CommittedWindow(EMPTY, "house_away",
                               T0 + timedelta(hours=5),
                               T0 + timedelta(hours=5, minutes=10),
                               (0.1,) * 3, ())
    assert empty_bootstrap_satisfied([w1, same_day]) is False
    other_day = CommittedWindow(EMPTY, "house_away",
                                T0 + timedelta(days=1),
                                T0 + timedelta(days=1, minutes=10),
                                (0.1,) * 3, ())
    assert empty_bootstrap_satisfied([w1, w2, other_day]) is True


def test_committed_window_carries_link_evidence():
    buffer = QuarantineBuffer("r", _tuning(transition_trim=timedelta(0),
                                          min_window_occupied=timedelta(0)))
    buffer.add(T0, DEC_ACTIVE, 0.9, link_evidence=(("l1", 0.4), ("bad", "x")))
    buffer.add(T0 + timedelta(seconds=30), DEC_ACTIVE, 0.8)
    buffer.add(T0 + timedelta(minutes=2), DEC_UNKNOWN, 0.0)
    windows = buffer.pop_ready(T0 + timedelta(hours=1))
    assert windows[0].link_evidence[0] == (("l1", 0.4),)
    assert windows[0].link_evidence[1] == ()
