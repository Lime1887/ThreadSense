"""UI setup for ThreadSense."""
from __future__ import annotations

import ipaddress
import re

import voluptuous as vol
from yarl import URL
from homeassistant import config_entries
from homeassistant.const import CONF_NAME
from homeassistant.core import callback
from homeassistant.helpers import selector

from .const import (CONF_AUTO_BASELINE, CONF_DIAGNOSTICS_URL, CONF_LINK_ROOMS,
                    CONF_OCCUPIED_THRESHOLD, CONF_ROOM_AREAS, CONF_SCAN_INTERVAL,
                    CONF_SIMULATOR_SCENARIO, CONF_SOURCE, DEFAULT_SCAN_INTERVAL,
                    DOMAIN, MAX_SCAN_INTERVAL, MIN_SCAN_INTERVAL)
from .core.rooms import (entry_value, normalize_room_id, parse_link_room_map)

SCENARIOS = ["empty", "static_presence", "movement", "interference", "drift"]
SOURCES = ["simulator", "matter_thread_diagnostics", "thread_neighbor_feed",
           "thread_diagnostic_preview"]
FEED_SOURCE = "thread_neighbor_feed"
MATTER_SOURCE = "matter_thread_diagnostics"
DEFAULT_FEED_PATH = "/feed.json"
# An advertised path is only a path: no userinfo (@), scheme, host, query,
# backslashes or whitespace, so it cannot redirect the URL to another host.
_SAFE_FEED_PATH = re.compile(r"/[A-Za-z0-9._~%/-]*")


def discovered_feed_url(host, port, raw_path) -> str | None:
    """Feed URL for an mDNS-advertised exporter, or ``None`` if unusable.

    Every part comes from the LAN advertisement, so it is untrusted: an
    unsafe path falls back to the default, and the URL is built with yarl
    rather than string formatting.
    """
    if isinstance(raw_path, bytes):
        raw_path = raw_path.decode("utf-8", "replace")
    path = raw_path if (isinstance(raw_path, str) and _SAFE_FEED_PATH.fullmatch(raw_path)
                        and "//" not in raw_path) else DEFAULT_FEED_PATH
    host = str(host or "").rstrip(".").strip("[]")
    if not _acceptable_feed_host(host):
        return None
    try:
        port = int(port)
    except (TypeError, ValueError):
        return None
    if not 1 <= port <= 65535:
        return None
    try:
        return str(URL.build(scheme="http", host=host, port=port, path=path))
    except (TypeError, ValueError):
        return None


def _acceptable_feed_host(host: str) -> bool:
    """mDNS hostname (``*.local``) or a LAN IP; never loopback/metadata/multicast.

    IPv6 link-local (``fe80::``) stays allowed: it is normal for mDNS peers.
    """
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return host.lower().endswith(".local") and len(host) > len(".local")
    return acceptable_feed_ip(ip)


def acceptable_feed_ip(ip) -> bool:
    """IP policy for discovered feeds; IPv4 embedded in IPv6 is judged as IPv4."""
    if ip.version == 6 and ip.ipv4_mapped is not None:  # e.g. ::ffff:169.254.169.254
        ip = ip.ipv4_mapped
    if ip.is_loopback or ip.is_unspecified or ip.is_multicast or ip.is_reserved:
        return False
    if ip.version == 4 and ip.is_link_local:  # 169.254.0.0/16, incl. cloud metadata
        return False
    return True

_LINK_ROOMS_HINT = (
    "Optional room-wise setup: one assignment per line. Left side may be a "
    "full link id, an observer/node name (covers all its links) or an "
    "'observer:' prefix; right side is the room id, e.g. 'node-1 = living_room'. "
    "Room ids matching a Home Assistant area name or id place the entities "
    "into that area. Links without a mapping are reported under 'unassigned'. "
    "Room labels describe areas only, never people."
)

_FEED_URL_HINT = (
    "HTTP(S) endpoint returning a JSON array of neighbor-diagnostics nodes "
    "(or an object with a 'nodes' array). Each node needs an observer id and "
    "NeighborTable rows with real fields like LastRssi, AverageRssi, LQI, Age. "
    "No data is invented; feeds without measured values report "
    "insufficient_thread_diagnostics."
)


def _opt(key, default):
    return vol.Optional(key, default=default)


