"""Per-room baseline control buttons (empty/occupied calibration, reset)."""
from __future__ import annotations

import logging

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .areas import room_label
from .const import DOMAIN
from .core.model import MODEL_VERSION, capture_status
from .core.rooms import safe_entity_rooms

_LOGGER = logging.getLogger(__name__)

_KINDS = {
    "empty": ("capture_baseline", "Capture empty baseline"),
    "occupied": ("capture_occupied", "Capture occupied baseline"),
    "abort": ("abort_capture", "Abort capture"),
    "reset": ("reset_model", "Reset model"),
    "weights": ("apply_link_weights", "Apply link weights"),
}


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities) -> None:
    coordinator = hass.data[DOMAIN][entry.entry_id]
    entities = []
    for room in safe_entity_rooms(entry):
        if room == "unassigned":
            continue
        label = room_label(hass, room)
        for kind in _KINDS:
            try:
                entities.append(ThreadSenseBaselineButton(
                    coordinator, entry, room, label, kind))
            except Exception:  # noqa: BLE001 - one bad room must not orphan all
                _LOGGER.exception("failed to create %s button for room %s",
                                  kind, room)
    async_add_entities(entities)


class ThreadSenseBaselineButton(CoordinatorEntity, ButtonEntity):
    """Explicit commissioning control: never automatic, always user-declared."""

    _attr_has_entity_name = True

    def __init__(self, coordinator, entry, room_id: str, label: str, kind: str):
        super().__init__(coordinator)
        self._room_id = room_id
        self._kind = kind
        suffix, action = _KINDS[kind]
        self._attr_name = f"{label} {action}"
        self._attr_unique_id = f"{entry.entry_id}_room_{room_id}_{suffix}"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)}, name=entry.title,
                                            manufacturer="ThreadSense", model="RF shadow sensing (heuristic)")

    @property
    def available(self) -> bool:
        """The weight-apply button only enables when a proposal exists."""
        base = super().available
        if self._kind != "weights" or not base:
            return base
        model = self.coordinator.room_models.get(self._room_id)
        return bool(model is not None and model.pending_link_weights)

    async def async_press(self) -> None:
        from homeassistant.exceptions import HomeAssistantError

        if self._kind == "reset":
            self.coordinator.reset_room_model(self._room_id)
        elif self._kind == "abort":
            self.coordinator.abort_room_capture(self._room_id)
        elif self._kind == "weights":
            # apply_pending_link_weights returns False on rejection (no
            # proposal, capture running); surface that as a real error so
            # the press does not look silently successful.
            if not self.coordinator.apply_pending_link_weights(self._room_id):
                raise HomeAssistantError(
                    "link weights rejected: no pending proposal or capture running")
        else:
            self.coordinator.request_baseline_capture(self._room_id, self._kind)

    @property
    def extra_state_attributes(self):
        model = self.coordinator.room_models.get(self._room_id)
        data = self.coordinator.data or {}
        states = self.coordinator.room_model_states() if hasattr(
            self.coordinator, "room_model_states") else {}
        room_state = states.get(self._room_id, {})
        status = capture_status(room_state)
        return {"room": self._room_id,
                "calibration": self._kind,
                "capture_status": status["status"],
                "instruction": status["instruction"],
                "last_capture_result": status["last_capture_result"],
                "model_state": model.state if model else "learning",
                "model_version": MODEL_VERSION,
                # What this room still needs before it can score, so the
                # correct capture button is obvious at the point of use.
                "next_step": room_state.get("next_step"),
                "baseline_samples": room_state.get("baseline_samples", 0),
                "occupied_samples": room_state.get("occupied_samples", 0),
                "capture_remaining": room_state.get("capture_remaining"),
                "capture_samples": room_state.get("capture_samples"),
                # Session progress: elapsed vs. required minutes, and how
                # many of the room's links have reported fresh diagnostics.
                "capture_elapsed_seconds": room_state.get(
                    "capture_elapsed_seconds"),
                "capture_min_seconds": room_state.get("capture_min_seconds"),
                "capture_links_covered": room_state.get(
                    "capture_links_covered"),
                "capture_links_total": room_state.get("capture_links_total"),
                "stale_links": room_state.get("stale_links", 0),
                # Whether paired captures produced a weight proposal waiting
                # for this explicit apply; empty until both kinds exist.
                "link_weights_pending": bool(
                    room_state.get("pending_link_weights")),
                "basis": "unvalidated heuristic",
                "simulated": data.get("simulated", False)}
