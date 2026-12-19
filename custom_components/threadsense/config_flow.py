"""UI setup for ThreadSense."""
from __future__ import annotations

import ipaddress
import logging
import re
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.const import CONF_NAME
from homeassistant.core import callback
from homeassistant.helpers import selector
from yarl import URL

from .areas import matter_device_area_ids
from .const import (
    CONF_ADAPTIVE_BASELINE,
    CONF_AUTO_BASELINE,
    CONF_AUTO_THRESHOLD,
    CONF_AWAY_ENTITY,
    CONF_CALIBRATION_SOURCES,
    CONF_DIAGNOSTICS_URL,
    CONF_FEED_TOKEN,
    CONF_LINK_ROOMS,
    CONF_OCCUPIED_THRESHOLD,
    CONF_RECORD_RAW,
    CONF_ROOM_AREAS,
    CONF_SCAN_INTERVAL,
    CONF_SOURCE,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    MAX_SCAN_INTERVAL,
    MIN_SCAN_INTERVAL,
)
from .core.calibration_labels import validate_label_source
from .core.rooms import entity_rooms, entry_value, normalize_room_id

_LOGGER = logging.getLogger(__name__)

MATTER_SOURCE = "matter_thread_diagnostics"
FEED_SOURCE = "thread_neighbor_feed"
# Recommended first: reads diagnostics HA's Matter integration already caches.
SOURCES = [MATTER_SOURCE, FEED_SOURCE]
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
    if isinstance(host, bytes):
        host = host.decode("utf-8", "replace")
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


def valid_feed_url(url: object) -> bool:
    """A usable http(s) feed URL: parseable and with a real host.

    Scheme-prefix checks alone accept ``http://`` or ``https://?x``; parsing
    keeps malformed values out of the stored entry and the poller.
    """
    if not isinstance(url, str) or not url.strip():
        return False
    try:
        parsed = URL(url.strip())
    except ValueError:
        return False
    return parsed.scheme in {"http", "https"} and bool(parsed.host)


def insecure_feed_token_url(url: object, token: object) -> bool:
    """True when a feed token would be sent over cleartext ``http://``.

    The coordinator sends ``Authorization: Bearer <token>`` on every poll,
    so an ``http://`` feed URL exposes the credential to anyone on the
    path. ``https://`` and token-less feeds are fine.
    """
    if not isinstance(url, str) or not url.strip():
        return False
    if not token or not str(token).strip():
        return False
    try:
        return URL(url.strip()).scheme == "http"
    except ValueError:
        return False


def warn_insecure_feed_token(hass, url: object, token: object) -> bool:
    """Surface a cleartext-token warning; never blocks the calling flow.

    Existing http feeds must keep working, so this warns (log + persistent
    notification) instead of rejecting the configuration.
    """
    if not insecure_feed_token_url(url, token):
        return False
    _LOGGER.warning(
        "ThreadSense feed token is sent unencrypted: feed URL %r uses "
        "plain http; use https or a trusted LAN feed", url)
    try:
        from homeassistant.components import persistent_notification

        persistent_notification.async_create(
            hass,
            "ThreadSense sends the feed token as an Authorization header, "
            "but the diagnostics feed URL uses plain http, so the token "
            "crosses the network unencrypted. Use an https feed URL or "
            "accept this only on a trusted LAN.",
            "ThreadSense insecure feed")
    except Exception:  # noqa: BLE001 - a warning must never break a flow
        pass
    return True


_SOURCE_DESCRIPTIONS = {
    MATTER_SOURCE: (
        "Reads the Thread neighbor diagnostics that your Matter-over-Thread "
        "devices already report to Home Assistant. No URL or extra hardware "
        "needed — each room uses the devices assigned to its Home Assistant "
        "area."),
    FEED_SOURCE: (
        "Polls a JSON endpoint that exposes Thread neighbor diagnostics "
        "(e.g. produced by tools/otbr_neighbor_feed.py on an OTBR host)."),
}

_ROOM_AREAS_HINT = (
    "Pick the Home Assistant areas ThreadSense should monitor. Each selected "
    "area becomes a room with its own presence sensors. For the Matter source, "
    "the Thread devices assigned to an area feed that area's calculation; "
    "devices in other areas or without an area report under 'unassigned'."
)

_LINK_ROOMS_HINT = (
    "Optional manual override, one assignment per line: left side is an "
    "observer/node name (covers all its links) or a full link id, right side "
    "is the room id, e.g. 'matter-5 = kitchen'. Leave empty to use the "
    "automatic device-area mapping."
)

