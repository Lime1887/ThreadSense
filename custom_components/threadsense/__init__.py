"""ThreadSense custom integration.

This module stays importable without Home Assistant installed so the pure
core under ``.core`` can be exercised by repository tests. Heavy imports are
deferred into the setup functions.
"""
from __future__ import annotations

import logging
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
        from homeassistant.helpers.service import async_register_admin_service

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
        # Handlers must be real coroutine functions: a sync ``lambda`` that
        # returns a coroutine is registered as a callback job and HA never
        # awaits the coroutine — the service then silently does nothing.
        async def _mark_empty(call):
            return await _async_mark_room(hass, call, "empty")

        async def _mark_occupied(call):
            return await _async_mark_room(hass, call, "occupied_active")

        async def _teach(call):
            return await _async_teach_room(hass, call)

        async def _set_options(call):
            return await _async_set_options(hass, call)

        async def _export_raw(call):
            await _async_require_admin(hass, call)
            result = await _async_export_raw_samples(hass, call)
            # TTL hygiene: export files sit on static routes without login,
            # so they must not linger. Drop files older than the TTL on
            # every export; the panel additionally purges right after a
            # successful download via purge_raw_exports.
            try:
                await hass.async_add_executor_job(
                    _prune_raw_export_files, _export_dirs(hass),
                    RAW_EXPORT_FILE_TTL_SECONDS)
            except Exception:  # noqa: BLE001 - hygiene must not break export
                _LOGGER.debug("raw export TTL prune failed", exc_info=True)
            return result

        async def _purge_raw_exports(call):
            await _async_require_admin(hass, call)
            removed = await hass.async_add_executor_job(
                _prune_raw_export_files, _export_dirs(hass), None)
            if removed:
                _LOGGER.info(
                    "ThreadSense export purge removed %d file(s)", removed)

        # Manual self-calibration labels: a room stays marked for
        # ``duration`` minutes and the label wins over automatic evidence.
        mark_schema = vol.Schema({
            vol.Required("room_id"): vol.All(str, vol.Length(min=1, max=255)),
            vol.Required("duration"): vol.All(
                vol.Coerce(int), vol.Range(min=1, max=720)),
        })
        # Every mutating ThreadSense service is admin-only: set_options can
        # repoint diagnostics_url (the next poll would then send the feed
        # Bearer token to an attacker host), export_raw_samples publishes
        # RF/HA-state data, and mark/teach poison calibration labels. HA's
        # admin registration cannot carry ``supports_response`` on this
        # version, so the response-returning services enforce the same
        # check in their wrappers below.
        async_register_admin_service(
            hass, DOMAIN, "mark_room_empty", _mark_empty, mark_schema)
        async_register_admin_service(
            hass, DOMAIN, "mark_room_occupied", _mark_occupied, mark_schema)
        # Instant teach: the user declares the room's current state and the
        # model commits the last ~15 min of eligible samples as that
        # reference right away (trusted like a capture, no timed session).
        teach_schema = vol.Schema({
            vol.Required("room_id"): vol.All(str, vol.Length(min=1, max=255)),
            vol.Required("label"): vol.In(["empty", "occupied"]),
        })
        async_register_admin_service(
            hass, DOMAIN, "teach_room", _teach, teach_schema)
        async_register_admin_service(
            hass, DOMAIN, "set_options", _set_options, schema)
        hass.services.async_register(
            DOMAIN, "export_raw_samples", _export_raw,
            schema=vol.Schema({}),
            supports_response=SupportsResponse.OPTIONAL)
        # Manual hygiene for the unauthenticated static export routes: the
        # panel calls this right after a successful download.
        async_register_admin_service(
            hass, DOMAIN, "purge_raw_exports", _purge_raw_exports,
            vol.Schema({}))
    except Exception:
        _LOGGER.warning("ThreadSense set_options service registration failed",
                        exc_info=True)


# Raw export files are served by HA's unauthenticated static routes, so they
# are transient by design: files older than this are deleted on the next
# export, and the panel purges them immediately after download.
RAW_EXPORT_FILE_TTL_SECONDS = 3600
_RAW_EXPORT_PATTERN = "threadsense_raw_*.jsonl"


def _export_dirs(hass: HomeAssistant) -> list[Path]:
    """Directories that serve raw exports; mirrors coordinator targets."""
    dirs: list[Path] = []
    try:
        config = getattr(hass, "config", None)
        www = config.path("www") if config is not None else None
    except Exception:  # noqa: BLE001 - fallback target still applies
        www = None
    if www and Path(www).is_dir():
        dirs.append(Path(www) / "threadsense_exports")
    dirs.append(Path(__file__).resolve().parent / "www" / EXPORT_DIR_NAME)
    return dirs


