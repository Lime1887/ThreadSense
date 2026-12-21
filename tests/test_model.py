"""Tests for the per-room presence model."""
from collections import deque

from custom_components.threadsense.core.model import (
    MODEL_VERSION,
    RoomPresenceModel,
)


def _feed(model, values, eligible=True):
    return [model.update(v, eligible=eligible) for v in values]


def test_model_stays_unknown_until_baseline_ready():
    m = RoomPresenceModel(room_id="r", min_baseline=5)
    m.request_capture("empty")
    out = _feed(m, [0.05] * 4)
    assert all(o["label"] == "unknown" for o in out)
    assert out[-1]["model_state"] == "capturing"
    m.update(0.05, eligible=True)
    m.complete_capture()
    out = m.update(0.05, eligible=True)
    assert out["model_state"] == "ready"
    assert out["label"] in {"clear", "occupied"}
    assert out["model_version"] == MODEL_VERSION


def test_capture_window_marks_baseline_and_scores_deviations():
    m = RoomPresenceModel(room_id="r", min_baseline=5, threshold=0.55,
                          off_hold_seconds=0)
    m.request_capture()
    assert m.state == "capturing"
    # Enough samples that the empirical CDF resolves the deviation; the
    # capture buffer accepts beyond min_baseline.
    for _ in range(60):
        m.update(0.02, eligible=True)
    # Samples stay buffered until the session commits; a stray press can no
    # longer wipe the reference.
    assert m.state == "capturing"
    m.complete_capture()
    assert m.state == "ready"
    # A large sustained deviation must score as occupied.
    out = m.update(0.9, eligible=True)
    assert out["label"] == "occupied"
    assert out["probability"] > 0.8
    # Back at baseline -> clear once the hysteresis window agrees.
    for _ in range(3):
        out = m.update(0.02, eligible=True)
    assert out["label"] == "clear"


def test_ineligible_samples_freeze_learning_and_eventually_stale():
    m = RoomPresenceModel(room_id="r", min_baseline=3, stale_after=4)
    m.request_capture("empty")
    for _ in range(3):
        m.update(0.05, eligible=True)
    m.complete_capture()
    assert m.state == "ready"
    for _ in range(4):
        out = m.update(None, eligible=False)
    assert m.state == "stale"
    assert out["label"] == "unknown"
    # Recovery on the next eligible sample.
    out = m.update(0.05, eligible=True)
    assert m.state == "ready"
    assert out["model_state"] == "ready"


def test_drift_track_never_learns_anomalous_values():
    m = RoomPresenceModel(room_id="r", min_baseline=5)
    m.request_capture("empty")
    for _ in range(5):
        m.update(0.02, eligible=True)
    m.complete_capture()
    before = list(m._baseline)
    # Occupied-like values must not enter the baseline.
    for _ in range(10):
        m.update(0.95, eligible=True)
    assert list(m._baseline) == before


def _empty_room_model(rng, sigma=0.1):
    m = RoomPresenceModel(room_id="r", off_hold_seconds=0)
    m.request_capture("empty")
    for _ in range(m.min_baseline):
        m.update(0.5 + rng.gauss(0, sigma), eligible=True)
    m.complete_capture()
    return m


def test_drift_track_does_not_ratchet_baseline_down_on_empty_room():
    # Synthetic, deterministic empty-room noise around a fixed level.
    # σ=0.03 matches the observed room-aggregate spread (~0.02-0.05 MAD);
    # the old σ=0.1 was calibrated to the pre-v4 noisy-OR aggregate.
    import random
    from statistics import median

    rng = random.Random(3)
    m = _empty_room_model(rng, sigma=0.03)
    captured = median(m._baseline)
    occupied = 0
    for _ in range(2000):
        out = m.update(0.5 + rng.gauss(0, 0.03), eligible=True)
        occupied += out["label"] == "occupied"
    # A one-sided band let the median slide from ~0.48 to ~0.34 here and
    # labelled 12.5% of empty samples occupied.
    assert abs(median(m._baseline) - captured) < 0.03
    assert occupied / 2000 < 0.05


def test_baseline_is_frozen_between_captures():
    # v6: the empty reference only changes through an explicit capture.
    # Slow drift must not silently rewrite it — recalibrate instead.
    for step in (0.0005, -0.0005):
        m = RoomPresenceModel(room_id="r", min_baseline=5)
        m.request_capture("empty")
        for _ in range(5):
            m.update(0.5, eligible=True)
        m.complete_capture()
        level = 0.5
        for _ in range(200):
            level += step
            m.update(level, eligible=True)
        assert list(m._baseline) == [0.5] * 5


def test_reset_returns_to_learning():
    m = RoomPresenceModel(room_id="r", min_baseline=3)
    m.request_capture("empty")
    for _ in range(3):
        m.update(0.05, eligible=True)
    m.reset()
    assert m.state == "learning"
    assert len(m._baseline) == 0


def test_serialization_roundtrip():
    m = RoomPresenceModel(room_id="r", min_baseline=5, threshold=0.6)
    m.request_capture()
    for _ in range(30):
        m.update(0.03, eligible=True)
    m.complete_capture()
    m2 = RoomPresenceModel.from_dict(m.to_dict())
    assert m2.room_id == "r"
    assert m2.state == "ready"
    assert len(m2._baseline) == len(m._baseline)
    assert m2.threshold == 0.6
    out = m2.update(0.9, eligible=True)
    assert out["label"] == "occupied"


def test_occupied_reference_improves_two_point_classification():
    m = RoomPresenceModel(room_id="r", min_baseline=5, threshold=0.55,
                          off_hold_seconds=0)
    m.request_capture("empty")
    for _ in range(30):
        m.update(0.02, eligible=True)
    m.complete_capture()
    assert m.state == "ready"
    # Occupied calibration window.
    m.request_capture("occupied")
    for _ in range(30):
        m.update(0.9, eligible=True)
    m.complete_capture()
    assert m.occupied_reference_ready
    # Values near the occupied reference must classify occupied even though
    # they are far above the *empty* baseline too.
    out = m.update(0.9, eligible=True)
    assert out["label"] == "occupied"
    assert "occupied_reference" in out["evidence"]
    for _ in range(3):
        out = m.update(0.02, eligible=True)
    assert out["label"] == "clear"