_FEED_URL_HINT = (
    "HTTP(S) endpoint returning a JSON array of neighbor-diagnostics nodes "
    "(or an object with a 'nodes' array). Each node needs an observer id and "
    "NeighborTable rows with real fields like LastRssi, AverageRssi, LQI, Age. "
    "No data is invented; feeds without measured values report "
    "insufficient_thread_diagnostics."
)

_FEED_TOKEN_HINT = (
    "Optional shared secret for feeds that require authentication "
    "(otbr_neighbor_feed.py --token). Sent as an 'Authorization: Bearer' "
    "header — never put it into the URL. Leave empty for open feeds. "
    "Warning: with a plain http:// feed URL the token crosses the network "
    "unencrypted; prefer https."
)

_SCAN_INTERVAL_HINT = (
    "How often ThreadSense polls the diagnostics source (2-3600 s). Shorter "
    "intervals react faster but increase Matter/feed traffic; the Matter "
    "source additionally refreshes each node's tables roughly every 30 s "
    "(batched into one read per node), so values update slower than this "
    "interval but faster than before."
)

_OCCUPIED_THRESHOLD_HINT = (
    "Room score (0.0-1.0) at or above which a room counts as occupied "
    "(0.3-0.9). Lower values detect motion more easily but also react to "
    "ordinary RF noise; higher values need stronger evidence."
)

_AUTO_BASELINE_HINT = (
    "Commissioning shortcut: once a room has enough link evidence, an empty "
    "baseline capture starts automatically instead of via the per-room "
    "Capture buttons. Only enable while the rooms are actually empty — the "
    "baseline is learned from whatever is measured during the window."
)

_ADAPTIVE_BASELINE_HINT = (
    "Continuous adaptation: while calibrated, in-band samples keep refining "
    "each room's empty baseline so slow environmental drift does not "
    "accumulate. Only samples already close to the baseline are absorbed — "
    "sustained out-of-band signals (likely occupancy) never shift it. This "
    "is label-free drift tracking, not self-training on predictions."
)

_AWAY_ENTITY_HINT = (
    "Optional entity that declares 'home empty' for away mode — e.g. a "
    "person or device_tracker entity reporting not_home/away, or a dedicated "
    "switch/input_boolean helper that is on while nobody is home. The "
    "absence must persist for about 30 seconds before away mode switches on, "
    "so brief tracker flaps cannot trigger it. It only adds the declaration; "
    "it never turns away mode off by itself while the manual switch is on. "
    "Unknown or unavailable states change nothing. Binary sensors are not "
    "accepted: their 'off' state means 'no detection', not an empty home. "
    "Leave empty to control away mode only via the switch."
)

_RECORD_RAW_HINT = (
    "Debug only: buffer the raw per-link RF measurements in memory "
    "(bounded, roughly the last 1-2 hours) so they can be exported locally "
    "via the threadsense.export_raw_samples service for offline analysis. "
    "Nothing is sent anywhere; turn off when done."
)

# Domains whose absence states the coordinator treats as an 'home empty'
# declaration for the away entity option. binary_sensor is intentionally
# excluded: 'off' only means the sensor detects nothing, which is normal
# while people are home.
_CALIBRATION_HINT = (
    "Optional self-calibration sources. Home presence entities (person / "
    "device_tracker) and an alarm panel let ThreadSense prove whole-house "
    "absence; per-room motion, quiet-occupancy (TV, bed, seat, PC) and door "
    "sensors provide positive room evidence. Entities that could reflect "
    "ThreadSense's own output (threadsense or fused area-occupancy platforms) "
    "are rejected. Everything stays area-level and anonymous; unknown stays "
    "unknown. Leave empty to use manual captures and away mode only."
)

_AWAY_ENTITY_DOMAINS = ["person", "device_tracker", "switch", "input_boolean"]

# Calibration-source entity pickers: only domains whose states can carry
# real evidence are offered. fused/threadsense platforms are rejected by
# validate_label_source regardless of domain.
_CAL_HOME_PRESENCE_DOMAINS = ["person", "device_tracker"]
_CAL_ACTIVITY_DOMAINS = ["binary_sensor", "sensor"]
_CAL_QUIET_DOMAINS = ["binary_sensor", "sensor", "media_player"]
_CAL_DOOR_DOMAINS = ["binary_sensor"]
_CAL_ALARM_DOMAINS = ["alarm_control_panel"]
# "unassigned" aggregates cross-room links; it never gets calibration sources.
_UNASSIGNED_ROOM = "unassigned"


def _opt(key, default):
    return vol.Optional(key, default=default)


