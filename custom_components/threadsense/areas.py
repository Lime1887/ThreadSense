"""Best-effort placement of room entities into matching Home Assistant areas.

A configured room id is matched against existing HA areas by area id or by a
normalized area name, so the same integration works in any house without
hard-coding room names. Matching is cosmetic: failures never break setup.
"""
from __future__ import annotations

import asyncio
import logging

from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .core.rooms import normalize_room_id

_LOGGER = logging.getLogger(__name__)


def matching_area_id(hass: HomeAssistant, room_id: str) -> str | None:
    registry = ar.async_get(hass)
    for area in registry.async_list_areas():
        if area.area_id == room_id or normalize_room_id(area.name) == room_id:
            return area.area_id
    return None


def room_label(hass: HomeAssistant, room_id: str) -> str:
    """Display name for a room: the HA area name when the id is an area."""
    try:
        area = ar.async_get(hass).async_get_area(room_id)
    except Exception:  # noqa: BLE001 - labels are cosmetic
        return room_id
    return area.name if area else room_id


def _is_matter_device(device) -> bool:
    """Device carries a Matter identifier; tuple length varies across HA versions."""
    try:
        return any(identifier[0] == "matter" for identifier in device.identifiers)
    except (TypeError, IndexError):
        return False


def matter_device_area_ids(hass: HomeAssistant) -> set[str]:
    """Area ids containing at least one device from the Matter integration.

    Used to preselect sensing rooms during setup: an area can only produce
    Thread neighbor diagnostics when a Matter device is assigned to it.
    Iterates areas -> devices via the public registry helpers; the raw
    ``device_registry.devices`` mapping is deprecated.
    """
    try:
        devices = dr.async_get(hass)
        areas = ar.async_get(hass)
    except Exception:  # noqa: BLE001 - preselection is best-effort
        _LOGGER.debug("registries unavailable for area preselection", exc_info=True)
        return set()
    found = set()
    for area in areas.async_list_areas():
        try:
            entries = dr.async_entries_for_area(devices, area.area_id)
        except Exception:  # noqa: BLE001
            continue
        if any(_is_matter_device(device) for device in entries):
            found.add(area.area_id)
    return found


async def async_assign_room_areas(hass: HomeAssistant, domain: str, platform: str,
                                  room_entity_pairs, attempts: int = 3) -> None:
    """Assign entity-registry area_id for (unique_id, room_id) pairs.

``domain`` is the entity domain (``sensor``/``binary_sensor``), ``platform``
the integration domain. Retries briefly because registry entries are created
while entities are being added.
    """
    try:
        ent_reg = er.async_get(hass)
        pending = list(room_entity_pairs)
        for _ in range(attempts):
            still_pending = []
            for unique_id, room_id in pending:
                area_id = matching_area_id(hass, room_id)
                if area_id is None:
                    continue
                entity_id = ent_reg.async_get_entity_id(domain, platform, unique_id)
                if entity_id is None:
                    still_pending.append((unique_id, room_id))
                    continue
                entry = ent_reg.async_get(entity_id)
                if entry.area_id != area_id:
                    ent_reg.async_update_entity(entity_id, area_id=area_id)
            pending = still_pending
            if not pending:
                return
            await asyncio.sleep(1)
    except Exception:  # noqa: BLE001 - area assignment is cosmetic, never fatal
        _LOGGER.debug("area assignment skipped", exc_info=True)
