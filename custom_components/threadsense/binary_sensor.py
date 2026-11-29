"""ThreadSense per-room occupancy classification entities."""
from homeassistant.components.binary_sensor import BinarySensorEntity, BinarySensorDeviceClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .areas import async_assign_room_areas, room_label
from .const import DOMAIN
from .core.rooms import entity_rooms
from .sensor import _room_details


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities) -> None:
    coordinator = hass.data[DOMAIN][entry.entry_id]
    rooms = entity_rooms(entry)
    async_add_entities([ThreadSenseRoomOccupancy(coordinator, entry, room, room_label(hass, room))
                        for room in rooms])
    hass.async_create_task(async_assign_room_areas(
        hass, "binary_sensor", DOMAIN,
        [(f"{entry.entry_id}_{_occupancy_key(room)}", room) for room in rooms]))


def _occupancy_key(room_id: str) -> str:
    return f"room_{room_id}_occupancy"


class ThreadSenseRoomOccupancy(CoordinatorEntity, BinarySensorEntity):
    """Area-level presence hint per configured room. Never a person identity."""

    _attr_has_entity_name = True
    _attr_device_class = BinarySensorDeviceClass.MOTION

    def __init__(self, coordinator, entry, room_id: str, label: str):
        super().__init__(coordinator)
        self._room_id = room_id
        self._attr_name = f"{label} experimental motion"
        self._attr_unique_id = f"{entry.entry_id}_{_occupancy_key(room_id)}"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)}, name=entry.title,
                                            manufacturer="ThreadSense", model="Heuristic RF shadow sensing")

    @property
    def is_on(self):
        data = self.coordinator.data or {}
        room = data.get("rooms", {}).get(self._room_id)
        if (data.get("status") in (None, "source_unavailable") or room is None
                or room.label not in ("clear", "occupied")):
            return None
        return room.label == "occupied"

    @property
    def extra_state_attributes(self):
        data = self.coordinator.data or {}
        room = data.get("rooms", {}).get(self._room_id)
        return {"room": self._room_id,
                "label": room.label if room else "unknown",
                "confidence": room.confidence if room else "unavailable",
                "basis": "unvalidated heuristic", "simulated": data.get("simulated", False),
                "source_status": data.get("status"),
                **_room_details(self.coordinator, data, self._room_id)}