_SCAN_INTERVAL_VALUE = vol.All(vol.Coerce(int), vol.Range(min=MIN_SCAN_INTERVAL, max=MAX_SCAN_INTERVAL))
_OCCUPIED_THRESHOLD_VALUE = vol.All(vol.Coerce(float), vol.Range(min=0.3, max=0.9))
_FEED_TOKEN_VALUE = vol.All(str, vol.Length(max=512))


def _scan_interval_key(default):
    return vol.Optional(CONF_SCAN_INTERVAL, default=default)


class ThreadSenseConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def _discovered_feed_url(self) -> str:
        return getattr(self, "_discovered_feed", "") or ""

    def _default_source(self) -> str:
        return FEED_SOURCE if self._discovered_feed_url() else MATTER_SOURCE

    def _pending(self) -> dict:
        return getattr(self, "_pending_user", {}) or {}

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
            if source == MATTER_SOURCE and not self.hass.config_entries.async_loaded_entries("matter"):
                errors["base"] = "matter_not_loaded"
            if not errors:
                self._pending_user = {CONF_NAME: user_input[CONF_NAME],
                                      CONF_SOURCE: source}
                return await self.async_step_details()
        schema = vol.Schema({
            vol.Required(CONF_NAME, default="ThreadSense"): str,
            vol.Required(CONF_SOURCE, default=self._default_source()): vol.In(SOURCES),
        })
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors,
                                    description_placeholders={
                                        "source_matter": _SOURCE_DESCRIPTIONS[MATTER_SOURCE],
                                        "source_feed": _SOURCE_DESCRIPTIONS[FEED_SOURCE]})

    async def async_step_details(self, user_input=None):
        """Pick the rooms (HA areas) and, for the feed source, its URL."""
        pending = self._pending()
        if CONF_NAME not in pending:
            # Reached without the user step (e.g. a restarted flow); restart
            # cleanly instead of crashing on a missing entry title.
            return await self.async_step_user()
        source = pending.get(CONF_SOURCE, MATTER_SOURCE)
        errors = {}
        if user_input is not None:
            url = (user_input.get(CONF_DIAGNOSTICS_URL) or "").strip()
            if source == FEED_SOURCE:
                if not url:
                    errors["base"] = "missing_feed_url"
                elif not valid_feed_url(url):
                    errors["base"] = "invalid_feed_url"
            if not errors:
                data = dict(pending)
                data[CONF_ROOM_AREAS] = list(user_input.get(CONF_ROOM_AREAS) or [])
                link_rooms = (user_input.get(CONF_LINK_ROOMS) or "").strip()
                if link_rooms:
                    data[CONF_LINK_ROOMS] = link_rooms
                if source == FEED_SOURCE:
                    data[CONF_DIAGNOSTICS_URL] = url
                    token = (user_input.get(CONF_FEED_TOKEN) or "").strip()
                    if token:
                        data[CONF_FEED_TOKEN] = token
                    warn_insecure_feed_token(self.hass, url, token)
                # A pending discovery card holds the same unique id; a user
                # submission must win over it, not abort as "in progress".
                await self.async_set_unique_id("threadsense_default", raise_on_progress=False)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(title=data[CONF_NAME], data=data)

        default_areas = sorted(matter_device_area_ids(self.hass)) if source == MATTER_SOURCE else []
        schema_dict = {
            vol.Required(CONF_ROOM_AREAS, default=default_areas): selector.AreaSelector(
                selector.AreaSelectorConfig(multiple=True)),
        }
        if source == FEED_SOURCE:
            schema_dict[vol.Required(CONF_DIAGNOSTICS_URL,
                                     default=self._discovered_feed_url())] = str
            schema_dict[vol.Optional(CONF_FEED_TOKEN, default="")] = _FEED_TOKEN_VALUE
        schema_dict[vol.Optional(CONF_LINK_ROOMS, default="")] = str
        return self.async_show_form(step_id="details", data_schema=vol.Schema(schema_dict),
                                    errors=errors,
                                    description_placeholders={
                                        "room_areas_hint": _ROOM_AREAS_HINT,
                                        "link_rooms_hint": _LINK_ROOMS_HINT,
                                        "feed_url_hint": _FEED_URL_HINT,
                                        "feed_token_hint": _FEED_TOKEN_HINT})

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        # Modern HA sets ``handler``/``hass`` itself; ``config_entry`` is a
        # read-only property resolved from them, so no constructor args.
        return ThreadSenseOptionsFlow()


