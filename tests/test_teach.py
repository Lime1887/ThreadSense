"""Instant teach: user-declared empty/occupied commits recent samples."""
from types import SimpleNamespace

import pytest
from homeassistant.core import HomeAssistant

from custom_components.threadsense.coordinator import ThreadSenseCoordinator
from custom_components.threadsense.core.model import (
    RoomPresenceModel,
    TEACH_MIN_SAMPLES,
)
from custom_components.threadsense.core.samples import RoomState


def _model() -> RoomPresenceModel:
    return RoomPresenceModel("kitchen")


def _samples(n, value=0.8, links=(("link-a", 0.5),)):
    return [(value, links) for _ in range(n)]


def test_teach_occupied_replaces_reference():
    model = _model()
    committed = model.teach("occupied", _samples(12))
    assert committed == 12
    assert len(model._occupied) == 12
    assert all(kind == "active" for kind in model._occupied_kinds)
    assert model.last_reason == "taught_occupied"


def test_teach_empty_replaces_baseline_and_clears_drift():
    model = _model()
    model._baseline.extend([0.9] * 40)  # contaminated baseline
    model._baseline_drift_suspect = True
    model._away_outlier_streak = 7
    committed = model.teach("empty", _samples(35, value=0.1))
    assert committed == 35
    assert list(model._baseline) == [0.1] * 35
    assert model._baseline_drift_suspect is False
    assert model._away_outlier_streak == 0
    assert model.last_reason == "taught_empty"


def test_teach_requires_minimum_samples():
    model = _model()
    assert model.teach("occupied", _samples(TEACH_MIN_SAMPLES - 1)) == 0
    assert len(model._occupied) == 0
    assert model.last_reason != "taught_occupied"


def test_teach_rejects_invalid_kind_and_capture():
    model = _model()
    with pytest.raises(ValueError):
        model.teach("sideways", _samples(12))
    model.state = "capturing"
    assert model.teach("occupied", _samples(12)) == 0
    assert len(model._occupied) == 0


def test_teach_skips_non_unit_values():
    model = _model()
    samples = [(None, (("link-a", 0.5),)), (float("nan"), None)]
    samples += _samples(TEACH_MIN_SAMPLES, value=0.7)
    assert model.teach("occupied", samples) == TEACH_MIN_SAMPLES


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
    overrides.setdefault("entry_id", "entry1")
    return SimpleNamespace(
        title="ThreadSense",
        data=data,
        options={},
        async_on_unload=lambda _callback: None,
        **overrides,
    )


async def test_coordinator_teach_room_commits_recent_samples(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    coordinator = ThreadSenseCoordinator(
        hass, _entry(data={"room_areas": ["kitchen"]}))
    coordinator._models_loaded = True
    raw = RoomState("kitchen", 0.9, "occupied", "heuristic", 3, 0.9, None,
                    (("link-a", 0.5),))
    for _ in range(TEACH_MIN_SAMPLES + 2):
        coordinator._apply_room_models({"kitchen": raw}, eligible=True)

    assert coordinator.teach_room("kitchen", "occupied") is True
    model = coordinator.room_models["kitchen"]
    assert model.last_reason == "taught_occupied"
    assert len(model._occupied) == TEACH_MIN_SAMPLES + 2
    assert coordinator._calibration_manual["kitchen"] is True


async def test_coordinator_teach_room_rejects_unknown_and_thin_history(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    coordinator = ThreadSenseCoordinator(
        hass, _entry(data={"room_areas": ["kitchen"]}))
    coordinator._models_loaded = True
    raw = RoomState("kitchen", 0.9, "occupied", "heuristic", 3, 0.9, None, ())

    assert coordinator.teach_room("cellar", "occupied") is False
    assert coordinator.teach_room("unassigned", "empty") is False
    # Only a handful of recent samples — below TEACH_MIN_SAMPLES.
    for _ in range(TEACH_MIN_SAMPLES - 1):
        coordinator._apply_room_models({"kitchen": raw}, eligible=True)
    assert coordinator.teach_room("kitchen", "occupied") is False
    assert len(coordinator.room_models["kitchen"]._occupied) == 0
