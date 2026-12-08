"""Tests for self-calibration extensions of RoomPresenceModel."""
import pytest

from custom_components.threadsense.core.model import (
    MAX_QUIET_SHARE,
    RoomPresenceModel,
)


def _calibrated_model(**kwargs) -> RoomPresenceModel:
    """Model with a small empty baseline and an occupied reference."""
    m = RoomPresenceModel(room_id="r", min_baseline=5, **kwargs)
    m.request_capture("empty")
    for _ in range(5):
        m.update(0.1, eligible=True)
    m.complete_capture()
    m.request_capture("occupied")
    for _ in range(5):
        m.update(0.8, eligible=True)
    m.complete_capture()
    return m


# -- learn_occupied -----------------------------------------------------------

def test_learn_occupied_rejects_unknown_kind():
    m = _calibrated_model()
    with pytest.raises(ValueError):
        m.learn_occupied(0.5, kind="bogus")


def test_learn_occupied_blocked_during_capture():
    m = RoomPresenceModel(room_id="r", min_baseline=3)
    m.request_capture("empty")
    assert m.learn_occupied(0.9, kind="active") is False


@pytest.mark.parametrize("bad", [None, True, "x", -0.1, 1.5, float("nan")])
def test_learn_occupied_rejects_invalid_values(bad):
    m = _calibrated_model()
    before = len(m._occupied)
    assert m.learn_occupied(bad, kind="active") is False
    assert len(m._occupied) == before


def test_learn_occupied_active_appends_value_and_kind():
    m = _calibrated_model()
    n = len(m._occupied)
    assert m.learn_occupied(0.7, kind="active",
                            link_evidence=(("l1", 0.5),)) is True
    assert len(m._occupied) == n + 1
    assert m._occupied[-1] == 0.7
    assert m._occupied_kinds[-1] == "active"
    assert list(m._occupied_kinds) == ["active"] * (n + 1)


def test_learn_occupied_quiet_respects_share_cap():
    m = RoomPresenceModel(room_id="r", min_baseline=4)
    # Seed the occupied reference with active samples only.
    for _ in range(4):
        assert m.learn_occupied(0.9, kind="active") is True
    # Quiet share cap: (q+1)/(n+1) must stay <= MAX_QUIET_SHARE.
    accepted = 0
    for _ in range(20):
        if m.learn_occupied(0.4, kind="quiet"):
            accepted += 1
    quiet = sum(1 for k in m._occupied_kinds if k == "quiet")
    total = len(m._occupied)
    assert quiet == accepted
    # Prospective rule (q+1)/(n+1) <= .5 with 4 active seeds admits exactly 4.
    assert accepted == 4
    assert quiet / total <= MAX_QUIET_SHARE


def test_quiet_share_cap_exact_boundary():
    m = RoomPresenceModel(room_id="r", min_baseline=1)
    assert m.learn_occupied(0.9, kind="active") is True
    # (0+1)/(1+1) = 0.5 -> not > 0.5 -> accepted
    assert m.learn_occupied(0.4, kind="quiet") is True
    # (1+1)/(2+1) = 0.667 -> rejected
    assert m.learn_occupied(0.4, kind="quiet") is False


def test_quiet_never_bootstraps_empty_reference():
    m = RoomPresenceModel(room_id="r", min_baseline=3)
    # First sample quiet: (0+1)/(0+1) = 1.0 > 0.5 -> refused.
    assert m.learn_occupied(0.4, kind="quiet") is False
    assert m.learn_occupied(0.9, kind="active") is True
    assert m.learn_occupied(0.4, kind="quiet") is True  # 1/3 <= .5


def test_occupied_kinds_stay_in_sync_on_maxlen_eviction():
    m = RoomPresenceModel(room_id="r", baseline_window=4, min_baseline=1)
    # i5's quiet sample is refused by the share cap; the deque must still
    # mirror _occupied exactly (same length, same order, same eviction).
    for i in range(6):
        m.learn_occupied(0.5 + i * 0.01, kind="quiet" if i % 2 else "active")
    assert len(m._occupied) == 4
    assert len(m._occupied_kinds) == 4
    assert list(m._occupied_kinds) == ["quiet", "active", "quiet", "active"]


# -- calibration_stats --------------------------------------------------------