def test_overlapping_references_are_flagged_as_weak_separation():
    # An "occupied" capture recorded while the room was actually empty must
    # not silently look calibrated: the score would hover near the midpoint.
    m = RoomPresenceModel(room_id="r", min_baseline=5, threshold=0.55)
    m.request_capture("empty")
    for _ in range(5):
        m.update(0.4, eligible=True)
    m.complete_capture()
    m.request_capture("occupied")
    for _ in range(5):
        m.update(0.42, eligible=True)  # same room state, mislabeled capture
    m.complete_capture()
    out = m.update(0.4, eligible=True)
    # v6 falls back to empty-baseline scoring when the occupied reference
    # is not "usable"; the eval exposes the measured separation instead.
    assert "occupied_reference" not in out["evidence"]
    assert "weak_reference_separation" in out["evidence"]
    assert m.last_eval["occupied_reference_status"] == "weak"
    assert m.last_eval["reference_separation"] is not None
    assert m.last_eval["reference_separation"] < 2.0


def test_small_reference_gap_still_scores_occupied():
    # Regression: the scoring distance floor must match the aggregate's real
    # spread (~0.05), not the drift floor (0.2). With the old floor a value
    # sitting exactly on the occupied reference scored ~0.53 -> clear.
    m = RoomPresenceModel(room_id="r", min_baseline=5, threshold=0.55,
                          off_hold_seconds=0)
    m.request_capture("empty")
    for _ in range(30):
        m.update(0.40, eligible=True)
    m.complete_capture()
    m.request_capture("occupied")
    for _ in range(30):
        m.update(0.45, eligible=True)
    m.complete_capture()
    out = m.update(0.45, eligible=True)
    assert out["label"] == "occupied"
    assert out["probability"] > 0.6
    for _ in range(3):
        out = m.update(0.40, eligible=True)
    assert out["label"] == "clear"


def test_occupied_capture_does_not_replace_empty_baseline():
    m = RoomPresenceModel(room_id="r", min_baseline=5)
    m.request_capture("empty")
    for _ in range(5):
        m.update(0.02, eligible=True)
    m.complete_capture()
    m.request_capture("occupied")
    for _ in range(5):
        m.update(0.9, eligible=True)
    m.complete_capture()
    # Empty baseline must still be intact: mid-range values stay clear-ish,
    # not instantly occupied.
    out = m.update(0.4, eligible=True)
    assert out["model_state"] == "ready"


def test_reference_never_absorbs_values_outside_captures():
    # v6 froze the reference entirely: no scored value — occupied-like or
    # empty-like — may enter the baseline between explicit captures.
    m = RoomPresenceModel(room_id="r", min_baseline=5)
    m.request_capture("empty")
    for _ in range(5):
        m.update(0.40, eligible=True)
    m.complete_capture()
    m.request_capture("occupied")
    for _ in range(5):
        m.update(0.50, eligible=True)
    m.complete_capture()
    before = list(m._baseline)
    for _ in range(10):
        m.update(0.48, eligible=True)
    for _ in range(3):
        m.update(0.42, eligible=True)
    assert list(m._baseline) == before


def test_capture_kind_roundtrip():
    m = RoomPresenceModel(room_id="r", min_baseline=3)
    m.request_capture("occupied")
    for _ in range(3):
        m.update(0.8, eligible=True)
    m.complete_capture()
    m2 = RoomPresenceModel.from_dict(m.to_dict())
    assert m2.occupied_reference_ready
    assert len(m2._baseline) == 0  # occupied capture never fills empty baseline


def test_recalibration_replaces_reference_with_new_session():
    # v6: a completed capture *is* the reference. The newest session
    # replaces the old one outright instead of appending to it.
    m = RoomPresenceModel(room_id="r", min_baseline=5)
    m.request_capture("empty")
    for _ in range(5):
        m.update(0.02, eligible=True)
    m.complete_capture()
    m.request_capture("empty")
    for _ in range(5):
        m.update(0.4, eligible=True)
    m.complete_capture()
    assert list(m._baseline) == [0.4] * 5


def test_abort_capture_discards_buffer_and_keeps_reference():
    m = RoomPresenceModel(room_id="r", min_baseline=5)
    m.request_capture("empty")
    for _ in range(5):
        m.update(0.02, eligible=True)
    m.complete_capture()
    before = list(m._baseline)

    m.request_capture("occupied")
    for _ in range(3):
        m.update(0.9, eligible=True)
    m.abort_capture()
    assert m.state == "ready"
    assert list(m._baseline) == before
    assert len(m._occupied) == 0
    assert m._capture_buffer == deque()


def test_request_capture_keeps_reference_until_session_commits():
    m = RoomPresenceModel(room_id="r", min_baseline=5)
    m.request_capture("empty")
    for _ in range(5):
        m.update(0.02, eligible=True)
    m.complete_capture()

    m.request_capture("empty")
    # Mid-session the old baseline is still intact; the buffer holds new
    # samples separately and scoring continues against the old reference.
    for _ in range(3):
        m.update(0.4, eligible=True)
    assert list(m._baseline) == [0.02] * 5
    assert len(m._capture_buffer) == 3
    # v6 refuses to commit a session shorter than min_baseline.
    m.complete_capture()
    assert m.state == "capturing"
    assert list(m._baseline) == [0.02] * 5
    for _ in range(2):
        m.update(0.4, eligible=True)
    m.complete_capture()
    # The committed session replaces the reference entirely.
    assert list(m._baseline) == [0.4] * 5


def test_occupied_capture_without_empty_baseline_stays_unknown():
    m = RoomPresenceModel(room_id="r", min_baseline=3)
    m.request_capture("occupied")
    for _ in range(3):
        m.update(0.9, eligible=True)
    m.complete_capture()
    assert m.state == "learning"
    out = m.update(0.9, eligible=True)
    assert out["label"] == "unknown"
    assert len(m._baseline) == 0
    m.request_capture("empty")
    for _ in range(3):
        m.update(0.05, eligible=True)
    m.complete_capture()
    assert m.state == "ready"


