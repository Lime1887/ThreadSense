"""ThreadSense numeric entities."""
from __future__ import annotations

import logging

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .areas import async_assign_room_areas, room_label
from .const import (CONF_ADAPTIVE_BASELINE, CONF_AUTO_BASELINE, CONF_AUTO_THRESHOLD,
                    CONF_AWAY_ENTITY, CONF_FEED_TOKEN,
                    CONF_LINK_ROOMS,
                    CONF_OCCUPIED_THRESHOLD, CONF_RECORD_RAW, CONF_ROOM_AREAS,
                    CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL, DOMAIN)
from .core.model import capture_status
from .core.rooms import entry_value, safe_entity_rooms

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities) -> None:
    coordinator = hass.data[DOMAIN][entry.entry_id]
    rooms = safe_entity_rooms(entry)
    labels = {room: room_label(hass, room) for room in rooms}
    entities = [ThreadSenseQualitySensor(coordinator, entry)]
    area_pairs = []
    for room in rooms:
        for kind, cls in (("score", ThreadSenseRoomScoreSensor),
                          ("state", ThreadSenseRoomStateSensor),
                          ("calibration", ThreadSenseCalibrationSensor)):
            try:
                entities.append(cls(coordinator, entry, room, labels[room]))
                area_pairs.append((f"{entry.entry_id}_{_entity_key(room, kind)}", room))
            except Exception:  # noqa: BLE001 - one bad room must not orphan all
                _LOGGER.exception("failed to create %s for room %s",
                                  cls.__name__, room)
    async_add_entities(entities)
    hass.async_create_task(async_assign_room_areas(hass, "sensor", DOMAIN, area_pairs))


def _entity_key(room_id: str, kind: str) -> str:
    return f"room_{room_id}_{kind}"


def _room_details(coordinator, data: dict, room_id: str) -> dict:
    """Model progress and link coverage for one room, for state attributes."""
    model = (coordinator.room_model_states() if hasattr(coordinator, "room_model_states")
             else {}).get(room_id, {})
    status = capture_status(model)
    links = (data.get("room_links") or {}).get(room_id, {})
    room = (data.get("rooms") or {}).get(room_id)
    return {
        "capture_status": status["status"],
        "capture_instruction": status["instruction"],
        "last_capture_result": status["last_capture_result"],
        # Self-calibration visibility: why the room currently reads the way
        # it does (live label + reason, mode, status light).
        "calibration_light": status.get("calibration_light"),
        "calibration_mode": (model.get("calibration") or {}).get("mode"),
        "calibration_label": (model.get("calibration") or {}).get("label"),
        "calibration_reason": (model.get("calibration") or {}).get("reason"),
        "model_state": model.get("state", "learning"),
        "away_learning": bool(model.get("away_learning")),
        "capture_kind": model.get("capture_kind"),
        "baseline_samples": model.get("baseline_samples", 0),
        "occupied_samples": model.get("occupied_samples", 0),
        "min_baseline": model.get("min_baseline"),
        "capture_remaining": model.get("capture_remaining"),
        "capture_samples": model.get("capture_samples"),
        "capture_elapsed_seconds": model.get("capture_elapsed_seconds"),
        "capture_min_seconds": model.get("capture_min_seconds"),
        "capture_links_covered": model.get("capture_links_covered"),
        "capture_links_total": model.get("capture_links_total"),
        "next_step": model.get("next_step"),
        "link_weights_pending": bool(model.get("pending_link_weights")),
        "eval": model.get("eval"),
        "top_links": ([{"link": link, "weight": weight}
                       for link, weight in room.top_links]
                      if room else []),
        "evidence": list(room.evidence) if room else [],
        "links": links.get("links", 0),
        "stale_links": links.get("stale_links", model.get("stale_links", 0)),
        "median_seconds_since_change": links.get("median_seconds_since_change"),
        "last_reason": model.get("last_reason"),
    }


class ThreadSenseBase(CoordinatorEntity, SensorEntity):
    _attr_has_entity_name = True

    def __init__(self, coordinator, entry, key, name):
        super().__init__(coordinator)
        self._key = key
        self._attr_name = name
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)}, name=entry.title,
                                            manufacturer="ThreadSense", model="RF shadow sensing (heuristic)")

    @property
    def _data(self):
        return self.coordinator.data or {}


