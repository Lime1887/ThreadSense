"""v13 decision-smoothing tests.

``RoomPresenceModel`` decides on the median of the last
``DECISION_WINDOW`` eligible raw aggregates, so a single-poll spike cannot
flip the candidate label while sustained elevation still can. Baseline
capture, ``learn_empty``/``learn_occupied``/``adapt`` and the calibration
buffer keep receiving raw per-poll values; the window is never persisted.
"""
import pytest

from custom_components.threadsense.core.model import (
    DECISION_WINDOW,
    MODEL_VERSION,
    RoomPresenceModel,
)


def _model(**kw):
    kw.setdefault("baseline_window", 8)
    kw.setdefault("min_baseline", 4)
    kw.setdefault("on_polls", 1)
    kw.setdefault("off_hold_seconds", 0)
    return RoomPresenceModel("office", **kw)


def _capture_empty(model, value=0.2):
    model.request_capture("empty")
    for _ in range(model.min_baseline):
        model.update(value, eligible=True)
    model.complete_capture()


def test_single_sample_spike_does_not_flip_label():
    m = _model()
    _capture_empty(m)
    for _ in range(DECISION_WINDOW - 1):
        assert m.update(0.2, eligible=True)["label"] == "clear"
    # One poll far above the boundary: the window median stays at 0.2.
    out = m.update(0.9, eligible=True)
    assert out["label"] == "clear"
    assert m.last_eval["value"] == pytest.approx(0.2)
    assert m.last_eval["raw_value"] == pytest.approx(0.9)
    assert m.last_eval["candidate_label"] == "clear"
    # Sustained elevation takes over the window and flips the label.
    labels = [m.update(0.9, eligible=True)["label"] for _ in range(DECISION_WINDOW)]
    assert labels[-1] == "occupied"


def test_ineligible_and_capture_polls_do_not_enter_window():
    m = _model()
    _capture_empty(m)
    m.update(0.2, eligible=True)
    size = len(m._decision_window)
    m.update(0.9, eligible=False)
    m.update(0.9, eligible=True, quality=0.0)
    assert len(m._decision_window) == size
    m.request_capture("empty")
    for _ in range(m.min_baseline):
        m.update(0.2, eligible=True)
    assert len(m._decision_window) == 0
    m.complete_capture()
    assert len(m._decision_window) == 0


def test_score_reflects_median_decision_value():
    ramped = _model()
    _capture_empty(ramped)
    for v in (0.2, 0.2, 0.2, 0.4, 0.6, 0.8, 0.9):
        out = ramped.update(v, eligible=True)
    # Window is [0.2, 0.4, 0.6, 0.8, 0.9] -> decision value 0.6, raw 0.9.
    assert ramped.last_eval["value"] == pytest.approx(0.6)
    assert ramped.last_eval["raw_value"] == pytest.approx(0.9)
    steady = _model()
    _capture_empty(steady)
    for _ in range(DECISION_WINDOW):
        steady.update(0.6, eligible=True)
    # _score depends only on the decision value, so both models agree.
    assert out["probability"] == pytest.approx(steady.update(0.6, eligible=True)["probability"])
    for key in ("likelihood_empty", "baseline_percentile", "decision_boundary"):
        assert ramped.last_eval[key] == pytest.approx(steady.last_eval[key])


def test_window_cleared_on_capture_and_reset():
    m = _model()
    _capture_empty(m)
    for _ in range(DECISION_WINDOW):
        m.update(0.9, eligible=True)
    assert len(m._decision_window) == DECISION_WINDOW
    # A recalibration must not decide on pre-capture values.
    m.request_capture("empty")
    assert len(m._decision_window) == 0
    for _ in range(m.min_baseline):
        m.update(0.2, eligible=True)
    m.complete_capture()
    assert len(m._decision_window) == 0
    out = m.update(0.2, eligible=True)
    assert out["label"] == "clear"
    assert m.last_eval["value"] == pytest.approx(0.2)
    # Same for a full reset.
    for _ in range(DECISION_WINDOW):
        m.update(0.9, eligible=True)
    m.reset()
    assert len(m._decision_window) == 0
    _capture_empty(m)
    out = m.update(0.2, eligible=True)
    assert out["label"] == "clear"
    assert m.last_eval["value"] == pytest.approx(0.2)


def test_abort_capture_clears_window():
    m = _model()
    _capture_empty(m)
    for _ in range(DECISION_WINDOW):
        m.update(0.9, eligible=True)
    m.request_capture("empty")
    m.update(0.2, eligible=True)
    m.abort_capture()
    assert len(m._decision_window) == 0
    out = m.update(0.2, eligible=True)
    assert out["label"] == "clear"
    assert m.last_eval["value"] == pytest.approx(0.2)


def test_from_dict_version_bump_recalibrates():
    old = RoomPresenceModel.from_dict({
        "version": "room-presence-v12", "room_id": "office",
        "baseline": [0.2] * 30, "min_baseline": 4})
    assert old.last_reason == "model_version_changed_recalibrate"
    assert len(old._baseline) == 0
    assert not old.baseline_ready
    m = _model()
    _capture_empty(m)
    restored = RoomPresenceModel.from_dict(m.to_dict())
    assert restored.to_dict()["version"] == MODEL_VERSION == "room-presence-v13"
    assert list(restored._baseline) == list(m._baseline)
    assert restored.baseline_ready


def test_learning_paths_still_see_raw_values():
    m = _model()
    _capture_empty(m)
    # Pollute the decision window so its median is far out of band; the
    # learning paths must still judge the raw per-poll value.
    for _ in range(DECISION_WINDOW):
        m.update(0.9, eligible=True)
    assert m.last_eval["value"] == pytest.approx(0.9)
    # adapt(): raw 0.21 is inside the robust band and is absorbed even though
    # the decision median is 0.9; raw 0.3 is outside and refused.
    assert m.adapt(0.21) is True
    assert 0.21 in m._baseline
    assert m.adapt(0.3) is False
    # learn_empty(): same contract under the away-learning declaration.
    m.begin_away_learning()
    assert m.learn_empty(0.205) is True
    assert 0.205 in m._baseline
    m.end_away_learning()