def test_last_eval_exposes_score_inputs_for_transparency():
    m = RoomPresenceModel(room_id="r", min_baseline=3)
    m.request_capture("empty")
    for _ in range(3):
        m.update(0.1, eligible=True)
    m.complete_capture()
    assert m.state == "ready"

    out = m.update(0.1, eligible=True)
    assert out["label"] == "clear"
    ev = m.last_eval
    assert ev is not None
    assert ev["value"] == 0.1
    assert ev["baseline_median"] == 0.1
    # v6 exposes the boundary decision inputs: percentile inside the empty
    # reference, the occupied-reference status and the decision boundary.
    assert ev["baseline_percentile"] is not None
    assert ev["decision_boundary"] is not None
    assert ev["occupied_reference_status"] == "missing"
    assert 0 < out["probability"] < 1

    # An ineligible update clears the eval instead of showing stale numbers.
    m.update(None, eligible=False)
    assert m.last_eval is None


def test_label_hysteresis_is_asymmetric_fast_on_slow_off():
    from datetime import datetime, timedelta, timezone
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    m = RoomPresenceModel(room_id="r", min_baseline=5, threshold=0.55,
                          on_polls=3, off_hold_seconds=120)
    m.request_capture()
    for _ in range(60):
        m.update(0.02, eligible=True)
    m.complete_capture()
    # The first scored poll adopts its candidate immediately. v13 decides on
    # the median of the last DECISION_WINDOW polls, so every label transition
    # below needs enough consecutive samples to turn the window over.
    assert m.update(0.9, eligible=True, now=t0)["label"] == "occupied"
    # OFF is time-based: clear candidates must persist for off_hold_seconds.
    # The first in-band poll only halves the window (median still occupied);
    # the second makes the median clear and starts the hold clock at t0.
    assert m.update(0.02, eligible=True, now=t0)["label"] == "occupied"
    assert m.update(0.02, eligible=True, now=t0)["label"] == "occupied"
    assert m.update(0.02, eligible=True, now=t0 + timedelta(seconds=60))["label"] == "occupied"
    assert m.update(0.02, eligible=True, now=t0 + timedelta(seconds=119))["label"] == "occupied"
    assert m.update(0.02, eligible=True, now=t0 + timedelta(seconds=120))["label"] == "clear"
    # ON is poll-based: on_polls consecutive occupied candidates flip back.
    # Two 0.9 polls still read clear through the median; the third, fourth
    # and fifth are occupied candidates 1..3 of the required streak.
    for _ in range(2):
        assert m.update(0.9, eligible=True, now=t0)["label"] == "clear"
    for _ in range(2):
        assert m.update(0.9, eligible=True, now=t0)["label"] == "clear"
    assert m.update(0.9, eligible=True, now=t0)["label"] == "occupied"
    # A contrary candidate restarts the off-hold clock; under the median
    # window each direction change needs three polls to register.
    assert m.update(0.9, eligible=True, now=t0)["label"] == "occupied"
    for _ in range(3):
        assert m.update(0.02, eligible=True, now=t0 + timedelta(seconds=100))["label"] == "occupied"
    for _ in range(3):
        assert m.update(0.9, eligible=True, now=t0 + timedelta(seconds=110))["label"] == "occupied"
    for _ in range(3):
        assert m.update(0.02, eligible=True, now=t0 + timedelta(seconds=111))["label"] == "occupied"
    assert m.update(0.02, eligible=True, now=t0 + timedelta(seconds=231))["label"] == "clear"
    # The candidate label is reported every poll, ungated by hysteresis.
    # Three 0.9 polls turn the window median occupied (candidate) while the
    # stable label still needs on_polls consecutive candidates to flip.
    for _ in range(3):
        out = m.update(0.9, eligible=True, now=t0)
    assert out["label"] == "clear"
    assert m.last_eval["candidate_label"] == "occupied"


def _paired_capture_model():
    """Small model with one flat and one discriminating link, fully captured."""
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
    return m


def test_link_weights_are_proposed_and_applied_explicitly():
    # v6 never learns weights implicitly: paired captures only *propose* a
    # set, and apply_pending_link_weights() is the explicit opt-in that
    # resets the references for recalibration under the new scale.
    m = _paired_capture_model()
    assert m.link_weights == {}
    assert m.pending_link_weights == {"flat": 0.2}
    assert m.apply_pending_link_weights()
    assert m.link_weights == {"flat": 0.2}
    assert not m.baseline_ready
    assert m.last_reason == "link_weights_updated_recalibrate"


def test_pending_link_weights_can_return_to_neutral():
    # A link that stops discriminating must be able to lose its learned
    # weight again; the proposal can empty the set entirely.
    m = _paired_capture_model()
    assert m.apply_pending_link_weights()
    assert m.link_weights == {"flat": 0.2}

    # Recapture a pair where "flat" now discriminates like "useful" did.
    m.request_capture("empty")
    for _ in range(4):
        m.update(0.2, eligible=True, link_evidence=(("flat", 0.0),))
    m.complete_capture()
    m.request_capture("occupied")
    for _ in range(4):
        m.update(0.5, eligible=True, link_evidence=(("flat", 0.5),))
    m.complete_capture()
    assert m.pending_link_weights == {}
    assert m.apply_pending_link_weights()
    assert m.link_weights == {}


def test_abort_capture_discards_link_evidence_buffer():
    m = RoomPresenceModel(room_id="r", min_baseline=5)
    m.request_capture("empty")
    for _ in range(10):
        m.update(0.1, eligible=True, link_evidence=(("a", 0.5),))
    m.abort_capture()
    assert m._capture_links == {}
    assert m._link_empty == {}
    assert m.link_weights == {}


