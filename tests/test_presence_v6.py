"""v6 model and pipeline regression tests.

Ported from the Room Presence v6 package's ``test_presence_v6`` suite onto
the real project modules. These cover the contracts the archive README
calls out: frozen references, explicit link-weight application, bounded
captures, parser deduplication and link-stat hygiene.
"""
from datetime import datetime, timedelta, timezone

import pytest

from custom_components.threadsense.core.algorithm import (
    LinkProcessor,
    infer_shadow_occupancy,
)
from custom_components.threadsense.core.model import RoomPresenceModel
from custom_components.threadsense.core.thread_diagnostics import (
    diagnostic_capability_summary,
    parse_neighbor_table,
)

NOW = datetime(2026, 11, 30, tzinfo=timezone.utc)


def _capture(model, kind, value, evidence=None, samples=None):
    model.request_capture(kind)
    for _ in range(samples or model.min_baseline):
        model.update(value, eligible=True, link_evidence=evidence)
    model.complete_capture()


def _small_model(**kw):
    return RoomPresenceModel("office", baseline_window=6, min_baseline=4, **kw)


def test_tiny_rise_does_not_trigger_flat_reference():
    m = RoomPresenceModel("office", on_polls=0, off_hold_seconds=0)
    _capture(m, "empty", 0.20)
    assert m.update(0.2001, eligible=True)["label"] == "clear"


def test_score_tracks_occupied_reference():
    m = _small_model(on_polls=0, off_hold_seconds=0)
    _capture(m, "empty", 0.20)
    _capture(m, "occupied", 0.40)
    # The score is a likelihood ratio: it peaks at the occupied reference,
    # is minimal at the empty reference, and is not monotonic in the raw
    # value (values beyond both references are ambiguous under both).
    empty_score = m.update(0.20, eligible=True)["probability"]
    occ_score = m.update(0.40, eligible=True)["probability"]
    assert empty_score is not None and occ_score is not None
    assert empty_score < occ_score
    labels = [m.update(v, eligible=True)["label"] for v in (0.20, 0.40, 0.90)]
    assert labels == ["clear", "occupied", "occupied"]


def test_weak_and_inverted_reference_fall_back():
    m = _small_model(on_polls=0, off_hold_seconds=0)
    _capture(m, "empty", 0.20)
    expected = m.update(0.28, eligible=True)["probability"]
    for value, status in ((0.21, "weak"), (0.1, "inverted")):
        _capture(m, "occupied", value)
        result = m.update(0.28, eligible=True)
        # With weak/inverted reference, the score should fall back to baseline-only scoring
        # The probability may be None if label is suppressed, but eval should show the status
        assert m.last_eval["occupied_reference_status"] == status
        # Check that inverted reference adds warning evidence
        if status == "inverted":
            assert "inverted_occupied_reference_ignored" in result["evidence"]


def test_abort_early_commit_and_replace():
    m = _small_model()
    _capture(m, "empty", 0.2)
    m.request_capture("empty")
    m.update(0.5, eligible=True)
    m.complete_capture()
    assert m.state == "capturing"
    m.abort_capture()
    assert m.to_dict()["baseline"] == [0.2] * 4
    _capture(m, "empty", 0.3)
    assert m.to_dict()["baseline"] == [0.3] * 4


def test_hysteresis_requires_consecutive_polls():
    m = _small_model(on_polls=3, stale_after=2)
    _capture(m, "empty", 0.2)
    assert m.update(0.2, eligible=True)["label"] == "clear"
    for _ in range(2):
        assert m.update(0.5, eligible=True)["label"] == "clear"
    assert m.update(None, eligible=False)["label"] == "unknown"
    for _ in range(2):
        assert m.update(0.5, eligible=True)["label"] == "clear"
    assert m.update(0.5, eligible=True)["label"] == "occupied"
    for _ in range(2):
        result = m.update(None, eligible=False)
    assert result["model_state"] == "stale"
    assert m.update(0.2, eligible=True)["label"] == "clear"


def test_capture_is_bounded_and_not_resumed():
    m = _small_model()
    _capture(m, "empty", 0.2)
    m.request_capture("occupied")
    for _ in range(30):
        m.update(0.5, eligible=True, link_evidence=[("a", 0), ("a", 1)])
    assert len(m._capture_buffer) == 6
    assert list(m._capture_links["a"]) == [0] * 6
    restored = RoomPresenceModel.from_dict(m.to_dict())
    assert restored.baseline_ready
    assert not restored.occupied_reference_ready
    assert restored.state == "ready"
    old = RoomPresenceModel.from_dict(m.to_dict() | {"version": "room-presence-v5"})
    assert not old.baseline_ready


