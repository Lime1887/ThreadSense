"""Automatic per-room decision threshold (``threshold=None``)."""
from statistics import median
from types import SimpleNamespace

import pytest

from custom_components.threadsense.core.model import (
    MIN_EFFECT,
    MIN_SCORE_SCALE,
    MAD_SCALE,
    RoomPresenceModel,
)


def _calibrated(model, empty_values, occupied_values):
    """Run explicit empty + occupied captures, then return the model."""
    model.request_capture("empty")
    for _ in range(max(model.min_baseline * 2, len(empty_values))):
        model.update(empty_values[len(model._capture_buffer) % len(empty_values)],
                     eligible=True)
    model.complete_capture()
    model.request_capture("occupied")
    for _ in range(max(model.min_baseline * 2, len(occupied_values))):
        model.update(occupied_values[len(model._capture_buffer) % len(occupied_values)],
                     eligible=True)
    model.complete_capture()
    return model


def _auto_model(**kwargs):
    kwargs.setdefault("min_baseline", 5)
    kwargs.setdefault("on_polls", 0)
    kwargs.setdefault("off_hold_seconds", 0)
    return RoomPresenceModel(room_id="r", threshold=None, **kwargs)


def test_auto_threshold_boundary_is_precision_weighted_midpoint():
    # Empty reference alternates 0.1/0.3 (median 0.2, MAD 0.1 -> wide scale);
    # occupied reference is flat at 0.8 (MAD 0 -> floor scale). The automatic
    # boundary must be the precision-weighted midpoint, not the plain one.
    m = _calibrated(_auto_model(), [0.1, 0.3], [0.8])
    assert m._reference()[2] == "usable"

    center = median(m._baseline)
    mad_empty = median(abs(x - center) for x in m._baseline)
    occupied_center = median(m._occupied)
    mad_occupied = median(abs(x - occupied_center) for x in m._occupied)
    s_e = max(MIN_SCORE_SCALE, MAD_SCALE * mad_empty)
    s_o = max(MIN_SCORE_SCALE, MAD_SCALE * mad_occupied)
    expected = (center / s_e + occupied_center / s_o) / (1 / s_e + 1 / s_o)
    expected = min(max(center + MIN_EFFECT, expected), occupied_center)

    out = m.update(0.5, eligible=True)
    boundary = m.last_eval["decision_boundary"]
    assert boundary == pytest.approx(expected, abs=1e-4)
    # The plain midpoint would be 0.5; the weighted boundary sits higher
    # because the flat occupied reference is more precise.
    assert boundary != pytest.approx((center + occupied_center) / 2, abs=1e-4)
    assert center < boundary < occupied_center

    # Labels behave sensibly around the derived boundary.
    out = m.update(occupied_center, eligible=True)
    assert out["label"] == "occupied"
    for _ in range(3):
        out = m.update(center, eligible=True)
    assert out["label"] == "clear"


def test_auto_threshold_degrades_to_fixed_behaviour_without_occupied_reference():
    auto = _auto_model()
    auto.request_capture("empty")
    for _ in range(30):
        auto.update(0.2, eligible=True)
    auto.complete_capture()

    fixed = RoomPresenceModel(room_id="r", min_baseline=5, threshold=0.55,
                              on_polls=0, off_hold_seconds=0)
    fixed.request_capture("empty")
    for _ in range(30):
        fixed.update(0.2, eligible=True)
    fixed.complete_capture()

    auto.update(0.2, eligible=True)
    fixed.update(0.2, eligible=True)
    assert auto.last_eval["occupied_reference_status"] == "missing"
    assert auto.last_eval["decision_boundary"] == fixed.last_eval["decision_boundary"]
    assert auto.update(0.9, eligible=True)["label"] == fixed.update(0.9, eligible=True)["label"]