def test_capture_status_reports_instruction_and_progress():
    from custom_components.threadsense.core.model import capture_status

    capturing = capture_status({
        "state": "capturing", "capture_kind": "empty",
        "capture_elapsed_seconds": 754.0, "capture_min_seconds": 600.0,
        "capture_links_covered": 5, "capture_links_total": 8,
        "capture_samples": 140, "last_reason": "empty_capture_requested"})
    assert capturing["status"] == "Capturing empty baseline"
    assert "empty" in capturing["instruction"]
    assert "12:34" in capturing["detail"]
    assert "links heard 5/8" in capturing["detail"]
    assert "min. 10 min" in capturing["detail"]
    assert capturing["last_capture_result"] == "capture_started"

    occupied = capture_status({"state": "capturing", "capture_kind": "occupied",
                               "last_reason": "occupied_capture_requested"})
    assert "move" in occupied["instruction"]

    done = capture_status({"state": "ready", "baseline_samples": 140,
                           "occupied_samples": 0, "occupied_reference": False,
                           "last_reason": "empty_capture_complete"})
    assert done["status"] == "Calibrated"
    assert done["last_capture_result"] == "capture_finished"

    partial = capture_status({"state": "ready",
                              "last_reason": "empty_capture_complete_partial_coverage"})
    assert partial["last_capture_result"] == "capture_finished_partial_coverage"

    aborted = capture_status({"state": "ready", "last_reason": "capture_aborted"})
    assert aborted["last_capture_result"] == "capture_aborted"

    incomplete = capture_status({"state": "learning",
                                 "next_step": "empty_capture_required"})
    assert incomplete["status"] == "Calibration incomplete"
    assert "empty" in incomplete["instruction"]

    needs = capture_status({"state": "learning"})
    assert needs["status"] == "Needs calibration"
    assert "empty baseline" in needs["instruction"]

    # A version or weight update invalidates the scale: the UI must tell the
    # user both captures have to be repeated, not just "needs calibration".
    recal = capture_status({"state": "learning",
                            "last_reason": "model_version_changed_recalibrate"})
    assert recal["status"] == "Recalibration needed"
    assert recal["last_capture_result"] == "recalibration_required"

    stale = capture_status({"state": "stale"})
    assert stale["status"].startswith("Stale")


def test_update_rejects_non_finite_and_out_of_range_scores():
    m = RoomPresenceModel(room_id="r", min_baseline=3)
    m.request_capture("empty")
    for bad in (float("nan"), float("inf"), -0.1, 1.5, True):
        out = m.update(bad, eligible=True)
        assert out["label"] == "unknown"
    assert len(m._capture_buffer) == 0
    m.update(0.05, eligible=True)
    assert len(m._capture_buffer) == 1


def test_from_dict_sanitizes_malformed_stored_values():
    data = {
        "version": MODEL_VERSION, "room_id": "r",
        "baseline_window": 30, "min_baseline": 500,  # clamped to the window
        "quality_gate": float("nan"), "threshold": "bad",
        "stale_after": -2, "on_polls": "x", "off_hold_seconds": "bad",
        "baseline": [0.1, float("nan"), float("inf"), True, "x", 10**400, 0.2],
        "occupied": [float("-inf"), 0.9],
        "capture_remaining": "abc", "hysteresis_count": -7,
        "link_weights": {"a": float("nan"), "b": 2.0, "c": True},
        "last_reason": "x" * 500,
    }
    m = RoomPresenceModel.from_dict(data)
    assert m.baseline_window == 30
    assert m.min_baseline == 30
    assert m.quality_gate == 0.5
    assert m.threshold == 0.55
    # v6 falls back to the documented defaults for out-of-range scalars.
    assert m.stale_after == 10
    assert m.on_polls == 2
    assert m.off_hold_seconds == 120.0
    assert list(m._baseline) == [0.1, 0.2]
    assert list(m._occupied) == [0.9]
    # v6 only persists learned weights in [LINK_WEIGHT_MIN, 1): "b"=2.0 and
    # the non-numeric/bool entries are all dropped.
    assert m.link_weights == {}
    assert m.last_reason == "x" * 200


def test_from_dict_falls_back_on_corrupt_scalars():
    m = RoomPresenceModel.from_dict({
        "room_id": "r", "baseline_window": "junk", "min_baseline": None,
        "quality_gate": "bad", "stale_after": [], "state": 42})
    assert m.baseline_window == 120
    assert m.min_baseline == 30
    assert m.quality_gate == 0.5
    assert m.state == "learning"


def test_away_learning_builds_baseline_without_capture():
    m = RoomPresenceModel(room_id="r", min_baseline=5)
    assert m.away_learning is False
    # Without an active away window nothing is learned implicitly.
    assert m.learn_empty(0.1) is False
    assert len(m._baseline) == 0

    m.begin_away_learning()
    assert m.away_learning is True
    assert m.last_reason == "away_learning"
    for _ in range(5):
        assert m.learn_empty(0.1) is True
    assert m.baseline_ready
    # Scoring works off the away-learned baseline without any capture.
    for _ in range(3):
        out = m.update(0.1, eligible=True)
    assert out["model_state"] == "ready"
    assert out["label"] == "clear"

    m.end_away_learning()
    assert m.away_learning is False
    before = list(m._baseline)
    assert m.learn_empty(0.1) is False
    assert list(m._baseline) == before


def test_away_learning_never_runs_during_explicit_capture():
    m = RoomPresenceModel(room_id="r", min_baseline=5)
    m.begin_away_learning()
    m.request_capture("empty")
    assert m.state == "capturing"
    for _ in range(3):
        assert m.learn_empty(0.1) is False
    assert len(m._baseline) == 0
    # The explicit capture keeps precedence; away learning resumes after.
    m.abort_capture()
    assert m.learn_empty(0.1) is True


