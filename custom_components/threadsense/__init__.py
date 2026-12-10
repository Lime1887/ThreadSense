"""ThreadSense custom integration.

This module stays importable without Home Assistant installed so the pure
core under ``.core`` can be exercised by repository tests. Heavy imports are
deferred into the setup functions.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING

from .const import (
    CONF_ADAPTIVE_BASELINE,
    CONF_AUTO_BASELINE,
    CONF_AUTO_THRESHOLD,
    CONF_AWAY_ENTITY,
    CONF_DIAGNOSTICS_URL,
    CONF_FEED_TOKEN,
    CONF_LINK_ROOMS,
    CONF_OCCUPIED_THRESHOLD,
    CONF_RECORD_RAW,
    CONF_SCAN_INTERVAL,
    DOMAIN,
    EXPORT_DIR_NAME,
    EXPORT_URL_BASE,
)

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

PLATFORMS = ["sensor", "binary_sensor", "button", "switch"]
PANEL_URL_BASE = "/threadsense_static"
PANEL_PATH = "threadsense"


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    hass.data.setdefault(DOMAIN, {})
    await _async_register_panel(hass)
    _async_register_services(hass)
    return True


def _async_register_services(hass: HomeAssistant) -> None:
    """Register ``threadsense.set_options`` for the sidebar settings card."""
    try:
        import voluptuous as vol
        from homeassistant.core import SupportsResponse

        schema = vol.Schema({
            vol.Optional(CONF_OCCUPIED_THRESHOLD): vol.All(
                vol.Coerce(float), vol.Range(min=0.3, max=0.9)),
            vol.Optional(CONF_SCAN_INTERVAL): vol.All(
                vol.Coerce(int), vol.Range(min=2, max=3600)),
            vol.Optional(CONF_AUTO_BASELINE): bool,
            vol.Optional(CONF_AUTO_THRESHOLD): bool,
            vol.Optional(CONF_ADAPTIVE_BASELINE): bool,
            vol.Optional(CONF_AWAY_ENTITY): vol.All(str, vol.Length(max=255)),
            vol.Optional(CONF_DIAGNOSTICS_URL): vol.All(str, vol.Length(max=2048)),
            vol.Optional(CONF_FEED_TOKEN): vol.All(str, vol.Length(max=512)),
            vol.Optional(CONF_RECORD_RAW): bool,
            vol.Optional(CONF_LINK_ROOMS): vol.All(str, vol.Length(max=8000)),
        })
        # Manual self-calibration labels: a room stays marked for
        # ``duration`` minutes and the label wins over automatic evidence.
        mark_schema = vol.Schema({
            vol.Required("room_id"): vol.All(str, vol.Length(min=1, max=255)),
            vol.Required("duration"): vol.All(
                vol.Coerce(int), vol.Range(min=1, max=720)),
        })
        hass.services.async_register(
            DOMAIN, "mark_room_empty",
            lambda call: _async_mark_room(hass, call, "empty"),
            schema=mark_schema)
        hass.services.async_register(
            DOMAIN, "mark_room_occupied",
            lambda call: _async_mark_room(hass, call, "occupied_active"),
            schema=mark_schema)
        hass.services.async_register(DOMAIN, "set_options", _async_set_options,
                                     schema=schema)
        hass.services.async_register(
            DOMAIN, "export_raw_samples", _async_export_raw_samples,
            schema=vol.Schema({}),
            supports_response=SupportsResponse.OPTIONAL)
    except Exception:
        _LOGGER.warning("ThreadSense set_options service registration failed",
                        exc_info=True)


async def _async_set_options(hass: HomeAssistant, call) -> None:
    """Merge the given option keys into every loaded entry's options.

    ``async_update_entry`` fires the update listener, which reloads the
    entry; the new coordinator then reads the values via ``entry_value``
    (options take precedence over setup data). ``room_areas``, ``source``
    and ``data`` are deliberately not touched.
    """
    from homeassistant.exceptions import ServiceValidationError

    updates = {key: value for key, value in call.data.items() if value is not None}
    if not updates:
        return
    url = updates.get(CONF_DIAGNOSTICS_URL)
    if isinstance(url, str):
        url = url.strip()
        if url:
            from .config_flow import valid_feed_url

            if not valid_feed_url(url):
                raise ServiceValidationError(
                    "diagnostics_url is not a valid http(s) feed URL")
        updates[CONF_DIAGNOSTICS_URL] = url
    token = updates.get(CONF_FEED_TOKEN)
    if isinstance(token, str):
        updates[CONF_FEED_TOKEN] = token.strip()
    entries = hass.config_entries.async_entries(DOMAIN)
    if not entries:
        return
    for entry in entries:
        try:
            await hass.config_entries.async_update_entry(
                entry, options={**entry.options, **updates})
        except Exception:
            _LOGGER.warning("ThreadSense set_options failed for entry %s",
                            entry.entry_id, exc_info=True)
    # Keys only: values like the feed URL stay out of the log.
    _LOGGER.info("ThreadSense options updated for %d entries: %s",
                 len(entries), sorted(updates))


async def _async_mark_room(hass: HomeAssistant, call, label: str) -> None:
    """Apply a manual calibration label to one room for ``duration`` minutes."""
    from datetime import timedelta

    room_id = str(call.data["room_id"]).strip()
    duration = timedelta(minutes=int(call.data["duration"]))
    for coordinator in hass.data.get(DOMAIN, {}).values():
        try:
            coordinator.mark_room_label(room_id, label, duration)
        except Exception:
            _LOGGER.warning("ThreadSense mark_room failed for entry",
                            exc_info=True)


async def _async_export_raw_samples(hass: HomeAssistant, call) -> dict:
    """Write each entry's buffered raw samples to a local JSONL file.

    Opt-in debug export (``record_raw`` option): the file lands in the HA
    config directory and stays on the HA host — it is never uploaded.
    """
    files = []
    for entry_id, coordinator in list(hass.data.get(DOMAIN, {}).items()):
        if not hasattr(coordinator, "async_export_raw_samples"):
            continue
        try:
            result = await coordinator.async_export_raw_samples()
        except Exception:
            _LOGGER.warning("ThreadSense raw export failed for entry %s",
                            entry_id, exc_info=True)
            continue
        files.append({"entry_id": entry_id, **result})
    return {"files": files}


async def _async_register_export_view(hass: HomeAssistant) -> None:
    """Serve export JSONL files through a view — works on every HA release.

    ``hass.http.register_view`` has been stable for years, unlike the
    static-path helpers whose signatures changed across releases. The view
    is unauthenticated on purpose: same exposure as ``/local/`` static
    paths (LAN-reachable debug data). The filename is strictly validated
    so only ``threadsense_raw_*.jsonl`` files inside the export directory
    can be read — no path traversal.
    """
    from aiohttp import web
    from homeassistant.helpers.http import KEY_HASS, HomeAssistantView

    class RawExportView(HomeAssistantView):
        requires_auth = False
        name = "threadsense_raw_export"
        url = f"{EXPORT_URL_BASE}/{{filename}}"

        async def get(self, request: web.Request, filename: str):
            if (not filename.startswith("threadsense_raw_")
                    or not filename.endswith(".jsonl")):
                raise web.HTTPNotFound
            directory = Path(
                request.app[KEY_HASS].config.path(EXPORT_DIR_NAME))
            path = directory / filename
            if not path.is_file():
                raise web.HTTPNotFound
            return web.FileResponse(path, chunk_size=65536)

        head = get

    hass.http.register_view(RawExportView)


async def _async_register_panel(hass: HomeAssistant) -> None:
    """Register the sidebar calibration panel; failure must not break setup."""
    try:
        # Dedicated export directory. Downloads go through a dedicated
        # HomeAssistantView (stable API across HA releases) — the static-path
        # registration is kept as an additional route where the API exists,
        # but must not be the only way files are served.
        export_dir = hass.config.path(EXPORT_DIR_NAME)
        os.makedirs(export_dir, exist_ok=True)
        try:
            from homeassistant.components.http import StaticPathConfig
            await hass.http.async_register_static_paths(
                [StaticPathConfig(EXPORT_URL_BASE, export_dir,
                                  cache_headers=False)])
        except Exception:
            try:
                # ``register_static_path`` is the older blocking API;
                # deprecated but still present on some releases.
                hass.http.register_static_path(
                    EXPORT_URL_BASE, export_dir, cache_headers=False)
            except Exception:
                _LOGGER.debug("static export path unavailable; "
                              "view route still serves downloads",
                              exc_info=True)
        await _async_register_export_view(hass)
    except Exception:
        _LOGGER.warning("ThreadSense export path registration failed",
                        exc_info=True)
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
            require_admin=False)
        # No config_panel_domain: the device page's settings gear must open
        # the integration options flow, not this panel view.
    except Exception:
        _LOGGER.warning("ThreadSense sidebar panel registration failed",
                        exc_info=True)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    from .coordinator import ThreadSenseCoordinator

    entry.async_on_unload(entry.add_update_listener(_async_options_update_listener))
    coordinator = ThreadSenseCoordinator(hass, entry)
    entry.async_on_unload(coordinator.shutdown_calibration)
    await coordinator.async_config_entry_first_refresh()
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def _async_options_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    # Room maps change the entity set, so a reload is required.
    await hass.config_entries.async_reload(entry.entry_id)


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete the entry's persisted room models when the entry is removed."""
    from homeassistant.helpers.storage import Store

    from .coordinator import MODEL_STORE_VERSION, model_store_key

    await Store(hass, MODEL_STORE_VERSION, model_store_key(entry.entry_id)).async_remove()


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        coordinator = hass.data[DOMAIN].pop(entry.entry_id, None)
        if coordinator is not None:
            try:
                # Persist any pending calibration state; storage failures must
                # never block an unload.
                await coordinator.async_flush_models()
            except Exception:
                _LOGGER.debug("model flush on unload failed", exc_info=True)
    return unload_ok