_SCAN_INTERVAL_VALUE = vol.All(vol.Coerce(int), vol.Range(min=MIN_SCAN_INTERVAL, max=MAX_SCAN_INTERVAL))
_OCCUPIED_THRESHOLD_VALUE = vol.All(vol.Coerce(float), vol.Range(min=0.3, max=0.9))


def _scan_interval_key(default):
    return vol.Optional(CONF_SCAN_INTERVAL, default=default)


class ThreadSenseConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def _discovered_feed_url(self) -> str:
        return getattr(self, "_discovered_feed", "") or ""

    def _default_source(self) -> str:
        return FEED_SOURCE if self._discovered_feed_url() else "simulator"

    async def async_step_zeroconf(self, discovery_info):
        """Pre-fill the neighbor-feed source from an advertised feed service."""
        # Only one ThreadSense entry is allowed; don't re-offer it.
        await self.async_set_unique_id("threadsense_default")
        self._abort_if_unique_id_configured()
        # A *.local name is resolved again at fetch time, and the advertiser
        # also controls that answer; at least the address HA resolved for the
        # advertisement must pass the same policy.
        try:
            resolved = ipaddress.ip_address(str(discovery_info.ip_address))
        except ValueError:
            return self.async_abort(reason="invalid_discovery_info")
        if not acceptable_feed_ip(resolved):
            return self.async_abort(reason="invalid_discovery_info")
        props = discovery_info.properties or {}
        url = discovered_feed_url(discovery_info.hostname or discovery_info.ip_address,
                                  discovery_info.port,
                                  props.get("path") or props.get(b"path"))
        if url is None:
            return self.async_abort(reason="invalid_discovery_info")
        self._discovered_feed = url
        return await self.async_step_user()

    async def async_step_user(self, user_input=None):
        errors = {}
        if user_input is not None:
            source = user_input[CONF_SOURCE]
            if source == FEED_SOURCE:
                url = (user_input.get(CONF_DIAGNOSTICS_URL) or "").strip()
                if not url:
                    errors["base"] = "missing_feed_url"
                elif not url.startswith(("http://", "https://")):
                    errors["base"] = "invalid_feed_url"
            elif source == MATTER_SOURCE and not self.hass.config_entries.async_loaded_entries("matter"):
                errors["base"] = "matter_not_loaded"
            if not errors:
                # A pending discovery card holds the same unique id; a user
                # submission must win over it, not abort as "in progress".
                await self.async_set_unique_id("threadsense_default", raise_on_progress=False)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(title=user_input[CONF_NAME], data=user_input)
        schema = vol.Schema({
            vol.Required(CONF_NAME, default="ThreadSense"): str,
            vol.Required(CONF_SOURCE, default=self._default_source()): vol.In(SOURCES),
            vol.Optional(CONF_SIMULATOR_SCENARIO, default="movement"): vol.In(SCENARIOS),
            _opt(CONF_DIAGNOSTICS_URL, default=self._discovered_feed_url()): str,
            _opt(CONF_LINK_ROOMS, default=""): str,
            _opt(CONF_ROOM_AREAS, default=[]): selector.AreaSelector(
                selector.AreaSelectorConfig(multiple=True)),
            _scan_interval_key(DEFAULT_SCAN_INTERVAL): _SCAN_INTERVAL_VALUE,
            _opt(CONF_OCCUPIED_THRESHOLD, default=0.55): _OCCUPIED_THRESHOLD_VALUE,
        })
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors,
                                    description_placeholders={
                                        "link_rooms_hint": _LINK_ROOMS_HINT,
                                        "feed_url_hint": _FEED_URL_HINT})

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        # Modern HA sets ``handler``/``hass`` itself; ``config_entry`` is a
        # read-only property resolved from them, so no constructor args.
        return ThreadSenseOptionsFlow()