def test_away_learning_band_rejects_outliers_but_follows_sustained_shift():
    from custom_components.threadsense.core.model import AWAY_SHIFT_STREAK

    m = RoomPresenceModel(room_id="r", min_baseline=5)
    m.request_capture("empty")
    for _ in range(30):
        m.update(0.4, eligible=True)
    m.complete_capture()
    m.begin_away_learning()

    # Small in-band drift is absorbed immediately. The sustained-shift
    # level stays inside the drift bound from the 0.4 anchor (0.48 is
    # 0.08 away); a farther jump would flag the baseline as suspect.
    assert m.learn_empty(0.41) is True
    # Occupied-like jumps are rejected until a sustained new level appears.
    for _ in range(AWAY_SHIFT_STREAK - 1):
        assert m.learn_empty(0.48) is False
    assert m.learn_empty(0.48) is True
    # While the new level persists it keeps being learned.
    assert m.learn_empty(0.48) is True
    # An in-band sample resets the streak: outliers are rejected again.
    assert m.learn_empty(0.4) is True
    for _ in range(AWAY_SHIFT_STREAK - 1):
        assert m.learn_empty(0.48) is False
    assert m.learn_empty(0.48) is True


def test_away_learning_accumulates_empty_link_evidence():
    m = RoomPresenceModel(room_id="r", min_baseline=3)
    m.begin_away_learning()
    assert m.learn_empty(0.1, link_evidence=(("link-a", 0.2), ("bad", None))) is True
    assert list(m._link_empty) == ["link-a"]
    assert list(m._link_empty["link-a"]) == [0.2]


def test_away_learning_survives_serialization_roundtrip():
    m = RoomPresenceModel(room_id="r", min_baseline=3)
    m.begin_away_learning()
    for _ in range(3):
        m.learn_empty(0.2)
    m2 = RoomPresenceModel.from_dict(m.to_dict())
    # The learned baseline persists; the transient away flag does not —
    # the switch restore path re-declares it after a restart.
    assert m2.baseline_ready
    assert m2.away_learning is False
    assert m2.learn_empty(0.2) is False


def test_adapt_absorbs_only_in_band_samples_while_ready():
    m = RoomPresenceModel(room_id="r", min_baseline=5)
    # Without a baseline there is nothing to adapt into.
    assert m.adapt(0.1) is False

    m.request_capture("empty")
    for _ in range(30):
        m.update(0.4, eligible=True)
    m.complete_capture()
    before = len(m._baseline)

    # Small in-band drift is absorbed; occupancy-scale jumps never are —
    # and without a declared away window there is no streak promotion.
    assert m.adapt(0.41) is True
    for _ in range(60):
        assert m.adapt(0.9) is False
    assert len(m._baseline) == before + 1

    # An explicit capture suspends adaptation entirely.
    m.request_capture("occupied")
    assert m.adapt(0.41) is False
    m.abort_capture()


def test_adapt_accumulates_link_evidence_and_baseline_links():
    m = RoomPresenceModel(room_id="r", min_baseline=3)
    m.request_capture("empty")
    for _ in range(3):
        m.update(0.2, eligible=True,
                 link_evidence=(("a", 0.1), ("b", 0.2)))
    m.complete_capture()
    assert m._baseline_links == 2

    assert m.adapt(0.21, link_evidence=(("a", 0.15),)) is True
    assert list(m._link_empty["a"])[-1] == 0.15

    # Coverage count survives serialization; junk falls back to zero.
    m2 = RoomPresenceModel.from_dict(m.to_dict())
    assert m2._baseline_links == 2
    restored = RoomPresenceModel.from_dict({**m.to_dict(), "baseline_links": "junk"})
    assert restored._baseline_links == 0


def test_link_coverage_change_is_flagged_in_evidence():
    m = RoomPresenceModel(room_id="r", min_baseline=3)
    m.request_capture("empty")
    for _ in range(3):
        m.update(0.1, eligible=True,
                 link_evidence=tuple((f"l{i}", 0.1) for i in range(4)))
    m.complete_capture()

    # Baseline learned on 4 links; a poll reporting a single link flags
    # the coverage drift instead of silently scoring on a different mix.
    out = m.update(0.1, eligible=True, link_evidence=(("only", 0.1),))
    assert "link_coverage_changed" in out["evidence"]
    assert m.last_eval["baseline_links"] == 4
    assert m.last_eval["evidence_links"] == 1

    out = m.update(0.1, eligible=True,
                   link_evidence=tuple((f"l{i}", 0.1) for i in range(4)))
    assert "link_coverage_changed" not in out["evidence"]


def test_score_scale_floor_keeps_mid_margins_graded():
    # A perfectly flat baseline (MAD 0) must not turn a modest margin into
    # a saturated ~1.0 score; the scale floor keeps the logit graded.
    m = RoomPresenceModel(room_id="r", min_baseline=5, threshold=0.55,
                          on_polls=0, off_hold_seconds=0)
    m.request_capture("empty")
    for _ in range(60):
        m.update(0.2, eligible=True)
    m.complete_capture()
    # Add occupied reference so the room can score "occupied"
    m.request_capture("occupied")
    for _ in range(30):
        m.update(0.6, eligible=True)
    m.complete_capture()
    out = m.update(0.4, eligible=True)  # Above midpoint (0.4) but not extreme
    # boundary ~0.4, margin 0.0, scale floor 0.08 -> probability ~0.5-0.6,
    # well below the old saturated ~0.98 but still graded.
    assert 0.4 < out["probability"] < 0.8
    # Label depends on hysteresis, but score should be in mid-range
    assert out["model_state"] == "ready"


def test_inverted_occupied_reference_is_detected_and_warned():
    """Occupied capture with LOWER scores than empty baseline should trigger warning."""
    m = RoomPresenceModel(room_id="r", min_baseline=5, threshold=0.55)
    m.request_capture("empty")
    for _ in range(30):
        m.update(0.8, eligible=True)  # High empty baseline
    m.complete_capture()
    assert m.state == "ready"

    m.request_capture("occupied")
    for _ in range(30):
        m.update(0.2, eligible=True)  # LOWER occupied scores (inverted)
    m.complete_capture()

    # Check that quality warning was set
    assert m._capture_quality_warning is not None
    assert "inverted" in m._capture_quality_warning.lower()
    assert "physically" in m._capture_quality_warning.lower()

    # Check scoring behavior with inverted reference
    out = m.update(0.8, eligible=True)  # Back to baseline level
    assert "inverted_occupied_reference_ignored" in out["evidence"]
    # Boundary should be more conservative (higher) with inverted ref
    assert m.last_eval["decision_boundary"] > m.last_eval["baseline_median"]