def test_calibration_stats_counts():
    m = _calibrated_model()
    stats = m.calibration_stats()
    assert stats["empty_samples"] == 5
    assert stats["occupied_samples"] == 5
    assert stats["occupied_active_samples"] == 5
    assert stats["occupied_quiet_samples"] == 0
    assert stats["baseline_ready"] is True
    assert stats["occupied_reference_ready"] is True
    assert stats["committed_empty_windows"] == 0
    m.learn_occupied(0.4, kind="quiet")
    stats = m.calibration_stats()
    assert stats["occupied_quiet_samples"] == 1
    assert stats["occupied_active_samples"] == 5


# -- learn_empty auto_calibration path ----------------------------------------

def test_learn_empty_requires_away_flag_by_default():
    m = _calibrated_model()
    assert m.learn_empty(0.1) is False


def test_learn_empty_auto_calibration_source():
    m = _calibrated_model()
    # In-band sample accepted without away mode via the explicit path.
    assert m.learn_empty(0.1, source="auto_calibration") is True
    assert m.learn_empty(0.1) is False  # default path still gated


def test_learn_empty_rejects_unknown_source():
    m = _calibrated_model()
    with pytest.raises(ValueError):
        m.learn_empty(0.1, source="bogus")


def test_auto_calibration_respects_drift_bound():
    m = RoomPresenceModel(room_id="r", min_baseline=5)
    m.request_capture("empty")
    for _ in range(30):
        m.update(0.1, eligible=True)
    m.complete_capture()
    # Sustained far-out samples trip the drift bound even via auto path.
    for _ in range(30):
        assert m.learn_empty(0.9, source="auto_calibration") is False
    assert m.baseline_drift_suspect is True


# -- committed window bookkeeping ---------------------------------------------

def test_note_committed_window_counts_per_label():
    m = _calibrated_model()
    m.note_committed_window("empty")
    m.note_committed_window("occupied_quiet")
    stats = m.calibration_stats()
    assert stats["committed_empty_windows"] == 1
    assert stats["committed_occupied_windows"] == 1


def test_note_committed_window_rejects_unknown_label():
    m = _calibrated_model()
    with pytest.raises(ValueError):
        m.note_committed_window("bogus")


def test_pending_link_weights_gated_on_committed_windows():
    m = RoomPresenceModel(room_id="r", baseline_window=6, min_baseline=4,
                          on_polls=0, off_hold_seconds=0)
    m.request_capture("empty")
    for _ in range(4):
        m.update(0.2, eligible=True,
                 link_evidence=(("flat", 0.0), ("useful", 0.0)))
    m.complete_capture()
    m.request_capture("occupied")
    for _ in range(4):
        m.update(0.5, eligible=True,
                 link_evidence=(("flat", 0.0), ("useful", 0.5)))
    m.complete_capture()
    first = m.pending_link_weights
    assert first == {"flat": 0.2}
    # Without new committed windows the cached proposal is returned.
    assert m.pending_link_weights == first
    # Only an empty window is not enough: both kinds must arrive.
    m.note_committed_window("empty")
    assert m.pending_link_weights == first
    m.note_committed_window("occupied_active")
    # Marks advanced -> recompute (same inputs -> same proposal).
    assert m.pending_link_weights == first


def test_reset_clears_calibration_bookkeeping():
    m = _calibrated_model()
    m.note_committed_window("empty")
    m.learn_occupied(0.4, kind="quiet")
    m.reset()
    stats = m.calibration_stats()
    assert stats["committed_empty_windows"] == 0
    assert stats["occupied_quiet_samples"] == 0
    assert len(m._occupied_kinds) == 0


# -- persistence ---------------------------------------------------------------

def test_occupied_kinds_roundtrip():
    m = _calibrated_model()
    m.learn_occupied(0.4, kind="quiet")
    data = m.to_dict()
    assert data["occupied_kinds"][-1] == "quiet"
    restored = RoomPresenceModel.from_dict(data)
    assert list(restored._occupied_kinds)[-1] == "quiet"
    assert len(restored._occupied_kinds) == len(restored._occupied)


def test_occupied_kinds_missing_or_mismatched_defaults_to_active():
    m = _calibrated_model()
    data = m.to_dict()
    del data["occupied_kinds"]
    restored = RoomPresenceModel.from_dict(data)
    assert list(restored._occupied_kinds) == ["active"] * len(restored._occupied)
    bad = m.to_dict() | {"occupied_kinds": ["quiet"]}
    restored2 = RoomPresenceModel.from_dict(bad)
    assert list(restored2._occupied_kinds) == ["active"] * len(restored2._occupied)


def test_manual_capture_kinds_are_active():
    m = _calibrated_model()
    assert set(m._occupied_kinds) == {"active"}