def test_auto_threshold_degrades_on_weak_reference():
    m = _auto_model()
    m.request_capture("empty")
    for _ in range(30):
        m.update(0.4, eligible=True)
    m.complete_capture()
    m.request_capture("occupied")
    for _ in range(30):
        m.update(0.42, eligible=True)  # barely separated -> weak
    m.complete_capture()
    assert m._reference()[2] == "weak"

    fixed = RoomPresenceModel(room_id="r", min_baseline=5, threshold=0.55,
                              on_polls=0, off_hold_seconds=0)
    fixed.request_capture("empty")
    for _ in range(30):
        fixed.update(0.4, eligible=True)
    fixed.complete_capture()
    fixed.request_capture("occupied")
    for _ in range(30):
        fixed.update(0.42, eligible=True)
    fixed.complete_capture()

    m.update(0.4, eligible=True)
    fixed.update(0.4, eligible=True)
    assert m.last_eval["decision_boundary"] == fixed.last_eval["decision_boundary"]


def test_auto_threshold_roundtrips_through_serialization():
    m = _auto_model()
    m.request_capture("empty")
    for _ in range(30):
        m.update(0.1, eligible=True)
    m.complete_capture()

    assert m.to_dict()["threshold"] is None
    restored = RoomPresenceModel.from_dict(m.to_dict())
    assert restored.threshold is None
    # A numeric threshold still round-trips and stays validated.
    numeric = RoomPresenceModel.from_dict({**m.to_dict(), "threshold": 0.7})
    assert numeric.threshold == 0.7
    bad = RoomPresenceModel.from_dict({**m.to_dict(), "threshold": "junk"})
    assert bad.threshold == 0.55


def test_auto_threshold_constructor_accepts_none_and_rejects_bad_values():
    assert RoomPresenceModel(room_id="r", threshold=None).threshold is None
    for bad in (0.0, 1.0, -0.1, 1.5):
        with pytest.raises(ValueError):
            RoomPresenceModel(room_id="r", threshold=bad)


# -- coordinator plumbing ----------------------------------------------------

def _entry(**overrides):
    data = {
        "name": "ThreadSense",
        "source": "matter_thread_diagnostics",
        "diagnostics_url": "",
        "link_rooms": "",
        "room_areas": [],
        "scan_interval": 5,
        "occupied_threshold": 0.55,
    }
    data.update(overrides.pop("data", {}))
    options = {}
    options.update(overrides.pop("options", {}))
    overrides.setdefault("entry_id", "entry1")
    return SimpleNamespace(
        title="ThreadSense",
        data=data,
        options=options,
        async_on_unload=lambda _callback: None,
        **overrides,
    )


def _coordinator(hass, entry):
    from custom_components.threadsense.coordinator import ThreadSenseCoordinator
    coordinator = ThreadSenseCoordinator(hass, entry)
    coordinator._models_loaded = True
    return coordinator


async def test_auto_threshold_option_gives_model_none(tmp_path):
    from homeassistant.core import HomeAssistant

    hass = HomeAssistant(str(tmp_path))
    # Default (option absent) is automatic.
    coordinator = _coordinator(hass, _entry())
    assert coordinator._model_for("kitchen").threshold is None
    assert coordinator._occupied_threshold() is None

    # Explicit opt-out restores the fixed numeric threshold.
    coordinator = _coordinator(hass, _entry(options={"auto_threshold": False}))
    assert coordinator._model_for("kitchen").threshold == 0.55

    coordinator = _coordinator(
        hass, _entry(options={"auto_threshold": False, "occupied_threshold": 0.7}))
    assert coordinator._model_for("kitchen").threshold == 0.7


async def test_per_room_threshold_overrides_auto(tmp_path):
    from homeassistant.core import HomeAssistant

    hass = HomeAssistant(str(tmp_path))
    entry = _entry(data={"rooms": {"kitchen": {"threshold": 0.62}}})
    coordinator = _coordinator(hass, entry)
    assert coordinator._room_threshold("kitchen") == 0.62
    assert coordinator._model_for("kitchen").threshold == 0.62
    # Other rooms without an override stay automatic.
    assert coordinator._model_for("living_room").threshold is None