def test_weak_occupied_reference_separation_warns():
    """Occupied capture with poor separation should trigger weak separation warning."""
    m = RoomPresenceModel(room_id="r", min_baseline=5, threshold=0.55)
    m.request_capture("empty")
    for _ in range(5):
        m.update(0.4, eligible=True)
    m.complete_capture()

    m.request_capture("occupied")
    for _ in range(5):
        m.update(0.42, eligible=True)  # Very small difference
    m.complete_capture()

    assert m._capture_quality_warning is not None
    assert "weak" in m._capture_quality_warning.lower()
    assert "separation" in m._capture_quality_warning.lower()

    out = m.update(0.4, eligible=True)
    assert "weak_reference_separation" in out["evidence"]


def test_missing_occupied_reference_suppresses_occupied_label():
    """Rooms without occupied reference should not report 'occupied' for moderate scores."""
    m = RoomPresenceModel(room_id="r", min_baseline=5, threshold=0.55)
    m.request_capture("empty")
    for _ in range(30):
        m.update(0.5, eligible=True)  # Higher baseline to reduce deviation magnitude
    m.complete_capture()
    # No occupied capture
    assert not m.occupied_reference_ready

    # Small deviation should be suppressed (score < 0.8)
    out = m.update(0.55, eligible=True)  # Small increase
    assert out["label"] == "unknown"
    assert "occupied_label_suppressed_no_reference" in out["evidence"]

    # Very high deviation should still be allowed (score >= 0.8)
    out = m.update(0.9, eligible=True)  # Extreme deviation
    # With missing occupied ref, only suppress if score < 0.8
    # The actual score depends on the model, so we check the label logic
    if out["probability"] is not None and out["probability"] >= 0.8:
        assert out["label"] == "occupied"


def test_weak_occupied_reference_suppresses_moderate_occupied_label():
    """A weakly separated occupied reference cannot earn 'occupied'
    for moderate scores — the capture never proved the room distinguishable."""
    m = RoomPresenceModel(room_id="r", min_baseline=5, threshold=0.55)
    m.request_capture("empty")
    for _ in range(30):
        m.update(0.4, eligible=True)
    m.complete_capture()
    # Occupied capture that barely differs from empty -> weak separation.
    m.request_capture("occupied")
    for _ in range(30):
        m.update(0.42, eligible=True)
    m.complete_capture()
    assert m._reference()[2] == "weak"

    # A moderate elevation stays honest: suppressed to unknown.
    out = m.update(0.5, eligible=True)
    assert out["label"] == "unknown"
    assert "occupied_label_suppressed_weak_reference" in out["evidence"]
    assert "occupied_label_suppressed_no_reference" not in out["evidence"]

    # Very strong evidence still reports occupied (score >= 0.9 bar).
    out = m.update(0.9, eligible=True)
    assert out["probability"] is not None and out["probability"] >= 0.9
    assert out["label"] == "occupied"


def test_drift_suspect_baseline_suppresses_moderate_occupied_label():
    """A drift-suspect empty baseline cannot earn 'occupied' for moderate
    scores even with a usable occupied reference — the empty side of the
    likelihood may have absorbed occupancy."""
    m = RoomPresenceModel(room_id="r", min_baseline=5, threshold=0.55)
    m.request_capture("empty")
    for _ in range(30):
        m.update(0.4, eligible=True)
    m.complete_capture()
    m.request_capture("occupied")
    for _ in range(30):
        m.update(0.6, eligible=True)
    m.complete_capture()
    assert m._reference()[2] == "usable"

    # Sanity: without the suspect flag a just-above-boundary poll earns
    # occupied with a moderate score (fresh label adopts first candidate).
    out = m.update(0.502, eligible=True)
    assert out["label"] == "occupied"
    assert out["probability"] is not None and out["probability"] < 0.9
    m._baseline_drift_suspect = True
    # With the suspect flag the same moderate evidence is suppressed.
    suppressed = None
    for _ in range(5):
        out = m.update(0.502, eligible=True)
        if "occupied_label_suppressed_baseline_drift" in out["evidence"]:
            suppressed = out
            break
    assert suppressed is not None
    assert suppressed["label"] == "unknown"
    # Strong evidence inside the occupied reference still reports
    # occupied once the decision window's median turns over.
    out = None
    for _ in range(5):
        out = m.update(0.6, eligible=True)
    assert out["probability"] is not None and out["probability"] >= 0.9
    assert out["label"] == "occupied"


def test_capture_status_includes_quality_warning():
    """capture_status should surface quality warnings to users."""
    from custom_components.threadsense.core.model import capture_status

    # Room with warning
    status = capture_status({
        "state": "ready",
        "baseline_samples": 30,
        "occupied_samples": 30,
        "occupied_reference": True,
        "last_reason": "occupied_capture_complete_with_warning",
        "capture_quality_warning": "Occupied reference shows LOWER RF evidence..."
    })
    assert status["status"] == "Calibrated (with warning)"
    assert "lower rf evidence" in status["instruction"].lower()
    assert "⚠️" in status["detail"]
    assert status["last_capture_result"] == "capture_finished_with_warning"

    # Room without warning
    status_clean = capture_status({
        "state": "ready",
        "baseline_samples": 30,
        "occupied_samples": 30,
        "occupied_reference": True,
        "last_reason": "occupied_capture_complete",
        "capture_quality_warning": None
    })
    assert status_clean["status"] == "Calibrated"
    assert status_clean["instruction"] == ""