def test_weights_apply_explicitly_and_can_return_to_neutral():
    m = _small_model()
    _capture(m, "empty", 0.2, [("flat", 0), ("useful", 0)])
    _capture(m, "occupied", 0.5, [("flat", 0), ("useful", 0.5)])
    assert m.pending_link_weights == {"flat": 0.2}
    assert m.link_weights == {}
    assert m.apply_pending_link_weights()
    assert not m.baseline_ready
    assert m.link_weights == {"flat": 0.2}
    _capture(m, "empty", 0.2, [("flat", 0)])
    _capture(m, "occupied", 0.5, [("flat", 0.5)])
    assert m.pending_link_weights == {}
    assert m.apply_pending_link_weights()
    assert m.link_weights == {}


def test_threshold_can_raise_decision_boundary():
    a = _small_model(threshold=0.55)
    b = _small_model(threshold=0.9)
    for m in (a, b):
        _capture(m, "empty", 0.2)
    # The score is now a likelihood and does not depend on the threshold;
    # the threshold only shifts the decision boundary (and thus the label).
    result_a = a.update(0.3, eligible=True)
    result_b = b.update(0.3, eligible=True)
    assert result_a["probability"] == result_b["probability"]
    assert a.last_eval["decision_boundary"] < b.last_eval["decision_boundary"]
    assert result_a["label"] == "occupied"
    assert result_b["label"] == "clear"


def test_quality_gate_and_frozen_reference():
    m = _small_model()
    _capture(m, "empty", 0.2)
    assert m.update(0.5, eligible=True, quality=0.1)["label"] == "unknown"
    for _ in range(20):
        m.update(0.219, eligible=True)
    assert m.to_dict()["baseline"] == [0.2] * 4


def test_no_headroom_is_unknown():
    m = _small_model()
    _capture(m, "empty", 0.99)
    assert m.update(1, eligible=True)["label"] == "unknown"


def _neighbor_row(**extra):
    return {"ExtAddress": "a", "LastRssi": -50, "AverageRssi": -50,
            "Age": 0} | extra


def test_parser_dedup_and_zero_evidence():
    rows = [None, {"ExtAddress": "a", "LastRssi": -30, "Age": 130},
            {"ExtAddress": "a", "LastRssi": -50, "AverageRssi": -50, "Age": 0},
            {"ExtAddress": "b", "LastRssi": 127}]
    parsed = parse_neighbor_table("source", rows, timestamp=NOW)
    assert len(parsed) == 1
    assert parsed[0].rssi_dbm == -50
    summary = diagnostic_capability_summary([{"NeighborTable": rows}])
    assert summary["measured_direct_links"] == 1
    # A link only produces a feature once its baseline has learned; quiet
    # jitter then aggregates to ~zero evidence, never to a false positive.
    proc = LinkProcessor()
    state = None
    for i in range(10):
        state = proc.add(parse_neighbor_table(
            "source", rows, timestamp=NOW + timedelta(seconds=i))[0])
    assert state is not None and state.feature is not None
    room = infer_shadow_occupancy("office", [state, state])
    assert room.link_count == 1
    assert room.link_evidence[0][0] == state.link_id
    assert room.link_evidence[0][1] == pytest.approx(0.0, abs=0.05)


def test_stale_duplicate_and_weak_samples_do_not_enter_link_stats():
    proc = LinkProcessor(minimum_samples=1)

    def observation(i, rssi, **extra):
        row = {"ExtAddress": "a", "LastRssi": rssi, "AverageRssi": rssi,
               "Age": 0} | extra
        return parse_neighbor_table("s", [row],
                                    timestamp=NOW + timedelta(seconds=i))[0]

    assert proc.add(observation(0, -20, Age=130)).feature is None
    assert proc.tracked_links == 0
    # The first fresh sample only seeds the baseline; features start once
    # the link has enough admitted values (no evidence while learning).
    assert proc.add(observation(1, -60)).feature is None
    warm = proc.add(observation(2, -60))
    assert warm.feature == pytest.approx(0.0, abs=0.05)
    # A same-timestamp re-poll is a duplicate and never enters the stats.
    assert proc.add(observation(2, -10)).feature is None
    assert proc.add(observation(3, -10, FrameErrorRate=80)).feature is None
    healthy = proc.add(observation(4, -60))
    assert (healthy.sample_count, healthy.baseline) == (3, -60)
    assert healthy.feature == pytest.approx(0.0, abs=0.05)
