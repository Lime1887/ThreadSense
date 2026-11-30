"""Away-mode switch: a user-declared empty-home window for baseline learning."""
from __future__ import annotations

import logging

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities) -> None:
    coordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([ThreadSenseAwaySwitch(coordinator, entry)])


class ThreadSenseAwaySwitch(CoordinatorEntity, SwitchEntity, RestoreEntity):
    """Declared "home is empty" switch.

    While on, every room keeps extending its empty baseline from fresh,
    eligible samples — declared-empty continuation, never learning from the
    model's own predictions. Automations may drive it from presence
    entities (e.g. all persons ``not_home``), but the declaration itself
    stays explicit and user-controlled.
    """

    _attr_has_entity_name = True

    def __init__(self, coordinator, entry):
        super().__init__(coordinator)
        self._attr_name = "Away mode"
        self._attr_unique_id = f"{entry.entry_id}_away_mode"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)}, name=entry.title,
                                            manufacturer="ThreadSense", model="RF shadow sensing (heuristic)")

    @property
    def is_on(self) -> bool:
        return bool(getattr(self.coordinator, "away_mode", False))

    async def async_turn_on(self) -> None:
        self.coordinator.start_away_mode()

    async def async_turn_off(self) -> None:
        self.coordinator.stop_away_mode()

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        state = await self.async_get_last_state()
        if state is not None and state.state == STATE_ON and not self.is_on:
            # The switch was on before a restart: the absence declaration
            # still stands, so resume learning rather than silently dropping it.
            self.coordinator.start_away_mode()

    @property
    def extra_state_attributes(self):
        states = (self.coordinator.room_model_states()
                  if hasattr(self.coordinator, "room_model_states") else {})
        learning = sorted(rid for rid, s in states.items() if s.get("away_learning"))
        return {"basis": "user-declared empty window",
                "rooms_learning": len(learning),
                "room_ids": learning,
                "instruction": ("Only turn on while every monitored area is "
                                "actually empty; turn off when someone is back. "
                                "Rooms keep extending their empty baselines "
                                "until then.")}