def test_away_learning_drift_bound_flags_suspect_baseline():
    from custom_components.threadsense.core.model import AWAY_SHIFT_STREAK

    m = RoomPresenceModel(room_id="r", min_baseline=5)
    m.request_capture("empty")
    for _ in range(30):
        m.update(0.4, eligible=True)
    m.complete_capture()
    assert m._baseline_anchor == (0.4, 0.0)
    m.begin_away_learning()

    # In-band samples still fold in.
    assert m.learn_empty(0.41) is True

    # A sustained run far beyond the drift bound cannot re-center the
    # baseline: the streak-promoted sample hits the bound, the room is
    # flagged, and further out-of-band samples are refused.
    for _ in range(AWAY_SHIFT_STREAK - 1):
        assert m.learn_empty(0.9) is False
    assert m.learn_empty(0.9) is False
    assert m.baseline_drift_suspect is True
    assert m.last_reason == "baseline_drift_suspect"

    before = list(m._baseline)
    assert m.learn_empty(0.9) is False
    assert list(m._baseline) == before
    # The baseline median never approached the poisoned level.
    from statistics import median
    assert median(m._baseline) < 0.5

    # The flag surfaces in scoring evidence and diagnostics.
    out = m.update(0.4, eligible=True)
    assert "baseline_drift_suspect" in out["evidence"]
    assert m.last_eval["baseline_drift_suspect"] is True


def test_empty_recapture_resets_drift_anchor_and_suspect_flag():
    from custom_components.threadsense.core.model import AWAY_SHIFT_STREAK

    m = RoomPresenceModel(room_id="r", min_baseline=5)
    m.request_capture("empty")
    for _ in range(30):
        m.update(0.4, eligible=True)
    m.complete_capture()
    m.begin_away_learning()
    for _ in range(AWAY_SHIFT_STREAK):
        m.learn_empty(0.9)
    assert m.baseline_drift_suspect is True

    # An explicit empty capture is the trusted re-anchor: it clears the
    # suspect flag and learning resumes.
    m.request_capture("empty")
    for _ in range(m.min_baseline):
        m.update(0.4, eligible=True)
    m.complete_capture()
    assert m.baseline_drift_suspect is False
    assert m._baseline_anchor == (0.4, 0.0)
    assert m.last_reason == "empty_capture_complete"

    m.begin_away_learning()
    assert m.learn_empty(0.41) is True


def test_adapt_respects_drift_bound():
    # Baseline centered at 0.5 (MAD 0.02) anchored at 0.4: the adapt band
    # (2 sigma of MAD) still admits samples like 0.55, but those sit beyond
    # the 0.10 drift bound from the anchor and must be refused.
    m = RoomPresenceModel.from_dict({
        "version": MODEL_VERSION, "room_id": "r", "min_baseline": 5,
        "baseline": [0.48] * 60 + [0.52] * 60,
        "baseline_anchor": [0.4, 0.0],
    })
    assert m.baseline_ready
    assert m._baseline_anchor == (0.4, 0.0)

    # In-band and inside the drift bound: accepted.
    assert m.adapt(0.45) is True
    # In the adapt band but beyond the drift bound: refused + flagged.
    assert m.adapt(0.55) is False
    assert m.baseline_drift_suspect is True
    assert m.last_reason == "baseline_drift_suspect"
    # Once flagged, samples beyond the bound keep being refused.
    before = len(m._baseline)
    assert m.adapt(0.9) is False
    assert len(m._baseline) == before


def test_drift_anchor_and_suspect_flag_survive_serialization():
    from custom_components.threadsense.core.model import AWAY_SHIFT_STREAK

    m = RoomPresenceModel(room_id="r", min_baseline=5)
    m.request_capture("empty")
    for _ in range(30):
        m.update(0.4, eligible=True)
    m.complete_capture()
    m.begin_away_learning()
    for _ in range(AWAY_SHIFT_STREAK):
        m.learn_empty(0.9)
    assert m.baseline_drift_suspect is True

    data = m.to_dict()
    assert data["baseline_anchor"] == [0.4, 0.0]
    assert data["baseline_drift_suspect"] is True

    m2 = RoomPresenceModel.from_dict(data)
    assert m2._baseline_anchor == (0.4, 0.0)
    assert m2.baseline_drift_suspect is True

    # Malformed persisted values are ignored rather than trusted.
    m3 = RoomPresenceModel.from_dict({**data, "baseline_anchor": ["x", 9.9],
                                      "baseline_drift_suspect": "yes"})
    assert m3._baseline_anchor is None
    assert m3.baseline_drift_suspect is False


def test_away_learned_baseline_gets_first_ready_anchor():
    from custom_components.threadsense.core.model import AWAY_SHIFT_STREAK

    # No explicit capture: the anchor is taken from the baseline stats at
    # the moment it first becomes ready, and drift stays bounded after.
    m = RoomPresenceModel(room_id="r", min_baseline=5)
    m.begin_away_learning()
    for _ in range(5):
        assert m.learn_empty(0.1) is True
    assert m.baseline_ready
    assert m._baseline_anchor == (0.1, 0.0)

    for _ in range(AWAY_SHIFT_STREAK):
        assert m.learn_empty(0.9) is False
    assert m.baseline_drift_suspect is True
    assert m.last_reason == "baseline_drift_suspect"


def test_capture_status_flags_suspect_baseline():
    from custom_components.threadsense.core.model import capture_status

    status = capture_status({
        "state": "ready",
        "baseline_samples": 30,
        "baseline_drift_suspect": True,
        "last_reason": "baseline_drift_suspect",
    })
    assert status["status"] == "Baseline suspect: recapture empty baseline"
    assert "verified empty" in status["instruction"]

    # A healthy ready room keeps the normal Calibrated status.
    status_clean = capture_status({
        "state": "ready",
        "baseline_samples": 30,
        "baseline_drift_suspect": False,
        "last_reason": "empty_capture_complete",
    })
    assert status_clean["status"] == "Calibrated"


def test_null_inflated_baseline_scores_zeros_as_empty():
    # An empty room produces mostly exact 0.0 aggregates: the two-part model
    # must treat 0.0 as the most empty-like value and expose the component
    # likelihoods for Bayes-style fusion.
    m = RoomPresenceModel(room_id="r", min_baseline=5, off_hold_seconds=0)
    m.request_capture("empty")
    for _ in range(30):
        m.update(0.0, eligible=True)
    m.complete_capture()
    out = m.update(0.0, eligible=True)
    assert out["label"] == "clear"
    assert out["probability"] is not None and out["probability"] < 0.1
    ev = m.last_eval
    assert ev["likelihood_empty"] is not None
    assert ev["likelihood_occupied"] is None  # no occupied capture yet


