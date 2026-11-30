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
    m = RoomPresenceModel(room_id="r", min_baseline=5, threshold=0.55)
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
    m = RoomPresenceModel(room_id="r")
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


def test_drift_track_follows_slow_drift_in_both_directions():
    from statistics import median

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
        assert abs(median(m._baseline) - level) < 0.05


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
    m = RoomPresenceModel(room_id="r", min_baseline=5, threshold=0.55)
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
    assert "occupied_reference" in out["evidence"]
    assert "weak_reference_separation" in out["evidence"]
    assert m.last_eval["reference_separation"] is not None
    assert m.last_eval["reference_separation"] < 1.0


def test_small_reference_gap_still_scores_occupied():
    # Regression: the scoring distance floor must match the aggregate's real
    # spread (~0.05), not the drift floor (0.2). With the old floor a value
    # sitting exactly on the occupied reference scored ~0.53 -> clear.
    m = RoomPresenceModel(room_id="r", min_baseline=5, threshold=0.55)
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


def test_drift_track_never_absorbs_occupied_like_values():
    # Regression: the drift band (~±0.1 absolute) is wider than the
    # empty/occupied gap, so occupied-level values used to ratchet the empty
    # baseline upward until both references collapsed (kitchen: separation
    # 0.57 -> 0.085, score pinned at 0.5).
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
    # 0.48 sits inside the drift band but is closer to the occupied median.
    for _ in range(10):
        m.update(0.48, eligible=True)
    assert list(m._baseline) == before
    # And a value closer to empty still tracks normally.
    for _ in range(3):
        m.update(0.42, eligible=True)
    assert len(m._baseline) == len(before) + 3


def test_capture_kind_roundtrip():
    m = RoomPresenceModel(room_id="r", min_baseline=3)
    m.request_capture("occupied")
    for _ in range(3):
        m.update(0.8, eligible=True)
    m.complete_capture()
    m2 = RoomPresenceModel.from_dict(m.to_dict())
    assert m2.occupied_reference_ready
    assert len(m2._baseline) == 0  # occupied capture never fills empty baseline


def test_recalibration_appends_session_samples_instead_of_wiping():
    # A new measurement session extends the reference; the rolling window
    # slides old samples out naturally instead of resetting to zero.
    m = RoomPresenceModel(room_id="r", min_baseline=5)
    m.request_capture("empty")
    for _ in range(5):
        m.update(0.02, eligible=True)
    m.complete_capture()
    m.request_capture("empty")
    for _ in range(5):
        m.update(0.4, eligible=True)
    m.complete_capture()
    assert list(m._baseline) == [0.02] * 5 + [0.4] * 5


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
    # Mid-session the old baseline is still intact and scoring continues
    # against it only after commit; the buffer holds new samples separately.
    for _ in range(3):
        m.update(0.4, eligible=True)
    assert list(m._baseline) == [0.02] * 5
    assert len(m._capture_buffer) == 3
    m.complete_capture()
    assert list(m._baseline) == [0.02] * 5 + [0.4] * 3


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
    # Value at the baseline median -> logit -1 -> probability ~0.269.
    assert ev["score_logit"] == -1.0
    assert 0.26 < out["probability"] < 0.28

    # An ineligible update clears the eval instead of showing stale numbers.
    m.update(None, eligible=False)
    assert m.last_eval is None


def test_label_hysteresis_requires_consecutive_polls_to_flip():
    m = RoomPresenceModel(room_id="r", min_baseline=5, threshold=0.55,
                          hysteresis_polls=3)
    m.request_capture()
    for _ in range(60):
        m.update(0.02, eligible=True)
    m.complete_capture()
    # The first scored poll adopts its candidate immediately.
    assert m.update(0.9, eligible=True)["label"] == "occupied"
    # Two clear polls are not enough to flip the label back.
    assert m.update(0.02, eligible=True)["label"] == "occupied"
    assert m.update(0.02, eligible=True)["label"] == "occupied"
    assert m.update(0.02, eligible=True)["label"] == "clear"
    # Symmetric on the way back up: single occupied polls stay clear.
    assert m.update(0.9, eligible=True)["label"] == "clear"
    assert m.update(0.9, eligible=True)["label"] == "clear"
    assert m.update(0.9, eligible=True)["label"] == "occupied"
    # The raw probability is still reported every poll, ungated.
    assert m.last_eval["candidate_label"] == "occupied"