def _prune_raw_export_files(directories, max_age_seconds=None) -> int:
    """Delete export JSONL files; with ``max_age_seconds`` only stale ones.

    Returns the number of files removed. Missing directories and
    individual file errors are skipped — hygiene must never raise.
    """
    import time

    now = time.time()
    removed = 0
    for directory in directories:
        try:
            candidates = list(Path(directory).glob(_RAW_EXPORT_PATTERN))
        except OSError:
            continue
        for path in candidates:
            try:
                if (max_age_seconds is not None
                        and now - path.stat().st_mtime <= max_age_seconds):
                    continue
                path.unlink()
                removed += 1
            except OSError:
                continue
    return removed


async def _async_require_admin(hass: HomeAssistant, call) -> None:
    """Admin gate for response-returning services.

    ``async_register_admin_service`` cannot carry ``supports_response`` on
    this HA version, so services that return a response enforce the same
    rule themselves: calls without a user id (internal) pass, named users
    must be admins — identical semantics to HA's admin services.
    """
    user_id = getattr(call.context, "user_id", None)
    if not user_id:
        return
    from homeassistant.exceptions import UnknownUser, Unauthorized

    user = await hass.auth.async_get_user(user_id)
    if user is None:
        raise UnknownUser(context=call.context)
    if not user.is_admin:
        raise Unauthorized(context=call.context)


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
    if CONF_DIAGNOSTICS_URL in updates or CONF_FEED_TOKEN in updates:
        # Surface (never block on) a cleartext-token warning for the
        # resulting effective url+token pair of each entry.
        from .config_flow import warn_insecure_feed_token
        from .core.rooms import entry_value

        for entry in entries:
            url = updates.get(CONF_DIAGNOSTICS_URL)
            if url is None:
                url = entry_value(entry, CONF_DIAGNOSTICS_URL, "") or ""
            token = updates.get(CONF_FEED_TOKEN)
            if token is None:
                token = entry_value(entry, CONF_FEED_TOKEN, "") or ""
            warn_insecure_feed_token(hass, url, token)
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


async def _async_teach_room(hass: HomeAssistant, call) -> None:
    """Commit the room's recent samples as a user-declared reference.

    ``teach_room`` returns ``False`` on rejection (too few samples, capture
    running, room unknown); that must surface as a service error so callers
    get an honest confirmation instead of a silent success.
    """
    from homeassistant.exceptions import ServiceValidationError

    from .core.rooms import normalize_room_id

    room_id = normalize_room_id(str(call.data["room_id"]).strip())
    kind = str(call.data["label"])
    accepted = False
    for coordinator in hass.data.get(DOMAIN, {}).values():
        # Only entries that actually know the room may answer; calling
        # teach_room on the others would log a spurious rejection.
        if room_id not in getattr(coordinator, "room_models", {}):
            continue
        try:
            if coordinator.teach_room(room_id, kind):
                accepted = True
        except Exception:
            _LOGGER.warning("ThreadSense teach_room failed for entry",
                            exc_info=True)
    if not accepted:
        raise ServiceValidationError(
            "teach rejected: not enough recent samples, unknown room, "
            "or a capture is running (see the ThreadSense notification)")


async def _async_export_raw_samples(hass: HomeAssistant, call) -> dict:
    """Write each entry's buffered raw samples to local JSONL files.

    Opt-in debug export (``record_raw`` option): files land in the HA
    config directory / integration ``www`` tree and stay on the HA host —
    they are never uploaded. Per-entry failures are reported in ``errors``
    instead of being silently dropped, so callers see *why* an export
    produced no download.
    """
    files = []
    errors = []
    for entry_id, coordinator in list(hass.data.get(DOMAIN, {}).items()):
        if not hasattr(coordinator, "async_export_raw_samples"):
            continue
        try:
            result = await coordinator.async_export_raw_samples()
        except Exception as err:  # noqa: BLE001 - report, don't hide
            _LOGGER.warning("ThreadSense raw export failed for entry %s",
                            entry_id, exc_info=True)
            errors.append({"entry_id": entry_id,
                           "error": f"{type(err).__name__}: {err}"})
            continue
        files.append({"entry_id": entry_id, **result})
    return {"files": files, "errors": errors}


async def _async_register_panel(hass: HomeAssistant) -> None:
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