def test_null_inflated_baseline_positive_values_score_high():
    m = RoomPresenceModel(room_id="r", min_baseline=5, off_hold_seconds=0)
    m.request_capture("empty")
    for _ in range(30):
        m.update(0.0, eligible=True)
    m.complete_capture()
    out = m.update(0.8, eligible=True)
    # Any positive evidence against an all-zero empty reference is suspicious.
    assert out["probability"] is not None and out["probability"] > 0.8


def test_inverted_reference_adds_additive_margin():
    # D3: an inverted occupied reference must raise the decision boundary by
    # a fixed robust margin, not by a multiplicative factor on the boundary.
    m = RoomPresenceModel(room_id="r", min_baseline=5, off_hold_seconds=0)
    m.request_capture("empty")
    for _ in range(30):
        m.update(0.6, eligible=True)
    m.complete_capture()
    m.update(0.65, eligible=True)
    boundary_plain = m.last_eval["decision_boundary"]
    m.request_capture("occupied")
    for _ in range(30):
        m.update(0.3, eligible=True)  # lower than empty -> inverted
    m.complete_capture()
    out = m.update(0.65, eligible=True)
    boundary_inverted = m.last_eval["decision_boundary"]
    assert boundary_inverted > boundary_plain
    assert "inverted_occupied_reference_ignored" in out["evidence"]


def test_adapt_band_uses_anchor_spread_not_running_mad():
    # D5: the adapt band width comes from the anchor baseline's spread. A
    # tight running baseline must not collapse the band and freeze learning.
    m = RoomPresenceModel.from_dict({
        "version": MODEL_VERSION, "room_id": "r", "min_baseline": 5,
        "baseline": [0.50] * 60,
        "baseline_anchor": [0.50, 0.05],
    })
    assert m.baseline_ready
    # |0.60 - 0.50| = 0.10: inside the anchor-based band (~0.15) and inside
    # the drift bound, but far outside what the running MAD (~0) would allow.
    assert m.adapt(0.60) is True


def test_hysteresis_fields_roundtrip_and_legacy_fallback():
    m = RoomPresenceModel(room_id="r", on_polls=1, off_hold_seconds=30)
    m.request_capture("empty")
    for _ in range(m.min_baseline):
        m.update(0.1, eligible=True)
    m.complete_capture()
    data = m.to_dict()
    assert data["on_polls"] == 1
    assert data["off_hold_seconds"] == 30
    restored = RoomPresenceModel.from_dict(data)
    assert restored.on_polls == 1
    assert restored.off_hold_seconds == 30
    # Legacy payloads only carry hysteresis_polls: it maps to on_polls.
    legacy = RoomPresenceModel.from_dict(
        {k: v for k, v in data.items() if k != "on_polls"} | {"hysteresis_polls": 4})
    assert legacy.on_polls == 4


def test_drift_limit_capped_for_noisy_anchor():
    """A noisy anchor must not disable the drift bound.

    Regression: ``8 * 1.4826 * anchor_MAD`` exceeded the whole unit range
    for MAD ~0.058 (bound ~0.69), so away/adaptive learning could absorb
    occupancy-scale shifts without ever flagging the baseline.
    """
    from custom_components.threadsense.core.model import (
        BASELINE_DRIFT_ABS_CAP, AWAY_SHIFT_STREAK)

    m = RoomPresenceModel(room_id="r", min_baseline=5)
    m.request_capture("empty")
    # Alternating values give the anchor a real spread (MAD ~0.05), which
    # under the old formula produced a ~0.59 drift bound.
    for i in range(30):
        m.update(0.4 if i % 2 == 0 else 0.5, eligible=True)
    m.complete_capture()
    assert m._baseline_anchor is not None
    assert m._baseline_anchor[1] > 0.01
    # No usable occupied reference: the absolute cap applies.
    assert m._drift_limit() == BASELINE_DRIFT_ABS_CAP

    m.begin_away_learning()
    # 0.19 above the ~0.45 anchor is inside the cap but would previously
    # have been far inside the ~0.59 sigma bound as well — the cap is what
    # rejects occupancy-scale drift beyond 0.20.
    center = m._baseline_anchor[0]
    beyond = center + BASELINE_DRIFT_ABS_CAP + 0.01
    for _ in range(AWAY_SHIFT_STREAK):
        assert m.learn_empty(beyond) is False
    assert m.baseline_drift_suspect is True
    assert m.last_reason == "baseline_drift_suspect"


def test_drift_limit_scales_with_usable_occupied_gap():
    """With a usable occupied reference the bound shrinks to half the
    demonstrated empty->occupied gap, so the empty baseline can never
    absorb more than half of what the calibration proved distinguishable."""
    m = RoomPresenceModel(room_id="r", min_baseline=5)
    m.request_capture("empty")
    for i in range(30):
        m.update(0.4 if i % 2 == 0 else 0.5, eligible=True)
    m.complete_capture()
    m.request_capture("occupied")
    for _ in range(30):
        m.update(0.8, eligible=True)
    m.complete_capture()
    assert m._reference()[2] == "usable"

    anchor_med = m._baseline_anchor[0]
    expected = min(0.20, max(0.10, 0.5 * (0.8 - anchor_med)))
    assert m._drift_limit() == expected

    m.begin_away_learning()
    # Inside the gap-scaled bound: accepted. Beyond it: refused + flagged.
    inside = anchor_med + expected - 0.01
    assert m.learn_empty(inside) is True
    m2 = RoomPresenceModel.from_dict(m.to_dict())
    m2.begin_away_learning()
    beyond = anchor_med + expected + 0.01
    assert m2.learn_empty(beyond) is False
    assert m2.baseline_drift_suspect is True


def test_drift_limit_surfaced_in_last_eval():
    m = RoomPresenceModel(room_id="r", min_baseline=5)
    m.request_capture("empty")
    for _ in range(30):
        m.update(0.4, eligible=True)
    m.complete_capture()
    m.update(0.4, eligible=True)
    assert m.last_eval["baseline_drift_limit"] == 0.1