class ThreadSenseQualitySensor(ThreadSenseBase):
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator, entry):
        super().__init__(coordinator, entry, "data_quality", "Data quality")
        self._entry = entry

    @property
    def native_value(self):
        return round(self._data.get("data_quality", 0.0) * 100, 1)

    @property
    def extra_state_attributes(self):
        return {"source": self._data.get("source"), "status": self._data.get("status"),
                "diagnostic": self._data.get("diagnostic"), "simulated": self._data.get("simulated", False),
                # Current option values for the sidebar settings card.
                "occupied_threshold": entry_value(self._entry, CONF_OCCUPIED_THRESHOLD, 0.55),
                "scan_interval": entry_value(self._entry, CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
                "auto_baseline": bool(entry_value(self._entry, CONF_AUTO_BASELINE, False)),
                "auto_threshold": bool(entry_value(self._entry, CONF_AUTO_THRESHOLD, True)),
                "adaptive_baseline": bool(entry_value(self._entry, CONF_ADAPTIVE_BASELINE, False)),
                "away_entity": entry_value(self._entry, CONF_AWAY_ENTITY, "") or "",
                # The feed URL itself is deliberately not an attribute: it
                # would disclose the internal diagnostics endpoint to anyone
                # who can see entities. Only whether a token is configured —
                # never the secret — is exposed.
                "feed_token_set": bool(entry_value(self._entry, CONF_FEED_TOKEN, "") or ""),
                "record_raw": bool(entry_value(self._entry, CONF_RECORD_RAW, False)),
                "link_rooms": entry_value(self._entry, CONF_LINK_ROOMS, "") or "",
                "room_areas": self._room_area_names()}

    def _room_area_names(self) -> list[str]:
        """Configured room area names; falls back to ids, never raises."""
        areas = entry_value(self._entry, CONF_ROOM_AREAS, []) or []
        if isinstance(areas, str):
            areas = [areas]
        try:
            from homeassistant.helpers import area_registry as ar

            registry = ar.async_get(self.hass)
            return [getattr(registry.async_get_area(area_id), "name", None) or str(area_id)
                    for area_id in areas]
        except Exception:  # noqa: BLE001 - display only, ids are fine
            return [str(area_id) for area_id in areas]


class ThreadSenseRoomScoreSensor(ThreadSenseBase):
    """Per-room experimental RF change score. Area-level only, never identity."""

    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator, entry, room_id: str, label: str):
        super().__init__(coordinator, entry, _entity_key(room_id, "score"), f"{label} score")
        self._room_id = room_id
        self._history = []
        self._last_history_key = None

    @property
    def native_value(self):
        room = self._data.get("rooms", {}).get(self._room_id)
        if not room or room.probability is None:
            return None
        value = round(room.probability * 100, 1)
        # HA may evaluate native_value several times per update; only a new
        # (timestamp, value) pair may add a sparkline point.
        key = (room.updated_at, value)
        if key != self._last_history_key:
            self._last_history_key = key
            self._history.append(value)
            if len(self._history) > 20:
                self._history = self._history[-20:]
        return value

    @property
    def extra_state_attributes(self):
        room = self._data.get("rooms", {}).get(self._room_id)
        return {"room": self._room_id,
                "label": room.label if room else "unknown",
                "confidence": room.confidence if room else "unavailable",
                "link_count": room.link_count if room else 0,
                "basis": "unvalidated heuristic", "simulated": self._data.get("simulated", False),
                "source_status": self._data.get("status"),
                "history": self._history,
                **_room_details(self.coordinator, self._data, self._room_id)}


class ThreadSenseCalibrationSensor(ThreadSenseBase):
    """Human-readable calibration status per room.

    The state is a short status phrase; ``instruction`` tells the user in
    one sentence what to do, ``detail`` carries live session progress and
    ``last_capture_result`` reports the outcome of the last session. This
    is the entity to put on a dashboard card during commissioning.
    """

    def __init__(self, coordinator, entry, room_id: str, label: str):
        super().__init__(coordinator, entry, _entity_key(room_id, "calibration"),
                         f"{label} calibration")
        self._room_id = room_id

    @property
    def native_value(self):
        model = (self.coordinator.room_model_states()
                 if hasattr(self.coordinator, "room_model_states") else {}
                 ).get(self._room_id, {})
        return capture_status(model)["status"]

    @property
    def extra_state_attributes(self):
        model = (self.coordinator.room_model_states()
                 if hasattr(self.coordinator, "room_model_states") else {}
                 ).get(self._room_id, {})
        status = capture_status(model)
        return {"room": self._room_id,
                "instruction": status["instruction"],
                "detail": status["detail"],
                "last_capture_result": status["last_capture_result"],
                "model_state": model.get("state", "learning"),
                "capture_kind": model.get("capture_kind"),
                "capture_elapsed_seconds": model.get("capture_elapsed_seconds"),
                "capture_min_seconds": model.get("capture_min_seconds"),
                "capture_links_covered": model.get("capture_links_covered"),
                "capture_links_total": model.get("capture_links_total"),
                "capture_samples": model.get("capture_samples"),
                "baseline_samples": model.get("baseline_samples", 0),
                "occupied_samples": model.get("occupied_samples", 0),
                "next_step": model.get("next_step"),
                "last_reason": model.get("last_reason"),
                "simulated": self._data.get("simulated", False)}


class ThreadSenseRoomStateSensor(ThreadSenseBase):
    """Tri-state area presence per room: unknown / clear / occupied.

    ``unknown`` is a first-class honest state (no source, no links, poor
    quality) and is never coerced into ``clear``. Area-level only.
    """

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["unknown", "clear", "occupied"]

    def __init__(self, coordinator, entry, room_id: str, label: str):
        super().__init__(coordinator, entry, _entity_key(room_id, "state"), f"{label} state")
        self._room_id = room_id

    @property
    def native_value(self):
        room = self._data.get("rooms", {}).get(self._room_id)
        if room is None or room.label not in self._attr_options:
            return "unknown"
        return room.label

    @property
    def extra_state_attributes(self):
        room = self._data.get("rooms", {}).get(self._room_id)
        return {"room": self._room_id,
                "probability": room.probability if room else None,
                "confidence": room.confidence if room else "unavailable",
                "link_count": room.link_count if room else 0,
                "basis": "unvalidated heuristic", "simulated": self._data.get("simulated", False),
                "source_status": self._data.get("status"),
                **_room_details(self.coordinator, self._data, self._room_id)}