def test_capture_learns_per_link_weights_and_resets_scores():
    # Links that discriminate empty from occupied earn weight; a link that
    # shows the same evidence in both captures is damped to the floor. The
    # aggregate score scale changes with the weights, so the score references
    # are honestly reset and recalibration is required.
    m = RoomPresenceModel(room_id="r", min_baseline=5, threshold=0.55)
    m.request_capture("empty")
    for _ in range(30):
        m.update(0.1, eligible=True,
                 link_evidence=(("a", 0.05), ("b", 0.30)))
    m.complete_capture()
    assert m.state == "ready"
    assert m.link_weights == {}

    m.request_capture("occupied")
    for _ in range(30):
        m.update(0.5, eligible=True,
                 link_evidence=(("a", 0.60), ("b", 0.30)))
    m.complete_capture()
    assert m.state == "learning"
    assert m.last_reason == "link_weights_updated_recalibrate"
    weights = m.link_weights
    assert weights["a"] == 1.0
    assert weights["b"] == 0.2
    # Per-link evidence stats survive the score reset (they are
    # weight-independent), so recalibration relearns stable weights.
    assert len(m._link_empty["a"]) == 30
    assert len(m._link_occupied["a"]) == 30

    m.request_capture("empty")
    for _ in range(30):
        m.update(0.1, eligible=True,
                 link_evidence=(("a", 0.05), ("b", 0.30)))
    m.complete_capture()
    assert m.state == "ready"
    assert m.link_weights["b"] == 0.2
    assert len(m._link_empty["a"]) == 60


def test_link_weights_are_frozen_after_first_learning():
    # Regression: weights were re-derived from the still-growing per-link
    # stats on every capture completion. A material drift wiped the score
    # references again, trapping the room in a recalibration loop.
    m = RoomPresenceModel(room_id="r", min_baseline=5, threshold=0.55)
    m.request_capture("empty")
    for _ in range(30):
        m.update(0.1, eligible=True,
                 link_evidence=(("a", 0.05), ("b", 0.30)))
    m.complete_capture()
    m.request_capture("occupied")
    for _ in range(30):
        m.update(0.5, eligible=True,
                 link_evidence=(("a", 0.60), ("b", 0.30)))
    m.complete_capture()
    # First weight learning resets the references exactly once.
    assert m.state == "learning"
    assert m.last_reason == "link_weights_updated_recalibrate"
    weights = dict(m.link_weights)
    assert weights

    # The recalibration round must commit normally even though the per-link
    # stats — and therefore a fresh weight estimate — would now differ.
    m.request_capture("empty")
    for _ in range(30):
        m.update(0.1, eligible=True,
                 link_evidence=(("a", 0.9), ("b", 0.3)))
    m.complete_capture()
    assert m.state == "ready"
    assert m.last_reason == "empty_capture_complete"
    assert m.link_weights == weights

    m.request_capture("occupied")
    for _ in range(30):
        m.update(0.5, eligible=True,
                 link_evidence=(("a", 0.9), ("b", 0.3)))
    m.complete_capture()
    assert m.state == "ready"
    assert m.last_reason == "occupied_capture_complete"
    assert m.link_weights == weights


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
    assert "10 minutes" in needs["instruction"]

    recal = capture_status({"state": "learning",
                            "last_reason": "link_weights_updated_recalibrate"})
    assert recal["status"] == "Recalibration needed"
    assert recal["last_capture_result"] == "recalibration_required"
    assert "repeat" in recal["instruction"].lower() or "Repeat" in recal["instruction"]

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
        "stale_after": -2, "hysteresis_polls": "x",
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
    assert m.stale_after == 1
    assert m.hysteresis_polls == 3
    assert list(m._baseline) == [0.1, 0.2]
    assert list(m._occupied) == [0.9]
    assert m._capture_remaining == 0
    assert m._hysteresis_count == 0
    assert m.link_weights == {"b": 1.0}
    assert m.last_reason == "x" * 200


def test_from_dict_falls_back_on_corrupt_scalars():
    m = RoomPresenceModel.from_dict({
        "room_id": "r", "baseline_window": "junk", "min_baseline": None,
        "quality_gate": "bad", "stale_after": [], "state": 42})
    assert m.baseline_window == 120
    assert m.min_baseline == 30
    assert m.quality_gate == 0.5
    assert m.state == "learning"
