"""ThreadSense custom integration.

This module stays importable without Home Assistant installed so the pure
core under ``.core`` can be exercised by repository tests. Heavy imports are
deferred into the setup functions.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING

from .const import DOMAIN

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

PLATFORMS = ["sensor", "binary_sensor", "button", "switch"]
PANEL_URL_BASE = "/threadsense_static"
PANEL_PATH = "threadsense"


async def async_setup(hass: "HomeAssistant", config: dict) -> bool:
    hass.data.setdefault(DOMAIN, {})
    await _async_register_panel(hass)
    return True


async def _async_register_panel(hass: "HomeAssistant") -> None:
    """Register the sidebar calibration panel; failure must not break setup."""
    try:
        www = Path(__file__).resolve().parent / "www"
        panel_js = www / "panel.js"
        if not panel_js.is_file():
            return
        from homeassistant.components import panel_custom
        from homeassistant.components.http import StaticPathConfig

        await hass.http.async_register_static_paths(
            [StaticPathConfig(PANEL_URL_BASE, str(www), cache_headers=False)])
        await panel_custom.async_register_panel(
            hass=hass,
            frontend_url_path=PANEL_PATH,
            webcomponent_name="threadsense-panel",
            module_url=f"{PANEL_URL_BASE}/panel.js",
            sidebar_title="ThreadSense",
            sidebar_icon="mdi:access-point-network",
            embed_iframe=False,
            require_admin=False,
            config_panel_domain=DOMAIN)
    except Exception:  # noqa: BLE001 - the panel is a convenience, not the product
        _LOGGER.warning("ThreadSense sidebar panel registration failed",
                        exc_info=True)


async def async_setup_entry(hass: "HomeAssistant", entry: "ConfigEntry") -> bool:
    from .coordinator import ThreadSenseCoordinator

    entry.async_on_unload(entry.add_update_listener(_async_options_update_listener))
    coordinator = ThreadSenseCoordinator(hass, entry)
    await coordinator.async_config_entry_first_refresh()
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def _async_options_update_listener(hass: "HomeAssistant", entry: "ConfigEntry") -> None:
    # Room maps change the entity set, so a reload is required.
    await hass.config_entries.async_reload(entry.entry_id)


async def async_remove_entry(hass: "HomeAssistant", entry: "ConfigEntry") -> None:
    """Delete the entry's persisted room models when the entry is removed."""
    from homeassistant.helpers.storage import Store

    from .coordinator import MODEL_STORE_VERSION, model_store_key

    await Store(hass, MODEL_STORE_VERSION, model_store_key(entry.entry_id)).async_remove()


async def async_unload_entry(hass: "HomeAssistant", entry: "ConfigEntry") -> bool:
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        coordinator = hass.data[DOMAIN].pop(entry.entry_id, None)
        if coordinator is not None:
            try:
                # Persist any pending calibration state; storage failures must
                # never block an unload.
                await coordinator.async_flush_models()
            except Exception:  # noqa: BLE001
                _LOGGER.debug("model flush on unload failed", exc_info=True)
    return unload_ok