class ThreadSenseOptionsFlow(config_entries.OptionsFlow):
    """Two-step options flow: global settings, then per-room device/threshold setup."""

    def _value(self, key, default=None):
        return entry_value(self.config_entry, key, default)

    async def async_step_init(self, user_input=None):
        if user_input is not None:
            self._pending_global = user_input
            return await self.async_step_rooms()
        return self.async_show_form(step_id="init", data_schema=vol.Schema({
            vol.Optional(CONF_SIMULATOR_SCENARIO,
                         default=self._value(CONF_SIMULATOR_SCENARIO, "movement")):
                vol.In(SCENARIOS),
            _opt(CONF_DIAGNOSTICS_URL, default=self._value(CONF_DIAGNOSTICS_URL, "")): str,
            _opt(CONF_LINK_ROOMS, default=self._value(CONF_LINK_ROOMS, "")): str,
            _opt(CONF_ROOM_AREAS, default=self._value(CONF_ROOM_AREAS, [])): selector.AreaSelector(
                selector.AreaSelectorConfig(multiple=True)),
            _opt(CONF_AUTO_BASELINE, default=bool(self._value(CONF_AUTO_BASELINE, False))): bool,
            _scan_interval_key(self._value(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)): _SCAN_INTERVAL_VALUE,
            _opt(CONF_OCCUPIED_THRESHOLD, default=self._value(CONF_OCCUPIED_THRESHOLD, 0.55)): _OCCUPIED_THRESHOLD_VALUE,
        }), description_placeholders={
            "link_rooms_hint": _LINK_ROOMS_HINT,
            "feed_url_hint": _FEED_URL_HINT})

    # -- per-room step ---------------------------------------------------------

    def _pending(self) -> dict:
        return getattr(self, "_pending_global", {}) or {}

    def _room_ids(self) -> list[str]:
        """Union of rooms from the pending form, existing config and text mapping."""
        pending = self._pending()
        rooms: set[str] = set()
        areas = pending.get(CONF_ROOM_AREAS, self._value(CONF_ROOM_AREAS, [])) or []
        for area in areas:
            rooms.add(normalize_room_id(str(area)))
        existing = entry_value(self.config_entry, "rooms", {})
        if isinstance(existing, dict):
            rooms.update(normalize_room_id(str(k)) for k in existing)
        text = pending.get(CONF_LINK_ROOMS, self._value(CONF_LINK_ROOMS, "")) or ""
        rooms.update(parse_link_room_map(text).values())
        return sorted(rooms)

    def _known_link_keys(self) -> list[str]:
        """Discovered link ids plus their observer prefixes, for the selectors."""
        keys: set[str] = set()
        coordinator = (self.hass.data.get(DOMAIN, {}) or {}).get(self.config_entry.entry_id)
        links = ((coordinator.data or {}).get("links") or {}) if coordinator else {}
        for link_id in links:
            keys.add(str(link_id))
            keys.add(str(link_id).split(":", 1)[0])
        existing = entry_value(self.config_entry, "rooms", {})
        if isinstance(existing, dict):
            for cfg in existing.values():
                if isinstance(cfg, dict):
                    keys.update(str(k) for k in cfg.get("links") or [])
        return sorted(keys)

    def _existing_room_cfg(self, room_id: str) -> dict:
        existing = entry_value(self.config_entry, "rooms", {})
        if isinstance(existing, dict):
            cfg = existing.get(room_id) or existing.get(normalize_room_id(room_id)) or {}
            if isinstance(cfg, dict):
                return cfg
        return {}

    async def async_step_rooms(self, user_input=None):
        if user_input is not None:
            pending = self._pending()
            data = dict(pending)
            rooms: dict[str, dict] = {}
            for room_id in self._room_ids():
                links = [str(x) for x in (user_input.get(f"links_{room_id}") or [])]
                threshold = user_input.get(f"thr_{room_id}")
                cfg: dict = {}
                if links:
                    cfg["links"] = links
                if threshold not in (None, ""):
                    cfg["threshold"] = float(threshold)
                if cfg:
                    rooms[room_id] = cfg
            data["rooms"] = rooms
            return self.async_create_entry(title="", data=data)

        room_ids = self._room_ids()
        if not room_ids:
            return self.async_create_entry(title="", data=self._pending())

        known = self._known_link_keys()
        schema_dict = {}
        for room_id in room_ids:
            existing = self._existing_room_cfg(room_id)
            schema_dict[vol.Optional(f"links_{room_id}", default=list(existing.get("links") or []))] = (
                selector.SelectSelector(selector.SelectSelectorConfig(
                    options=known, multiple=True, custom_value=True, mode="list")))
            schema_dict[vol.Optional(f"thr_{room_id}", default=existing.get("threshold"))] = vol.Any(
                "", None, vol.All(vol.Coerce(float), vol.Range(min=0.3, max=0.9)))
        return self.async_show_form(step_id="rooms", data_schema=vol.Schema(schema_dict),
                                    description_placeholders={
                                        "room_step_hint": (
                                            "Per room: pick which observer/node names or link "
                                            "ids feed this room's model (free text allowed), "
                                            "and optionally override the occupied threshold.")})