class ThreadSenseOptionsFlow(config_entries.OptionsFlow):
    """Single options step: rooms, polling and detection tuning."""

    _pending_options: dict[str, Any] | None = None

    def _value(self, key, default=None):
        return entry_value(self.config_entry, key, default)

    @staticmethod
    def _valid_feed_url(url: str) -> bool | None:
        """``None`` = empty (allowed: reports unavailable), else parse check."""
        if not url:
            return None
        return valid_feed_url(url)

    async def async_step_init(self, user_input=None):
        errors = {}
        if user_input is not None:
            source = self._value(CONF_SOURCE, MATTER_SOURCE)
            if source == FEED_SOURCE:
                url = (user_input.get(CONF_DIAGNOSTICS_URL) or "").strip()
                valid = self._valid_feed_url(url)
                if valid is False:
                    errors["base"] = "invalid_feed_url"
                else:
                    user_input = {**user_input, CONF_DIAGNOSTICS_URL: url,
                                  CONF_FEED_TOKEN: (user_input.get(CONF_FEED_TOKEN) or "").strip()}
                    warn_insecure_feed_token(
                        self.hass, url, user_input.get(CONF_FEED_TOKEN))
            # A cleared entity picker submits an empty value; store nothing
            # rather than a blank string so the option reads as unset.
            away = user_input.get(CONF_AWAY_ENTITY)
            if not isinstance(away, str) or not away.strip():
                user_input = {k: v for k, v in user_input.items()
                              if k != CONF_AWAY_ENTITY}
            if not errors:
                self._pending_options = user_input
                return await self.async_step_calibration()
        source = self._value(CONF_SOURCE, MATTER_SOURCE)
        is_feed = source == FEED_SOURCE
        areas = self._value(CONF_ROOM_AREAS, []) or []
        if isinstance(areas, str):
            areas = [areas]
        schema_dict = {
            vol.Optional(CONF_ROOM_AREAS, default=list(areas)):
                selector.AreaSelector(selector.AreaSelectorConfig(multiple=True)),
            _opt(CONF_LINK_ROOMS, default=self._value(CONF_LINK_ROOMS, "")): str,
            _scan_interval_key(self._value(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)): _SCAN_INTERVAL_VALUE,
            _opt(CONF_OCCUPIED_THRESHOLD, default=self._value(CONF_OCCUPIED_THRESHOLD, 0.55)): _OCCUPIED_THRESHOLD_VALUE,
            _opt(CONF_AUTO_BASELINE, default=bool(self._value(CONF_AUTO_BASELINE, False))): bool,
            _opt(CONF_AUTO_THRESHOLD,
                 default=bool(self._value(CONF_AUTO_THRESHOLD, True))): bool,
            _opt(CONF_ADAPTIVE_BASELINE,
                 default=bool(self._value(CONF_ADAPTIVE_BASELINE, False))): bool,
            _opt(CONF_RECORD_RAW,
                 default=bool(self._value(CONF_RECORD_RAW, False))): bool,
            _opt(CONF_AWAY_ENTITY,
                 default=self._value(CONF_AWAY_ENTITY) or None):
                selector.EntitySelector(
                    selector.EntitySelectorConfig(domain=_AWAY_ENTITY_DOMAINS)),
        }
        if is_feed:
            schema_dict[vol.Required(CONF_DIAGNOSTICS_URL,
                                     default=self._value(CONF_DIAGNOSTICS_URL, ""))] = str
            schema_dict[_opt(CONF_FEED_TOKEN,
                             default=self._value(CONF_FEED_TOKEN, ""))] = _FEED_TOKEN_VALUE
        return self.async_show_form(step_id="init", data_schema=vol.Schema(schema_dict),
                                    errors=errors,
                                    description_placeholders={
                                        "room_areas_hint": _ROOM_AREAS_HINT,
                                        "link_rooms_hint": _LINK_ROOMS_HINT,
                                        "feed_url_hint": _FEED_URL_HINT,
                                        "feed_token_hint": _FEED_TOKEN_HINT,
                                        "scan_interval_hint": _SCAN_INTERVAL_HINT,
                                        "occupied_threshold_hint": _OCCUPIED_THRESHOLD_HINT,
                                        "auto_baseline_hint": _AUTO_BASELINE_HINT,
                                        "adaptive_baseline_hint": _ADAPTIVE_BASELINE_HINT,
                                        "away_entity_hint": _AWAY_ENTITY_HINT,
                                        "record_raw_hint": _RECORD_RAW_HINT})

    # -- calibration sources step ---------------------------------------------

    def _calibration_rooms(self) -> list[str]:
        try:
            rooms = entity_rooms(self.config_entry)
        except Exception:  # noqa: BLE001 - options must still render
            rooms = []
        return [r for r in rooms if r != _UNASSIGNED_ROOM]

    def _previous_sources(self) -> dict[str, Any]:
        raw = self._value(CONF_CALIBRATION_SOURCES, {})
        return raw if isinstance(raw, dict) else {}

    @staticmethod
    def _entity_platform(hass, entity_id: str) -> str | None:
        try:
            from homeassistant.helpers import entity_registry as er
            entry = er.async_get(hass).async_get(entity_id)
        except Exception:  # noqa: BLE001 - unknown entities just pass through
            return None
        return getattr(entry, "platform", None) if entry is not None else None

    def _validate_source_entities(self, sources: dict[str, Any]) -> dict[str, str]:
        """Map each picked entity to its form field; reject self-references."""
        errors: dict[str, str] = {}
        checks: list[tuple[str, object]] = []
        for entity_id in sources.get("home_presence") or ():
            checks.append(("home_presence", entity_id))
        if sources.get("alarm"):
            checks.append(("alarm", sources["alarm"]))
        for room, key in (("room_activity", "activity"),
                          ("room_quiet_occupied", "quiet"),
                          ("room_doors", "doors")):
            for room_id, entities in (sources.get(room) or {}).items():
                for entity_id in entities:
                    checks.append((f"{key}:{room_id}", entity_id))
        for field, entity_id in checks:
            if not isinstance(entity_id, str) or not entity_id.strip():
                continue
            reason = validate_label_source(
                entity_id, platform=self._entity_platform(self.hass, entity_id))
            if reason and field not in errors:
                errors[field] = reason
        return errors

    async def async_step_calibration(self, user_input=None):
        """Pick the HA entities that feed the self-calibration labeler."""
        errors = {}
        pending = getattr(self, "_pending_options", None)
        if pending is None:
            return await self.async_step_init()
        previous = self._previous_sources()
        rooms = self._calibration_rooms()

        schema_dict: dict[Any, Any] = {
            vol.Optional("home_presence",
                         default=list(previous.get("home_presence") or [])):
                selector.EntitySelector(selector.EntitySelectorConfig(
                    domain=_CAL_HOME_PRESENCE_DOMAINS, multiple=True)),
            vol.Optional("alarm", default=previous.get("alarm")):
                selector.EntitySelector(selector.EntitySelectorConfig(
                    domain=_CAL_ALARM_DOMAINS)),
            vol.Optional("pets_present",
                         default=bool(previous.get("pets_present", False))): bool,
            vol.Optional("pet_access_rooms",
                         default=list(previous.get("pet_access_rooms") or [])):
                selector.AreaSelector(selector.AreaSelectorConfig(multiple=True)),
        }
        for room in rooms:
            for field, source_key, domains in (
                    ("activity", "room_activity", _CAL_ACTIVITY_DOMAINS),
                    ("quiet", "room_quiet_occupied", _CAL_QUIET_DOMAINS),
                    ("doors", "room_doors", _CAL_DOOR_DOMAINS)):
                stored = (previous.get(source_key) or {}).get(room) or []
                schema_dict[vol.Optional(f"{field}:{room}", default=list(stored))] = \
                    selector.EntitySelector(selector.EntitySelectorConfig(
                        domain=domains, multiple=True))

        if user_input is not None:
            sources: dict[str, Any] = {
                "home_presence": [e for e in user_input.get("home_presence") or []
                                  if isinstance(e, str) and e.strip()],
                "alarm": user_input.get("alarm") or None,
                "pets_present": bool(user_input.get("pets_present", False)),
                "pet_access_rooms": [
                    normalize_room_id(str(area))
                    for area in user_input.get("pet_access_rooms") or []],
                "room_activity": {},
                "room_quiet_occupied": {},
                "room_doors": {},
            }
            for room in rooms:
                for field, source_key in (("activity", "room_activity"),
                                          ("quiet", "room_quiet_occupied"),
                                          ("doors", "room_doors")):
                    entities = [e for e in user_input.get(f"{field}:{room}") or []
                                if isinstance(e, str) and e.strip()]
                    if entities:
                        sources[source_key][room] = entities
            errors = self._validate_source_entities(sources)
            if not errors:
                data = dict(pending)
                data[CONF_CALIBRATION_SOURCES] = sources
                return self.async_create_entry(title="", data=data)

        return self.async_show_form(step_id="calibration",
                                    data_schema=vol.Schema(schema_dict),
                                    errors=errors,
                                    description_placeholders={
                                        "calibration_hint": _CALIBRATION_HINT})
