"""HA coordinator that turns normalized samples into link and room states."""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import time
import uuid
from collections import deque
from pathlib import Path
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any, ClassVar

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .areas import matching_area_id, room_label
from .collectors.matter import (
    CLUSTER_ATTRIBUTE_IDS,
    CLUSTER_SCALAR_FIELDS,
    GENERAL_DIAGNOSTICS_ATTRIBUTES,
    GENERAL_DIAGNOSTICS_CLUSTER,
    MATTER_SOURCE_ID,
    NEIGHBOR_TABLE_ATTRIBUTE,
    REFRESH_PATHS,
    ROUTE_TABLE_ATTRIBUTE,
    THREAD_NETWORK_DIAGNOSTICS_CLUSTER,
    WIFI_DIAGNOSTICS_ATTRIBUTES,
    WIFI_NETWORK_DIAGNOSTICS_CLUSTER,
    MatterNeighborReader,
    MatterNodeSnapshot,
    observer_id,
)
from .collectors.neighbors import parse_feed_payload
from .config_flow import valid_feed_url
from .const import (
    CONF_ADAPTIVE_BASELINE,
    CONF_AUTO_BASELINE,
    CONF_AUTO_THRESHOLD,
    CONF_AWAY_ENTITY,
    CONF_CALIBRATION_SOURCES,
    CONF_DIAGNOSTICS_URL,
    CONF_FEED_TOKEN,
    CONF_OCCUPIED_THRESHOLD,
    CONF_RECORD_RAW,
    CONF_SCAN_INTERVAL,
    CONF_SOURCE,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    EXPORT_DIR_NAME,
    EXPORT_URL_BASE,
    MAX_SCAN_INTERVAL,
    MIN_SCAN_INTERVAL,
)
from .core.algorithm import LinkProcessor, aggregate_links, group_link_paths
from .core.calibration_buffer import (
    CommittedWindow,
    QuarantineBuffer,
    empty_bootstrap_satisfied,
    isolated_rooms,
)
from .core.calibration_labels import (
    EMPTY,
    OCCUPIED_ACTIVE,
    OCCUPIED_QUIET,
    CalibrationLabeler,
    CalibrationSources,
    LabelDecision,
)
from .core.model import MODEL_VERSION, RoomPresenceModel, _rank, capture_status
from .core.rooms import (
    configured_room_ids,
    entity_rooms,
    entry_value,
    normalize_room_id,
    resolve_link_room,
    room_link_assignments,
)
from .core.samples import RoomState
from .core.thread_diagnostics import normalize_ext_address

_LOGGER = logging.getLogger(__name__)

# Links without an explicit room mapping land here so their evidence stays
# visible instead of being silently dropped or merged into a named room.
UNASSIGNED_ROOM = "unassigned"
FEED_SOURCE = "thread_neighbor_feed"
MATTER_SOURCE = MATTER_SOURCE_ID
MATTER_DOMAIN = "matter"
FEED_TIMEOUT = aiohttp.ClientTimeout(total=10)
# A real neighbor-table feed is a few KiB; anything near this is not one.
MAX_FEED_BYTES = 1024 * 1024
# Links tracked per poll are bounded for both sources: Thread allows at
# most 32 routers, each with a bounded neighbor table, so a home mesh stays
# well under this many direct links. Anything beyond is refused, not tracked.
MAX_OBSERVED_LINKS = 1024
# Kept as the feed-path name; both sources share the same bound.
MAX_FEED_LINKS = MAX_OBSERVED_LINKS
# Earlier releases kept every config entry's models under this one key, so
# entries overwrote each other. It is now only read once, as a migration source.
LEGACY_MODEL_STORE_KEY = f"{DOMAIN}_room_models"
MODEL_STORE_VERSION = 1


def model_store_key(entry_id: str) -> str:
    """Per-entry storage key, so config entries cannot clobber each other."""
    return f"{DOMAIN}_room_models.{entry_id}"
MODEL_SAVE_INTERVAL = 30.0
# Opt-in raw sample buffer for offline analysis (record_raw option). Bounded
# so it cannot grow without limit; at ~200 links per poll this covers roughly
# one to two hours of Matter polling.
RAW_EXPORT_MAX_RECORDS = 100_000
# Exported JSONL files accumulate otherwise; raw traces are transient by
# default, so only the newest few exports per entry are kept.
RAW_EXPORT_KEEP_FILES = 5
# Exports live inside the integration's ``www`` tree so they are served by
# the same static route as ``panel.js`` — the only HTTP path that exists on
# every HA release. A module-level path keeps tests free to redirect it.
EXPORT_DIR = Path(__file__).resolve().parent / "www" / EXPORT_DIR_NAME
# The away entity must report an absence state continuously for this long
# before it may switch away mode on. Brief tracker flaps (GPS drift,
# reconnects, zone handovers) then cannot toggle baseline learning; a
# non-absence state still switches the entity half off immediately.
AWAY_ENTITY_DEBOUNCE_SECONDS = 30.0


def _jsonable(value):
    """Best-effort JSON-safe conversion for cached Matter attribute values."""
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).hex()
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    return value
# A link absent from consecutive successful polls is dropped after this many
# misses so stale LinkState objects cannot keep feeding room aggregates.
LINK_MISS_LIMIT = 2
# A neighbor row whose reported frame age exceeds the parser's ``stale``
# bound (>120 s, see core/thread_diagnostics.py) yields quality 0 — no
# usable evidence — yet the cached row keeps arriving every poll, so
# LINK_MISS_LIMIT alone never retires the link and dead links dominate
# link counts and mean data quality. Stale polls therefore count as misses
# exactly like absent rows: after LINK_MISS_LIMIT consecutive stale polls
# the link is forgotten. A merely sleepy device re-forms its link on the
# next fresh row, and during the grace window its last fresh LinkState
# keeps decaying on the normal evidence-freshness schedule.
# Poll-level common-mode guard: a Thread channel change or router refresh
# rewrites RSSI/LQI on a large fraction of *all* links within one poll —
# observed exports showed sweeps touching ~70-90% of a room's links at
# once, which otherwise scores as simultaneous occupancy everywhere.
# The detector requires at least COMMON_MODE_POLL_MIN_CHANGED changed
# links (the same floor the core common-mode rejection uses for a
# meaningful median) covering COMMON_MODE_POLL_CHANGED_FRACTION of the
# poll's observed links, spread over at least two observers when the poll
# has more than one — a single node's table refresh cannot qualify.
COMMON_MODE_POLL_MIN_CHANGED = 8
COMMON_MODE_POLL_CHANGED_FRACTION = 0.6
# HA's Matter attribute cache is passive: attributes only refresh when the
# Matter Server reports them, and nothing subscribes to the Thread Network
# Diagnostics cluster — without explicit reads the neighbor tables are a
# static snapshot that ages out. ``refresh_attribute`` pulls fresh values on
# demand; these bounds keep the extra Thread traffic small.
MATTER_NODE_REFRESH_MIN_INTERVAL = 30.0
MATTER_REFRESH_PER_POLL = 6
MATTER_REFRESH_TIMEOUT = 8.0
# Total wall-clock budget for all on-demand Matter reads in one poll
# (table refreshes + identity lookups). Without it, N nodes x timeout can
# stall a poll for minutes while the scan interval says seconds.
MATTER_REFRESH_BUDGET = 20.0
# node_diagnostics() resolves interface type/MAC/IPs per node; identity is
# static, so each node is queried once (failures retried after a delay).
NODE_IDENTITY_PER_POLL = 4
NODE_IDENTITY_RETRY_SECONDS = 300.0
# Measurement sessions: a capture must run at least this long and have this
# fraction of the room's links report a fresh value change before it may
# commit; after the max duration it commits anyway, flagged partial.
CAPTURE_MIN_SECONDS = 600.0
CAPTURE_MAX_SECONDS = 3600.0
CAPTURE_MIN_LINK_COVERAGE = 0.8
# Instant teach (``teach_room``): how far back eligible samples may be
# committed as a user-declared reference, and how many are kept per room.
TEACH_WINDOW = timedelta(minutes=15)
TEACH_HISTORY_MAX = 240
# During an active capture session the per-node diagnostics refresh runs
# faster so sleepy devices are more likely to be heard inside the session
# window; normal operation stays conservative to protect battery devices.
MATTER_NODE_REFRESH_CAPTURE_INTERVAL = 15.0
MATTER_REFRESH_PER_POLL_CAPTURE = 12
# Per-link evidence weight by measured link scope (see
# ``_annotate_link_targets``). Only ``intra_room`` links — observer and
# resolved target in the same room — fully evidence that room. Inter-room
# links cross the room boundary and count half; links whose target could
# not be resolved to any Matter node/device-area are down-weighted because
# in a dense mesh they mostly measure whole-house noise, not the room.
# Links without scope info (feed source) keep the default weight of 1.0.
_LINK_SCOPE_WEIGHTS = {
    "intra_room": 1.0,
    "inter_room": 0.5,
    "unknown_target": 0.25,
    "unassigned_target": 0.25,
    "unassigned_link": 0.25,
}
# An inter-room link's RF path straddles both endpoint rooms, so it also
# weakly evidences its target's room — at half the inter-room weight, and
# only when the target resolved to a configured room.
_SECONDARY_ROOM_WEIGHT = 0.25


def _mac_ext_candidates(mac: object) -> list[int]:
    """Candidate EUI-64 values for a MAC/address string.

    Thread neighbor ``ExtAddress`` is an EUI-64; diagnostics may report a
    MAC-48 (insert ``FF:FE`` and optionally flip the U/L bit) or already an
    EUI-64. All plausible encodings are returned for best-effort matching.
    """
    if mac is None:
        return []
    digits = "".join(ch for ch in str(mac) if ch in "0123456789abcdefABCDEF")
    try:
        if len(digits) == 12:
            raw = bytes.fromhex(digits)
            eui = raw[:3] + b"\xff\xfe" + raw[3:]
            return sorted({int.from_bytes(eui, "big"),
                           int.from_bytes(bytes([raw[0] ^ 0x02]) + eui[1:], "big")})
        if len(digits) == 16:
            return [int(digits, 16)]
    except ValueError:
        pass
    return []


class ThreadSenseCoordinator(DataUpdateCoordinator):
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        interval = self._scan_interval(entry)
        super().__init__(hass, _LOGGER, name=DOMAIN, update_interval=timedelta(seconds=interval), config_entry=entry)
        self.entry = entry
        self.processor = LinkProcessor()
        self.latest_sample = None
        self.links = {}
        self._link_misses: dict[str, int] = {}
        self.link_rooms = self._configured_link_rooms()
        self.room_models: dict[str, RoomPresenceModel] = {}
        self._model_store = Store(hass, MODEL_STORE_VERSION, model_store_key(entry.entry_id))
        self._legacy_model_store = Store(hass, MODEL_STORE_VERSION, LEGACY_MODEL_STORE_KEY)
        self._models_loaded = False
        self._models_dirty = False
        self._last_model_save = 0.0
        self.matter_reader = MatterNeighborReader()
        self._matter_stats: dict = {}
        self._matter_refresh_at: dict[int, float] = {}
        self._matter_last_ok_at: float | None = None
        # Last successfully resolved link->room mapping and per-link signal
        # metrics, kept so a transient source failure does not blank the
        # diagnostics export or the room entities' context.
        self._last_link_rooms: dict[str, str] = {}
        self._link_signals: dict[str, dict] = {}
        # link_id -> {"link_frame_counter": int, "mle_frame_counter": int}
        # last seen values, for per-poll counter deltas in diagnostics.
        self._link_counter_prev: dict[str, dict] = {}
        # link_id -> (observer_ext, neighbor_ext) canonical ExtAddresses for
        # Matter links, rebuilt each poll; drives path-level aggregation.
        self._link_endpoints: dict[str, tuple[str, str]] = {}
        # node_id -> {"network_type", "ext_candidates", "ip_count"} resolved
        # once via node_diagnostics(); _node_identity_failed throttles retries.
        self._node_identity: dict[int, dict] = {}
        self._node_identity_failed: dict[int, float] = {}
        # room_id -> {"started", "kind", "link_updates"} for running
        # measurement sessions; transient, re-registered after restarts.
        self._capture_sessions: dict[str, dict] = {}
        # User-declared "home empty" window (away-mode switch): while on,
        # every room keeps folding fresh eligible samples into its empty
        # baseline instead of only scoring against the frozen reference.
        # Two independent declaration sources are OR-ed: the manual switch
        # (_away_manual) and the optional away entity (_away_entity, e.g. a
        # person/binary_sensor that reports "nobody home"). The entity can
        # only add the declaration, never revoke a manual one.
        self._away_mode = False
        self._away_manual = False
        self._away_entity = False
        self._away_entity_id = ""
        # Set by a manual 'off' on the away switch: the entity half stays
        # silenced until the entity reports a non-absence state again, so a
        # stale ``not_home`` cannot silently re-arm away learning.
        self._away_entity_suppressed = False
        # Monotonic timestamp of the first consecutive absence report from
        # the away entity; the debounce window in _sync_away_entity.
        self._away_entity_absent_since: float | None = None
        # Last reported label per room, for transition logging.
        self._last_room_labels: dict[str, str] = {}
        # Bounded ring buffer of raw per-link samples, filled only while the
        # record_raw option is on; exported via threadsense.export_raw_samples.
        self._raw_records: deque = deque(maxlen=RAW_EXPORT_MAX_RECORDS)
        # Self-calibration: one house-wide labeler fed by configured HA
        # entities, one quarantine buffer per room. Buffers are transient —
        # after a restart the quarantine simply starts over.
        self._cal_sources = self._calibration_sources()
        self._labeler = CalibrationLabeler(self._cal_sources)
        self._buffers: dict[str, QuarantineBuffer] = {}
        self._labeler_seeded = False
        self._labeler_unsubs: list[Callable[[], None]] = []
        self._last_room_value: dict[str, float | None] = {}
        self._last_label_decision: dict[str, LabelDecision] = {}
        # Per-room committed-window bookkeeping for diagnostics: window and
        # sample counts per label, last commit time, rejected reasons (from
        # the buffer), and committed window objects for the empty bootstrap.
        self._calibration_counters: dict[str, dict[str, Any]] = {}
        self._committed_windows: dict[str, deque[CommittedWindow]] = {}
        self._calibration_manual: dict[str, bool] = {}
        self._calibration_auto: dict[str, bool] = {}
        # Recent eligible (value, link_evidence) samples per room for the
        # instant teach path; bounded so memory stays flat.
        self._room_recent: dict[str, deque] = {}
        # Memoized per-room ``_calibration_room_info`` results, keyed on a
        # fingerprint of every input the info reads (see _cal_info_key).
        # room_model_states() is called ~10xR+1 times per coordinator
        # update and each call would otherwise rescan up to 500 committed
        # windows per room for the empty bootstrap.
        self._cal_info_cache: dict[str, tuple] = {}
        # Last emitted per-room RoomStates, carried forward (with reduced
        # confidence) through detected common-mode RF polls.
        self._last_room_outputs: dict[str, RoomState] = {}
        # Info dict of the most recent common-mode poll, else None; reset
        # each poll cycle so diagnostics never report a stale flag.
        self._last_common_mode: dict | None = None

    # -- configuration -------------------------------------------------------

    @staticmethod
    def _scan_interval(entry: ConfigEntry) -> int:
        raw = entry_value(entry, CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
        try:
            return max(MIN_SCAN_INTERVAL, min(MAX_SCAN_INTERVAL, int(raw)))
        except (TypeError, ValueError, OverflowError):
            return DEFAULT_SCAN_INTERVAL

    def _room_config(self, room_id: str) -> dict:
        raw = entry_value(self.entry, "rooms", {})
        if not isinstance(raw, dict):
            return {}
        cfg = raw.get(room_id) or raw.get(normalize_room_id(room_id)) or {}
        return cfg if isinstance(cfg, dict) else {}

    def _room_threshold(self, room_id: str) -> float | None:
        # A per-room ``threshold`` in the room config always wins; without
        # it the global option applies, which may itself be automatic.
        raw = self._room_config(room_id).get("threshold")
        if raw is None:
            return self._occupied_threshold()
        return self._finite_threshold(raw)

    @staticmethod
    def _finite_threshold(raw) -> float:
        """A usable threshold in (0, 1), or the default; NaN must never reach scoring."""
        try:
            value = float(raw)
        except (TypeError, ValueError, OverflowError):
            return 0.55
        if not math.isfinite(value):
            return 0.55
        # The v6 model scores in logit space and rejects thresholds at the
        # edges; clamp instead of letting one bad config crash the room.
        return min(0.99, max(0.01, value))

    def _configured_link_rooms(self) -> dict[str, str]:
        return room_link_assignments(self.entry)

    def _diagnostics_url(self) -> str | None:
        return entry_value(self.entry, CONF_DIAGNOSTICS_URL)

    def _feed_token(self) -> str:
        token = entry_value(self.entry, CONF_FEED_TOKEN, "")
        return token.strip() if isinstance(token, str) else ""

    def _occupied_threshold(self) -> float | None:
        # ``auto_threshold`` (default on) derives the decision boundary per
        # room from its own empty/occupied references; ``None`` is the
        # model's automatic mode. A numeric ``occupied_threshold`` option
        # is ignored while auto is on — per-room overrides still win.
        if self._auto_threshold():
            return None
        raw = entry_value(self.entry, CONF_OCCUPIED_THRESHOLD, 0.55)
        return self._finite_threshold(raw)

    def _auto_threshold(self) -> bool:
        return bool(entry_value(self.entry, CONF_AUTO_THRESHOLD, True))

    def _auto_baseline(self) -> bool:
        return bool(entry_value(self.entry, CONF_AUTO_BASELINE, False))

    def _adaptive_baseline(self) -> bool:
        return bool(entry_value(self.entry, CONF_ADAPTIVE_BASELINE, False))

    # -- self-calibration ------------------------------------------------------

    def _calibration_sources(self) -> CalibrationSources:
        """Build the labeler's entity map from the calibration_sources option."""
        raw = entry_value(self.entry, CONF_CALIBRATION_SOURCES, {})
        if not isinstance(raw, dict):
            return CalibrationSources()

        def room_map(key: str) -> dict[str, tuple[str, ...]]:
            out: dict[str, tuple[str, ...]] = {}
            source = raw.get(key)
            if isinstance(source, dict):
                for room, entities in source.items():
                    if isinstance(entities, (list, tuple)):
                        cleaned = tuple(e.strip() for e in entities
                                        if isinstance(e, str) and e.strip())
                        if cleaned:
                            out[normalize_room_id(str(room))] = cleaned
            return out

        presence = raw.get("home_presence")
        alarm = raw.get("alarm")
        pet_rooms = raw.get("pet_access_rooms")
        return CalibrationSources(
            home_presence=tuple(e.strip() for e in presence
                                if isinstance(e, str) and e.strip())
            if isinstance(presence, (list, tuple)) else (),
            alarm=(alarm.strip() if isinstance(alarm, str) and alarm.strip()
                   else None),
            room_activity=room_map("room_activity"),
            room_quiet_occupied=room_map("room_quiet_occupied"),
            room_doors=room_map("room_doors"),
            pets_present=bool(raw.get("pets_present", False)),
            pet_access_rooms=frozenset(
                normalize_room_id(str(room)) for room in pet_rooms)
            if isinstance(pet_rooms, (list, tuple)) else frozenset())

    def _calibration_entity_ids(self) -> list[str]:
        src = self._cal_sources
        ids = list(src.home_presence)
        if src.alarm:
            ids.append(src.alarm)
        for mapping in (src.room_activity, src.room_quiet_occupied, src.room_doors):
            for entities in mapping.values():
                ids.extend(entities)
        return list(dict.fromkeys(ids))

    async def _ensure_calibration_labeler(self) -> None:
        """Seed current states once, then follow every source entity."""
        if self._labeler_seeded:
            return
        self._labeler_seeded = True
        from homeassistant.helpers.event import async_track_state_change_event
        for entity_id in self._calibration_entity_ids():
            state = self.hass.states.get(entity_id)
            if state is None:
                continue
            at = state.last_changed or dt_util.utcnow()
            self._labeler.observe(entity_id, state.state, at)
            self._labeler_unsubs.append(async_track_state_change_event(
                self.hass, entity_id, self._on_calibration_state_change))
        # Seeding observes entities one by one, so intermediate states can
        # fabricate transitions (e.g. an activity sensor already "on" while
        # seeded persons report absent looks like motion during a declared
        # absence and would emit a phantom ``invalidate`` plus a 24h source
        # block). Seeded states are not transitions — discard the artifacts.
        self._labeler.reset_seed_transitions()

    def _on_calibration_state_change(self, event) -> None:
        """Feed one state_changed event into the labeler."""
        try:
            data = event.data
            entity_id = data.get("entity_id")
            new_state = data.get("new_state")
            at = getattr(new_state, "last_changed", None) or dt_util.utcnow()
            self._labeler.observe(
                entity_id, new_state.state if new_state else STATE_UNKNOWN, at)
        except Exception:
            _LOGGER.debug("calibration observe failed", exc_info=True)

    def shutdown_calibration(self) -> None:
        """Unsubscribe source listeners on entry unload."""
        for unsub in self._labeler_unsubs:
            try:
                unsub()
            except Exception:
                _LOGGER.debug("calibration unsubscribe failed", exc_info=True)
        self._labeler_unsubs.clear()

    def mark_room_label(self, room_id: str, label: str,
                        duration: timedelta) -> None:
        """Manual room label behind the mark_room_* services."""
        # Service callers pass display-ish ids; the labeler keys rooms by
        # the normalized id used everywhere else, so normalize here or the
        # label would silently never match.
        self._labeler.mark_room(normalize_room_id(room_id), label,
                                at=dt_util.utcnow(), duration=duration)

    def _buffer_for(self, room_id: str) -> QuarantineBuffer:
        buffer = self._buffers.get(room_id)
        if buffer is None:
            buffer = QuarantineBuffer(room_id)
            self._buffers[room_id] = buffer
        return buffer

    def _calibration_sample(self, room_id: str, raw: RoomState | None,
                            value) -> None:
        """Label this poll's room evidence and append it to the quarantine."""
        now = dt_util.utcnow()
        decision = self._labeler.label(room_id, now)
        self._last_label_decision[room_id] = decision
        self._last_room_value[room_id] = value
        evidence = raw.link_evidence if raw is not None else None
        buffer = self._buffer_for(room_id)
        try:
            buffer.add(now, decision, value, link_evidence=evidence or ())
        except ValueError:
            # The buffer's monotonic guard rejects regressed timestamps. A
            # backwards wall-clock step would otherwise wedge the room's
            # quarantine forever — every later sample raises until real
            # time passes the stored stamp. Restart the buffer instead:
            # pending windows are lost, but calibration keeps working.
            _LOGGER.warning("calibration buffer for %s rejected a regressed "
                            "timestamp; restarting quarantine", room_id)
            buffer = QuarantineBuffer(room_id)
            self._buffers[room_id] = buffer
            buffer.add(now, decision, value, link_evidence=evidence or ())

    def _calibration_commit(self, now: datetime) -> None:
        """Distribute labeler events, isolate rooms, commit ready windows."""
        for event in self._labeler.drain_events():
            if event.room is None:
                targets = list(self._buffers)
            else:
                targets = [event.room] if event.room in self._buffers else []
            for rid in targets:
                buffer = self._buffers[rid]
                if event.kind == "invalidate":
                    buffer.invalidate(event.label, event.reason or "invalidated")
                elif event.kind == "confirm":
                    buffer.confirm(event.label, event.at)
        # During a declared absence, a single room whose evidence rises alone
        # (pet, missed person) gets its pending empty windows invalidated.
        if self._labeler.house_away:
            ranks: dict[str, float] = {}
            for rid, model in self.room_models.items():
                if rid == UNASSIGNED_ROOM or not model.baseline_ready:
                    continue
                value = self._last_room_value.get(rid)
                if value is None:
                    continue
                ranks[rid] = _rank(list(model._baseline), float(value))
            for rid in isolated_rooms(ranks):
                buffer = self._buffers.get(rid)
                if buffer is not None:
                    buffer.invalidate(EMPTY, "isolated_room")
        for rid, buffer in list(self._buffers.items()):
            model = self.room_models.get(rid)
            if model is None or model.state == "capturing":
                continue
            boundary = None
            if model.last_eval:
                boundary = model.last_eval.get("decision_boundary")
            try:
                windows = buffer.pop_ready(
                    now,
                    empty_baseline=(list(model._baseline)
                                    if model._baseline else None),
                    occupied_boundary=boundary,
                    occupied_reference=(list(model._occupied)
                                        if model._occupied else None))
            except Exception:
                _LOGGER.exception("calibration pop_ready failed for %s", rid)
                continue
            for window in windows:
                self._commit_window(rid, model, window)

    def _commit_window(self, room_id: str, model: RoomPresenceModel,
                       window: CommittedWindow) -> None:
        counters = self._calibration_counters.setdefault(room_id, {})
        entry = counters.setdefault(
            window.label, {"windows": 0, "samples": 0, "last_commit": None})
        entry["windows"] += 1
        entry["samples"] += len(window.values)
        entry["last_commit"] = window.end.isoformat()
        # Only ``empty_bootstrap_satisfied`` ever reads these again, and it
        # needs just the label and start date — store a slim record instead
        # of the full values/link_evidence tuples (up to ~2000 samples per
        # window) so 500 retained windows per room stay cheap.
        self._committed_windows.setdefault(
            room_id, deque(maxlen=500)).append(CommittedWindow(
                window.label, window.reason, window.start, window.end,
                (), ()))
        self._calibration_auto[room_id] = True
        if window.label == EMPTY:
            for value, links in zip(window.values, window.link_evidence):
                model.learn_empty(value, link_evidence=links,
                                  source="auto_calibration")
        else:
            kind = "quiet" if window.label == OCCUPIED_QUIET else "active"
            for value, links in zip(window.values, window.link_evidence):
                model.learn_occupied(value, kind=kind, link_evidence=links)
        model.note_committed_window(window.label)
        self._models_dirty = True
        _LOGGER.info("room %s committed %s calibration window (%d samples, %s)",
                     room_id, window.label, len(window.values), window.reason)

    def _calibration_room_info(self, room_id: str,
                               model: RoomPresenceModel) -> dict[str, Any]:
        """Diagnostics view of one room's self-calibration state."""
        stats = model.calibration_stats()
        counters = self._calibration_counters.get(room_id, {})
        committed = {}
        for label in (EMPTY, OCCUPIED_ACTIVE, OCCUPIED_QUIET):
            item = counters.get(label) or {}
            committed[label] = {
                "windows": item.get("windows", 0),
                "samples": item.get("samples", 0),
                "last_commit": item.get("last_commit")}
        buffer = self._buffers.get(room_id)
        decision = self._last_label_decision.get(room_id)
        auto_windows = (stats["committed_empty_windows"]
                        + stats["committed_occupied_windows"])
        if self._calibration_manual.get(room_id) and auto_windows:
            mode = "mixed"
        elif auto_windows:
            mode = "auto"
        else:
            mode = "manual"
        return {
            "mode": mode,
            "label": decision.label if decision else None,
            "reason": decision.reason if decision else None,
            "committed": committed,
            "rejected": buffer.rejected if buffer else {},
            "pending_windows": buffer.pending_windows if buffer else 0,
            "stored_samples": buffer.stored_samples if buffer else 0,
            "bootstrap_satisfied": empty_bootstrap_satisfied(
                self._committed_windows.get(room_id, ())),
            "empty_samples": stats["empty_samples"],
            "occupied_active_samples": stats["occupied_active_samples"],
            "occupied_quiet_samples": stats["occupied_quiet_samples"],
            "auc_active_vs_empty": stats["auc_active_vs_empty"],
            "auc_quiet_vs_empty": stats["auc_quiet_vs_empty"],
        }

    def _configured_room_ids(self) -> list[str]:
        return configured_room_ids(self.entry)

    def _is_matter(self) -> bool:
        return entry_value(self.entry, CONF_SOURCE, MATTER_SOURCE) == MATTER_SOURCE

    def _fallback_room(self) -> str:
        """Room receiving links when nothing maps them.

        The Matter source always falls back to ``unassigned``: an observer
        device without an area must not be silently attributed to the only
        configured room.
        """
        if self._is_matter():
            return UNASSIGNED_ROOM
        rooms = self._configured_room_ids()
        if self.link_rooms:
            return UNASSIGNED_ROOM
        return rooms[0] if len(rooms) == 1 else UNASSIGNED_ROOM

    # -- room model management -----------------------------------------------

    def _model_for(self, room_id: str) -> RoomPresenceModel:
        model = self.room_models.get(room_id)
        if model is None:
            model = RoomPresenceModel(room_id=room_id, threshold=self._room_threshold(room_id))
            self.room_models[room_id] = model
            self._models_dirty = True
        else:
            threshold = self._room_threshold(room_id)
            if model.threshold != threshold:
                model.threshold = threshold
        return model

    async def _ensure_models_loaded(self) -> None:
        if self._models_loaded:
            return
        self._models_loaded = True
        try:
            data = await self._model_store.async_load()
            if data is None:
                # First start on a per-entry store: adopt the old shared store
                # once so existing calibrations survive the upgrade. With
                # several entries each adopts the same copy, which is no worse
                # than the shared behaviour it replaces; recapture to separate.
                data = await self._legacy_model_store.async_load()
                if data:
                    _LOGGER.info("adopted legacy shared room model store for entry %s",
                                 self.entry.entry_id)
                    self._models_dirty = True
        except Exception:
            _LOGGER.warning("room model store unreadable; starting fresh", exc_info=True)
            return
        for room_id, model_data in (data or {}).get("models", {}).items():
            if isinstance(model_data, dict):
                try:
                    model = RoomPresenceModel.from_dict(model_data)
                except (TypeError, ValueError):
                    _LOGGER.debug("skipping malformed stored model for %s", room_id)
                    continue
                if str(model_data.get("version")) != MODEL_VERSION:
                    # The aggregation/scoring semantics changed, so stored
                    # baselines are on the old scale and would produce
                    # misleading scores. Reset to an honest learning state;
                    # the user recalibrates via the capture buttons.
                    model.reset()
                    model.last_reason = "model_version_changed_recalibrate"
                    self._models_dirty = True
                    _LOGGER.info("room model %s reset: stored version %r != %s",
                                 room_id, model_data.get("version"), MODEL_VERSION)
                self.room_models[str(room_id)] = model
        self._prune_orphaned_models()
        self._invalidate_room_model_states()

    def _prune_orphaned_models(self) -> None:
        """Drop stored models for rooms that no longer exist anywhere.

        A model is orphaned when its room is neither a configured/entity room
        nor referenced by link assignments, and it never collected a full
        reference — typically leftovers like ``demo_room``. Calibrated models
        are always kept: removing a room from the config does not silently
        destroy work the user may re-add later.
        """
        try:
            keep = set(entity_rooms(self.entry)) | set(self.link_rooms.values())
        except Exception:  # noqa: BLE001 - never break model loading
            return
        for room_id in list(self.room_models):
            model = self.room_models[room_id]
            # A capturing model is only protected while it has a live
            # session; an orphaned "capturing" leftover (no session can ever
            # start for a room with no links) is still pruned.
            if (room_id not in keep
                    and (model.state != "capturing"
                         or room_id not in self._capture_sessions)
                    and len(model._baseline) < model.min_baseline
                    and len(model._occupied) < model.min_baseline):
                del self.room_models[room_id]
                self._models_dirty = True
                _LOGGER.info("pruned orphaned room model %s", room_id)

    async def _save_models(self, *, force: bool = False) -> None:
        if not self._models_dirty:
            return
        now = time.monotonic()
        if not force and now - self._last_model_save < MODEL_SAVE_INTERVAL:
            return
        self._last_model_save = now
        payload = {"version": MODEL_STORE_VERSION,
                   "models": {rid: m.to_dict() for rid, m in self.room_models.items()}}
        try:
            await self._model_store.async_save(payload)
            self._models_dirty = False
        except Exception:
            _LOGGER.debug("room model store save failed", exc_info=True)

    async def _maybe_save_models(self) -> None:
        await self._save_models()

    async def async_flush_models(self) -> None:
        """Persist pending model state immediately.

        Used after user-declared calibration actions and on entry unload so a
        capture is not lost while waiting for the next (possibly hourly) poll.
        """
        await self._ensure_models_loaded()
        await self._save_models(force=True)

    def _schedule_model_save(self) -> None:
        coro = self.async_flush_models()
        try:
            self.hass.async_create_task(coro)
        except Exception:
            coro.close()
            _LOGGER.debug("could not schedule room model save", exc_info=True)

    @property
    def away_mode(self) -> bool:
        return self._away_mode

    def start_away_mode(self) -> None:
        """Declare the home empty so rooms keep learning their baselines.

        Everyday counterpart of the manual capture buttons: the user (or an
        automation driven by presence entities) asserts absence, and each
        room folds fresh eligible samples into its empty reference —
        continuation, not replacement. The ``unassigned`` bucket is skipped
        for the same reason it never auto-captures.
        """
        if self._away_manual:
            return
        self._away_manual = True
        self._apply_away_mode()

    def stop_away_mode(self) -> None:
        """Clear the manual declaration and silence the away entity.

        The switch shows the combined away state, so 'off' must also work
        when only the entity keeps the mode alive — including an absence
        still inside its debounce window. The entity half is suppressed
        until the entity reports a non-absence state again; a stale
        ``not_home`` must not silently re-arm away learning on the next
        poll. A manual 'on' still wins over everything (OR semantics).
        """
        self._away_manual = False
        if self._away_entity_id:
            self._away_entity_absent_since = None
            self._away_entity_suppressed = True
        self._apply_away_mode()

    def _apply_away_mode(self) -> None:
        """Recompute the effective away flag from its two declaration sources."""
        active = (self._away_manual
                  or (self._away_entity and not self._away_entity_suppressed))
        if active == self._away_mode:
            return
        self._away_mode = active
        for model in self.room_models.values():
            # unassigned aggregates cross-room links and never learns an
            # empty baseline; flagging it would only mislead diagnostics.
            if model.room_id == UNASSIGNED_ROOM:
                continue
            if active:
                model.begin_away_learning()
            else:
                model.end_away_learning()
        self._models_dirty = True
        self._invalidate_room_model_states()
        self._schedule_model_save()
        _LOGGER.info("away mode %s (manual=%s entity=%s%s suppressed=%s): "
                     "%d room models",
                     "enabled" if active else "disabled",
                     self._away_manual, self._away_entity, self._away_entity_id,
                     self._away_entity_suppressed, len(self.room_models))

    # Entity states that count as an absence declaration for the optional
    # away entity. person/device_tracker are handled separately below: any
    # valid state other than "home" (zone names like "Arbeit", "not_home")
    # is an absence, matching the calibration labeler. For user-defined
    # switch/input_boolean helpers "on" declares emptiness — the helper is
    # an active declaration ("away_mode" on = away), so its resting "off"
    # state must never start learning. binary_sensor is deliberately
    # absent: its "off" state means "no detection" (motion stopped, door
    # closed), which is the normal state while people are home — it is not
    # evidence of an empty home and must never declare away mode. Unknown
    # and unavailable states never qualify either.
    _AWAY_ENTITY_ABSENCE_STATES: ClassVar[dict[str, frozenset[str]]] = {
        "switch": frozenset({"on"}),
        "input_boolean": frozenset({"on"}),
    }
    _AWAY_PRESENCE_DOMAINS = frozenset({"person", "device_tracker"})

    def _sync_away_entity(self) -> None:
        """Drive the entity half of away mode from the configured option.

        Runs once per poll before room models are updated. The entity is an
        OR-ed declaration source next to the manual switch: it can switch
        away mode on but never revoke a manual 'on'. Changing the option
        clears the entity flag so a stale entity cannot keep the mode alive.
        Activation is debounced: the absence state must persist for
        AWAY_ENTITY_DEBOUNCE_SECONDS so a single flap cannot start learning;
        any non-absence state clears the entity flag on the next poll.
        """
        entity_id = str(entry_value(self.entry, CONF_AWAY_ENTITY, "") or "").strip()
        if entity_id != self._away_entity_id:
            self._away_entity_id = entity_id
            self._away_entity_absent_since = None
            self._away_entity_suppressed = False
            if self._away_entity:
                self._away_entity = False
                _LOGGER.info("away entity option changed to %r; entity flag cleared",
                             entity_id or "<unset>")
                self._apply_away_mode()
        if not entity_id:
            return
        state = self.hass.states.get(entity_id)
        if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            # A missing state is not evidence either way; it does, however,
            # break the debounce streak so re-appearing absence must be
            # confirmed again from scratch.
            self._away_entity_absent_since = None
            return
        domain = entity_id.split(".", 1)[0]
        norm = state.state.strip().lower()
        if domain in self._AWAY_PRESENCE_DOMAINS:
            absent = norm != "home"
        else:
            absent = norm in self._AWAY_ENTITY_ABSENCE_STATES.get(
                domain, frozenset())
        if absent:
            if self._away_entity_absent_since is None:
                self._away_entity_absent_since = time.monotonic()
            confirmed = (time.monotonic() - self._away_entity_absent_since
                         >= AWAY_ENTITY_DEBOUNCE_SECONDS)
        else:
            self._away_entity_absent_since = None
            # A definitive non-absence state lifts a manual 'off' suppression:
            # the next absence streak is a new declaration, not the stale one
            # the user overrode. Unknown/unavailable states above never
            # reach this branch, so a flaky entity cannot re-arm the mode.
            self._away_entity_suppressed = False
            confirmed = False
        if confirmed != self._away_entity:
            self._away_entity = confirmed
            _LOGGER.info("away entity %s reports %r -> entity away flag %s",
                         entity_id, state.state, confirmed)
            self._apply_away_mode()

    def request_baseline_capture(self, room_id: str, kind: str = "empty") -> None:
        """User-declared calibration window for one room (button action).

        ``kind="empty"`` requires the room to be empty; ``kind="occupied"``
        requires someone to be present. Both are explicit declarations.
        """
        model = self._model_for(room_id)
        model.request_capture(kind)
        self._capture_sessions[room_id] = self._start_capture_session(room_id, kind)
        # A manual capture owns the room's learning window: pending
        # self-calibration samples are discarded, not committed later.
        self._buffers.pop(room_id, None)
        self._calibration_manual[room_id] = True
        self._models_dirty = True
        self._invalidate_room_model_states()
        self._schedule_model_save()

    def _start_capture_session(self, room_id: str, kind: str) -> dict:
        """Snapshot the room's links and their update counters.

        Completion requires each covered link's ``updates`` counter to have
        increased during the session — proof the device actually reported
        fresh diagnostics, not just that we re-polled the same values.
        """
        link_updates = {}
        link_ids = {}
        for link_id, room in self._last_link_rooms.items():
            if room != room_id:
                continue
            if self._is_matter():
                link_updates[link_id] = self.matter_reader.updates.get(link_id, 0)
            else:
                # The feed source has no per-link update counter; coverage
                # is measured by whether the row is still reported.
                link_ids[link_id] = True
        return {"started": time.monotonic(), "kind": kind,
                "link_updates": link_updates, "link_ids": link_ids}

    def abort_room_capture(self, room_id: str) -> None:
        """User-cancelled measurement session: buffer discarded, reference kept."""
        model = self.room_models.get(room_id)
        if model is not None:
            model.abort_capture()
        self._capture_sessions.pop(room_id, None)
        self._notify_capture(room_id, "aborted", "capture session discarded")
        self._models_dirty = True
        self._invalidate_room_model_states()
        self._schedule_model_save()

    def reset_room_model(self, room_id: str) -> None:
        self._model_for(room_id).reset()
        self._room_recent.pop(normalize_room_id(room_id), None)
        self._models_dirty = True
        self._invalidate_room_model_states()
        self._schedule_model_save()

    def teach_room(self, room_id: str, kind: str) -> bool:
        """Instant user-declared calibration: commit recent samples now.

        ``kind`` is ``"empty"`` or ``"occupied"`` — the user asserts the
        room's *current* state and the model replaces that reference with
        the last ``TEACH_WINDOW`` of eligible samples, bypassing the
        quarantine delay because the declaration is explicit ground
        truth (same trust level as a capture, without the timed session).
        """
        room_id = normalize_room_id(room_id)
        model = self.room_models.get(room_id)
        if (room_id == UNASSIGNED_ROOM or model is None
                or model.state == "capturing"):
            self._notify_capture(
                room_id, "teach rejected",
                "teach needs a calibrated room that is not capturing")
            return False
        now = dt_util.utcnow()
        cutoff = now - TEACH_WINDOW
        history = self._room_recent.get(room_id)
        samples = [(value, links) for at, value, links in (history or ())
                   if at >= cutoff]
        committed = model.teach(kind, samples)
        if not committed:
            self._notify_capture(
                room_id, "teach rejected",
                f"not enough recent samples — keep the room {kind} and retry")
            return False
        self._calibration_manual[room_id] = True
        self._models_dirty = True
        self._invalidate_room_model_states()
        self._schedule_model_save()
        self._notify_capture(
            room_id, f"taught {kind}",
            f"{committed} recent samples committed as the {kind} reference")
        return True

    def apply_pending_link_weights(self, room_id: str) -> bool:
        """Explicitly adopt the room's proposed per-link evidence weights.

        v6 only *proposes* weights from paired captures; applying them is a
        deliberate recalibration: the new weight scale invalidates scores
        captured under the old one, so the model resets to ``learning`` and
        needs fresh empty/occupied captures before it scores again.
        """
        model = self.room_models.get(room_id)
        if model is not None and model.state == "capturing":
            self._notify_capture(
                room_id, "capture in progress",
                "abort or let the running capture finish before applying link weights")
            return False
        if model is None or not model.apply_pending_link_weights():
            self._notify_capture(
                room_id, "no pending link weights",
                "weight proposal is not ready; complete both captures first")
            return False
        self._models_dirty = True
        self._invalidate_room_model_states()
        self._schedule_model_save()
        self._notify_capture(room_id, "link weights applied",
                             "model needs recalibration under the new link weights")
        return True

    def _invalidate_room_model_states(self) -> None:
        """Drop the memoized calibration-info cache.

        Called at the top of every poll cycle and after every
        coordinator-level model mutation (teach/capture/reset/weights/away
        mode). The per-room fingerprint in ``_cal_info_key`` additionally
        catches organic drift (sample counts, committed windows, label
        decisions) between invalidations.
        """
        self._cal_info_cache.clear()

    def _cal_info_key(self, room_id: str, model) -> tuple:
        """Fingerprint of everything ``_calibration_room_info`` reads.

        Reference *contents* (e.g. AUC inputs) are covered by their lengths
        plus the explicit invalidations above: all same-length mutations
        (teach, weight adoption, capture completion, store loads) go
        through coordinator methods that clear this cache, and per-poll
        learning always coincides with a poll-cycle invalidation.
        """
        counters = self._calibration_counters.get(room_id, {})
        counter_key = tuple(
            (label, (counters.get(label) or {}).get("windows"),
             (counters.get(label) or {}).get("samples"),
             (counters.get(label) or {}).get("last_commit"))
            for label in (EMPTY, OCCUPIED_ACTIVE, OCCUPIED_QUIET))
        buffer = self._buffers.get(room_id)
        buffer_key = ((buffer.stored_samples, buffer.pending_windows,
                       tuple(sorted(buffer.rejected.items())))
                      if buffer is not None else None)
        windows = self._committed_windows.get(room_id)
        windows_key = ((len(windows), id(windows[-1]) if windows else None)
                       if windows is not None else None)
        decision = self._last_label_decision.get(room_id)
        decision_key = ((decision.label, decision.reason)
                        if decision is not None else None)
        return (model.state, model.capture_kind, model.last_reason,
                len(model._baseline), len(model._occupied),
                sum(1 for kind in model._occupied_kinds if kind == "quiet"),
                model._committed_empty_windows,
                model._committed_occupied_windows,
                self._calibration_manual.get(room_id, False),
                self._calibration_auto.get(room_id, False),
                decision_key, counter_key, buffer_key, windows_key)

    def _calibration_room_info_cached(self, room_id: str,
                                      model) -> dict[str, Any]:
        key = self._cal_info_key(room_id, model)
        entry = self._cal_info_cache.get(room_id)
        if entry is not None and entry[0] == key:
            return entry[1]
        info = self._calibration_room_info(room_id, model)
        self._cal_info_cache[room_id] = (key, info)
        return info

    def room_model_states(self) -> dict[str, dict]:
        # Links whose neighbor rows carry the ``stale`` flag (the device has
        # not been heard from for a long time) cannot feed a capture; expose
        # the count so a room stuck in ``capturing`` shows why.
        stale_by_room: dict[str, int] = {}
        for link_id, state in self.links.items():
            room = self._last_link_rooms.get(link_id)
            if room and "stale" in state.flags:
                stale_by_room[room] = stale_by_room.get(room, 0) + 1
        states = {}
        for rid, m in self.room_models.items():
            session = self._capture_sessions.get(rid)
            covered = total = elapsed = None
            if session is not None:
                elapsed = round(time.monotonic() - session["started"], 1)
                covered, total = self._capture_coverage(rid, session)
            states[rid] = {"state": m.state, "capture_kind": m.capture_kind,
                      "baseline_samples": len(m._baseline),
                      "occupied_samples": len(m._occupied),
                      "occupied_reference": m.occupied_reference_ready,
                      "min_baseline": m.min_baseline,
                      "capture_remaining": m._capture_remaining,
                      "capture_samples": len(m._capture_buffer),
                      "capture_elapsed_seconds": elapsed,
                      "capture_min_seconds": CAPTURE_MIN_SECONDS,
                      "capture_links_covered": covered,
                      "capture_links_total": total,
                      "stale_links": stale_by_room.get(rid, 0),
                      # An occupied reference without an empty baseline can
                      # never score; tell the user which capture comes next.
                      "next_step": ("empty_capture_required"
                                    if (m.occupied_reference_ready
                                        and len(m._baseline) < m.min_baseline)
                                    else None),
                      # Last score evaluation, so a pinned score can be
                      # explained: value vs. baseline in robust-SD units.
                      "eval": m.last_eval,
                      # Capture-learned per-link weights (empty until both
                      # capture kinds supplied enough per-link evidence).
                      "learned_link_weights": m.link_weights,
                      # Away-mode (declared-empty) learning is active for
                      # this room; the baseline keeps growing until the
                      # user switches away mode off.
                      "away_learning": bool(getattr(m, "away_learning", False)),
                      # Away/adaptive learning hit the drift bound: the empty
                      # baseline is suspect and needs an explicit recapture.
                      "baseline_drift_suspect": m.baseline_drift_suspect,
                      # Proposed next weight set from the paired captures.
                      # v6 never applies it implicitly; adopting it is an
                      # explicit recalibration decision, so it stays visible
                      # here until a caller opts in via
                      # ``apply_pending_link_weights``.
                      "pending_link_weights": m.pending_link_weights,
                      # Capture quality warning if the last capture had issues
                      "capture_quality_warning": getattr(m, "_capture_quality_warning", None),
                      # Self-calibration view: mode, live label, committed and
                      # rejected windows, reference separation per kind.
                      "calibration": self._calibration_room_info_cached(rid, m),
                      "version": MODEL_VERSION, "last_reason": m.last_reason}
        return states

    def _room_link_stats(self) -> dict:
        """Per-room link coverage: totals, stale count and change cadence.

        ``median_seconds_since_change`` shows how fast the room's links
        actually report new values — the honest answer to "why does nothing
        change" when Thread diagnostics are sparse.
        """
        freshness = (self.matter_reader.link_freshness(dt_util.utcnow())
                     if self._is_matter() else {})
        stats: dict[str, dict] = {}
        for link_id, state in self.links.items():
            room = self._last_link_rooms.get(link_id)
            if not room:
                continue
            entry = stats.setdefault(room, {"links": 0, "stale_links": 0,
                                            "intra_room_links": 0,
                                            "inter_room_links": 0,
                                            "unresolved_links": 0,
                                            "_change_ages": []})
            entry["links"] += 1
            if "stale" in state.flags:
                entry["stale_links"] += 1
            scope = (self._link_signals.get(link_id) or {}).get("link_scope")
            if scope == "intra_room":
                entry["intra_room_links"] += 1
            elif scope == "inter_room":
                entry["inter_room_links"] += 1
            elif scope in ("unknown_target", "unassigned_target", "unassigned_link"):
                entry["unresolved_links"] += 1
            fresh = freshness.get(link_id) or {}
            age = fresh.get("seconds_since_change")
            if age is not None:
                entry["_change_ages"].append(float(age))
        for entry in stats.values():
            ages = entry.pop("_change_ages")
            entry["median_seconds_since_change"] = (
                round(sorted(ages)[len(ages) // 2], 1) if ages else None)
        return stats

    # -- link/room resolution -------------------------------------------------

    def _observer_room_map(self, nodes=None) -> dict[str, str | None]:
        """``matter-<node>`` observer id -> room, via the device's HA area.

        Only areas the user selected as sensing rooms qualify; observers whose
        device has no area or sits in an unselected area map to ``None`` and
        their links land in ``unassigned``.
        """
        configured = set(self._configured_room_ids())
        mapping: dict[str, str | None] = {}
        for observer in self._matter_observers(nodes):
            area_id = observer.get("area_id")
            room = None
            if area_id:
                rid = normalize_room_id(str(area_id))
                if rid in configured:
                    room = rid
            mapping[observer["observer"]] = room
        return mapping

    def _effective_link_rooms(self, nodes=None, observer_rooms=None) -> dict[str, str]:
        """Resolve every observed link to a room.

        An explicit ``link_rooms``/per-room mapping wins; the Matter source
        then falls back to the HA area of the observer's device; anything
        left lands in the fallback room (``unassigned`` for Matter).
        ``nodes`` lets the Matter poll reuse the node list it already fetched;
        ``observer_rooms`` lets a caller share one observer lookup across
        room resolution and link-target annotation within a single poll.
        """
        rooms: dict[str, str] = {}
        fallback = self._fallback_room()
        if observer_rooms is None:
            observer_rooms = (self._observer_room_map(nodes) if self._is_matter() else {})
        for link_id in self.links:
            room = resolve_link_room(link_id, self.link_rooms)
            if room is None:
                room = observer_rooms.get(str(link_id).split(":", 1)[0])
            rooms[link_id] = room or fallback
        return rooms

    def _secondary_room_assignments(self, link_rooms: dict[str, str]) -> dict[str, tuple[str, ...]]:
        """Rooms an inter-room link additionally weakly evidences.

        The RF path of an inter-room link crosses both endpoint rooms, so a
        body in either perturbs it. Rooms whose observers see mostly outward
        links (e.g. a hallway with no intra-room links) gain evidence this
        way. Feed-source links carry no scope info and get no extras.
        """
        if not self._is_matter():
            return {}
        configured = set(self._configured_room_ids())
        extras: dict[str, list[str]] = {}
        for link, room in link_rooms.items():
            entry = self._link_signals.get(link) or {}
            if entry.get("link_scope") != "inter_room":
                continue
            target = entry.get("target_room")
            if not target or target == room or target not in configured:
                continue
            extras.setdefault(link, []).append(target)
        return {link: tuple(rooms) for link, rooms in extras.items()}

    def _link_weight_map(self, link_rooms: dict[str, str],
                         link_extra_rooms: dict[str, tuple[str, ...]]) -> dict[tuple[str, str] | str, float]:
        """Per-(room, link) aggregation weight: scope prior × learned weight.

        The scope prior (intra/inter-room, target resolution) is static; the
        learned weight comes from the room's presence model and reflects
        which links actually discriminated empty from occupied during
        explicit captures. Links without learned weights stay neutral.
        Secondary-room contributions use a fixed damped weight instead of
        the scope prior.
        """
        weights: dict[tuple[str, str] | str, float] = {}
        for link, room in link_rooms.items():
            model = self.room_models.get(room)
            learned = model.link_weights.get(link, 1.0) if model else 1.0
            scope_key = (self._link_signals.get(link) or {}).get("link_scope")
            scope = (_LINK_SCOPE_WEIGHTS.get(scope_key, 1.0)
                     if isinstance(scope_key, str) else 1.0)
            weights[(room, link)] = scope * learned
        for link, rooms in link_extra_rooms.items():
            for room in rooms:
                model = self.room_models.get(room)
                learned = model.link_weights.get(link, 1.0) if model else 1.0
                weights[(room, link)] = _SECONDARY_ROOM_WEIGHT * learned
        return weights

    @staticmethod
    def _observer_node_id(link_id: str) -> int | None:
        """Matter node id behind a ``matter-<node>:<token>`` link id."""
        prefix = str(link_id).split(":", 1)[0]
        if not prefix.startswith("matter-"):
            return None
        try:
            return int(prefix[len("matter-"):])
        except ValueError:
            return None

    def _observer_ext_map(self) -> dict[int, str]:
        """Best-effort canonical ExtAddress per Matter node id.

        ``node_diagnostics`` reports MAC-48/EUI-64 candidates; the device's
        real ext address is the candidate other nodes actually report as a
        neighbor. When exactly one candidate appears in the neighbor tables
        it wins; otherwise the first candidate is used (pairing may then
        simply not form — never a wrong pairing).
        """
        neighbor_exts = {ext for ext in self.matter_reader.link_ext_addresses.values()
                         if ext}
        result: dict[int, str] = {}
        for node_id, identity in self._node_identity.items():
            candidates = []
            for raw in identity.get("ext_candidates") or []:
                canonical = normalize_ext_address(raw)
                if canonical is not None and canonical not in candidates:
                    candidates.append(canonical)
            if not candidates:
                continue
            matching = [c for c in candidates if c in neighbor_exts]
            result[node_id] = matching[0] if matching else candidates[0]
        return result

    def _refresh_link_endpoints(self) -> None:
        """Rebuild link_id -> (observer_ext, neighbor_ext) for path grouping."""
        ext_map = self._observer_ext_map()
        endpoints: dict[str, tuple[str, str]] = {}
        for link, neighbor_ext in self.matter_reader.link_ext_addresses.items():
            if link not in self.links:
                # Retired links (missed or stale-purged) keep their row in
                # the reader until it drops out of the table; their
                # endpoint pair is dead weight in exports and path grouping.
                continue
            node_id = self._observer_node_id(link)
            observer_ext = ext_map.get(node_id) if node_id is not None else None
            canonical = normalize_ext_address(neighbor_ext) or str(neighbor_ext)
            if observer_ext and canonical:
                endpoints[link] = (observer_ext, canonical)
        self._link_endpoints = endpoints

    def _path_room_maps(self, members: dict[str, tuple[str, ...]],
                        link_rooms: dict[str, str],
                        link_extra_rooms: dict[str, tuple[str, ...]] | None,
                        link_weights: dict[tuple[str, str] | str, float] | None):
        """Room assignment and weights for path-level LinkStates.

        A path belongs to the rooms of *both* endpoints: each member link
        contributes its observer room plus its resolved target room, so A->B
        and B->A together cover {roomA, roomB}. An explicit user mapping on
        any member overrides the automatic geometry. The path weight is the
        mean of its members' scope*learned weights.
        """
        prooms: dict[str, str] = {}
        pextra: dict[str, tuple[str, ...]] = {}
        pweights: dict[str, float] = {}
        weights = link_weights or {}
        for pid, mids in members.items():
            if len(mids) == 1 and mids[0] == pid:
                continue  # singleton link keeps its link-level maps
            manual = [room for room in
                      (resolve_link_room(m, self.link_rooms) for m in mids) if room]
            rooms: list[str] = []
            for member in mids:
                candidates = (link_rooms.get(member),
                              (self._link_signals.get(member) or {}).get("target_room"))
                for room in candidates:
                    if room and room != UNASSIGNED_ROOM and room not in rooms:
                        rooms.append(room)
            if manual:
                rooms = list(dict.fromkeys(manual))
            if not rooms:
                prooms[pid] = UNASSIGNED_ROOM
                continue
            prooms[pid] = rooms[0]
            if len(rooms) > 1:
                pextra[pid] = tuple(rooms[1:])
            member_weights = []
            for member in mids:
                member_room = link_rooms.get(member)
                weight = weights.get(member)
                if member_room is not None:
                    weight = weights.get((member_room, member), weight)
                if weight is None:
                    scope_key = (self._link_signals.get(member) or {}).get("link_scope")
                    scope = (_LINK_SCOPE_WEIGHTS.get(scope_key, 1.0)
                             if isinstance(scope_key, str) else 1.0)
                    model = self.room_models.get(member_room or "")
                    learned = model.link_weights.get(member, 1.0) if model else 1.0
                    weight = scope * learned
                member_weights.append(float(weight))
            pweights[pid] = (sum(member_weights) / len(member_weights)
                             if member_weights else 1.0)
        return prooms, pextra, pweights

    def _aggregate_rooms(self, link_rooms: dict[str, str],
                         link_weights: dict[tuple[str, str] | str, float] | None = None,
                         link_extra_rooms: dict[str, tuple[str, ...]] | None = None,
                         link_endpoints: dict[str, tuple[str, str]] | None = None) -> dict[str, RoomState]:
        """Aggregate links and emit an explicit unknown state per configured room."""
        states = list(self.links.values())
        if link_endpoints:
            # Directed links measuring the same physical path (A->B and B->A)
            # count as one evidence; room assignment then covers both
            # endpoint areas automatically unless the user mapped links.
            path_states, members = group_link_paths(states, link_endpoints)
            prooms, pextra, pweights = self._path_room_maps(
                members, link_rooms, link_extra_rooms, link_weights)
            link_rooms = {**link_rooms, **prooms}
            link_extra_rooms = {**(link_extra_rooms or {}), **pextra}
            link_weights = {**(link_weights or {}), **pweights}
            states = path_states
        rooms = aggregate_links(states, link_rooms,
                                link_weights=link_weights,
                                link_extra_rooms=link_extra_rooms)
        configured = set(link_rooms.values()) | set(self._configured_room_ids())
        for room_id in configured:
            if room_id not in rooms:
                rooms[room_id] = RoomState(room_id, None, "unknown", "unavailable", 0, 0.0,
                                           None, ("no_links_assigned",))
        return rooms

    def _capture_coverage(self, room_id: str, session: dict) -> tuple[int, int]:
        """(covered, total) room links that reported fresh data this session."""
        if self._is_matter():
            current = self.matter_reader.updates
            covered = total = 0
            for link_id, start_count in session["link_updates"].items():
                if link_id not in self.links:
                    # The link was dropped mid-session (its rows vanished and
                    # the grace period expired): it can never report again in
                    # this window, so counting it would stall every capture at
                    # the max duration for coverage that is unreachable.
                    continue
                total += 1
                if current.get(link_id, 0) > start_count:
                    covered += 1
            return covered, total
        # Feed source: a link is covered once its row was reported on any
        # poll of this session; links already dropped cannot report again
        # and are excluded from both counts, same as the Matter path.
        link_ids = session.get("link_ids") or {}
        seen = session.setdefault("seen_links", set())
        total = 0
        for link_id in link_ids:
            if link_id not in self.links:
                continue
            total += 1
            if (self._link_signals.get(link_id) or {}).get("last_poll_ok"):
                seen.add(link_id)
        covered = sum(1 for link_id in seen
                      if link_id in link_ids and link_id in self.links)
        return covered, total

    def _maybe_complete_capture(self, room_id: str, model: RoomPresenceModel) -> None:
        """Commit a measurement session once duration, samples and link
        coverage requirements are met (or the max duration forces it)."""
        session = self._capture_sessions.get(room_id)
        if session is None:
            # Capture state survived a restart: re-register with a fresh
            # timer and link snapshot rather than losing the session.
            session = self._start_capture_session(room_id, model.capture_kind)
            self._capture_sessions[room_id] = session
        elapsed = time.monotonic() - session["started"]
        if elapsed < CAPTURE_MIN_SECONDS:
            return
        if len(model._capture_buffer) < model.min_baseline:
            if elapsed >= CAPTURE_MAX_SECONDS:
                # Links died mid-session: waiting longer cannot help, so end
                # the session honestly instead of hanging in "capturing".
                model.abort_capture()
                model.last_reason = "capture_timeout_insufficient_samples"
                self._capture_sessions.pop(room_id, None)
                self._notify_capture(room_id, "timed out",
                                     "not enough fresh samples were collected")
                self._models_dirty = True
            return
        covered, total = self._capture_coverage(room_id, session)
        required = (math.ceil(total * CAPTURE_MIN_LINK_COVERAGE)
                    if total else 0)
        if covered < required and elapsed < CAPTURE_MAX_SECONDS:
            return
        partial = covered < required
        model.complete_capture()
        if partial:
            model.last_reason = f"{session['kind']}_capture_complete_partial_coverage"
        self._capture_sessions.pop(room_id, None)
        self._notify_capture(
            room_id,
            "finished" if not partial else "finished with partial link coverage",
            f"{session['kind']} baseline committed")
        self._models_dirty = True

    def _notify_capture(self, room_id: str, outcome: str, detail: str) -> None:
        """Surface capture-session outcomes as a persistent notification."""
        _LOGGER.info("capture %s for room %s: %s", outcome, room_id, detail)
        try:
            from homeassistant.components import persistent_notification
            label = room_label(self.hass, room_id) if room_id != UNASSIGNED_ROOM else room_id
            persistent_notification.async_create(
                self.hass, f"The {detail} for {label}.",
                title=f"ThreadSense calibration ({label}): {outcome}",
                notification_id=f"threadsense_capture_{room_id}")
        except Exception:
            _LOGGER.debug("capture notification failed for %s", room_id,
                          exc_info=True)

    def _detect_common_mode_poll(self, samples) -> dict | None:
        """Detect a mesh-wide RF event (channel change, router refresh).

        Compares each sample's RSSI/LQI fields against the values recorded
        for that link on the previous poll (``_link_signals`` still holds
        them — this must run before ``_record_link_signals``). Links with
        no previous record cannot "change", so first polls and newly
        appeared links never trigger. Returns a small info dict when the
        changed-link count and fraction exceed the bounds in the
        COMMON_MODE_POLL_* constants, else ``None``.
        """
        observed: dict[str, Any] = {}
        for sample in samples:
            observed[sample.link_id] = sample
        if len(observed) < COMMON_MODE_POLL_MIN_CHANGED:
            return None
        changed: list[str] = []
        observers = {str(link_id).split(":", 1)[0] for link_id in observed}
        for link_id, sample in observed.items():
            prev = self._link_signals.get(link_id)
            if prev is None:
                continue
            meta = sample.metadata or {}
            current = (sample.rssi_dbm, sample.lqi,
                       meta.get("last_rssi_dbm"), meta.get("average_rssi_dbm"))
            previous = (prev.get("rssi_dbm"), prev.get("lqi"),
                        prev.get("last_rssi_dbm"), prev.get("average_rssi_dbm"))
            if current != previous:
                changed.append(link_id)
        if (len(changed) < COMMON_MODE_POLL_MIN_CHANGED
                or len(changed) / len(observed) < COMMON_MODE_POLL_CHANGED_FRACTION):
            return None
        changed_observers = {str(link_id).split(":", 1)[0] for link_id in changed}
        if len(observers) > 1 and len(changed_observers) < 2:
            # One observer's neighborhood (or a single node's table
            # refresh) is not a mesh-wide event.
            return None
        return {"changed_links": len(changed),
                "observed_links": len(observed),
                "observers_affected": len(changed_observers)}

    def _carry_forward_rooms(self, raw_rooms: dict[str, RoomState],
                             common_mode: dict) -> dict[str, RoomState]:
        """Hold last poll's room outputs through a common-mode RF poll.

        Scoring a channel-change sweep would fabricate simultaneous
        occupancy, so labels and probabilities carry forward unchanged,
        confidence drops to ``low`` and the evidence marks the poll. Room
        models, captures, away/adaptive learning and self-calibration all
        skip the poll — the sweep is not evidence in either direction.
        """
        carried = self._last_room_outputs
        result: dict[str, RoomState] = {}
        for room_id, raw in raw_rooms.items():
            previous = carried.get(room_id)
            if previous is None:
                result[room_id] = RoomState(
                    room_id, None, "unknown", "unavailable",
                    raw.link_count if raw else 0,
                    raw.data_quality if raw else 0.0,
                    raw.updated_at if raw else None,
                    ("common_mode_no_reference",))
                continue
            result[room_id] = RoomState(
                room_id=previous.room_id,
                probability=previous.probability,
                label=previous.label,
                confidence=(previous.confidence
                            if previous.confidence == "unavailable" else "low"),
                link_count=raw.link_count if raw else previous.link_count,
                data_quality=(raw.data_quality if raw else previous.data_quality),
                updated_at=raw.updated_at if raw else previous.updated_at,
                evidence=tuple(previous.evidence) + ("common_mode_poll",),
                top_links=previous.top_links,
                link_evidence=previous.link_evidence)
        self._last_room_outputs = result
        return result

    def _apply_room_models(self, raw_rooms: dict[str, RoomState], *, eligible: bool,
                           common_mode: dict | None = None) -> dict[str, RoomState]:
        """Pass each room's aggregate score through its presence model."""
        self._last_common_mode = common_mode
        if common_mode is not None:
            result = self._carry_forward_rooms(raw_rooms, common_mode)
            self._invalidate_room_model_states()
            return result
        # Rooms whose links are all inter-room/unresolved boundary links have
        # no link fully inside the room; say so in the evidence instead of
        # letting the score imply intra-room coverage it cannot have.
        boundary_only: set[str] = set()
        if self._is_matter():
            scope_counts: dict[str, dict[str, int]] = {}
            for link_id, room in self._last_link_rooms.items():
                if not room or room == UNASSIGNED_ROOM:
                    continue
                entry = scope_counts.setdefault(room, {"links": 0, "intra": 0})
                entry["links"] += 1
                if (self._link_signals.get(link_id) or {}).get("link_scope") == "intra_room":
                    entry["intra"] += 1
            boundary_only = {room for room, counts in scope_counts.items()
                             if counts["links"] > 0 and counts["intra"] == 0}
        result: dict[str, RoomState] = {}
        for room_id, raw in raw_rooms.items():
            try:
                model = self._model_for(room_id)
                value = raw.probability if raw else None
                quality = raw.data_quality if raw else 0.0
                sample_eligible = (eligible and value is not None
                                   and quality >= model.quality_gate)
                # ``unassigned`` aggregates links that may belong to different
                # rooms, so its "empty" baseline would be meaningless; it stays
                # unknown until real per-room evidence exists.
                if (self._auto_baseline() and room_id != UNASSIGNED_ROOM
                        and model.state == "learning" and sample_eligible):
                    model.request_capture()
                    self._capture_sessions[room_id] = self._start_capture_session(
                        room_id, "empty")
                    # An auto capture owns the room's learning window just
                    # like a manual one: pending self-calibration samples
                    # are discarded, not committed later.
                    self._buffers.pop(room_id, None)
                    self._models_dirty = True
                out = model.update(
                    value, eligible=sample_eligible,
                    link_evidence=(raw.link_evidence if raw else None),
                    quality=(raw.data_quality if raw else None),
                    now=dt_util.utcnow())
                if self._away_mode and room_id != UNASSIGNED_ROOM:
                    model.begin_away_learning()
                    if sample_eligible:
                        model.learn_empty(
                            value,
                            link_evidence=(raw.link_evidence if raw else None))
                elif (self._adaptive_baseline() and room_id != UNASSIGNED_ROOM
                        and sample_eligible):
                    # Continuous, label-free baseline adaptation: only
                    # in-band samples are absorbed (never while the declared
                    # away window already learns, to avoid double-counting).
                    model.adapt(
                        value,
                        link_evidence=(raw.link_evidence if raw else None))
                # Self-calibration: label this poll's evidence and queue it
                # for delayed commit. Captures own their window exclusively.
                if room_id != UNASSIGNED_ROOM and model.state != "capturing":
                    try:
                        self._calibration_sample(room_id, raw, value)
                    except Exception:
                        _LOGGER.debug("calibration sample failed for %s",
                                      room_id, exc_info=True)
                    if sample_eligible and value is not None:
                        history = self._room_recent.setdefault(
                            room_id, deque(maxlen=TEACH_HISTORY_MAX))
                        history.append((
                            dt_util.utcnow(), value,
                            raw.link_evidence if raw else ()))
                previous_label = self._last_room_labels.get(room_id)
                if previous_label is not None and previous_label != out["label"]:
                    _LOGGER.info(
                        "room %s label %s -> %s (score=%s model_state=%s)",
                        room_id, previous_label, out["label"],
                        out["probability"], out["model_state"])
                self._last_room_labels[room_id] = out["label"]
                if model.state == "capturing":
                    self._maybe_complete_capture(room_id, model)
            except Exception:
                _LOGGER.exception("room model update failed for %s", room_id)
                out = {"probability": None, "label": "unknown",
                       "confidence": "unavailable", "model_state": "error",
                       "model_version": MODEL_VERSION, "evidence": ()}
            evidence = tuple(out["evidence"]) + (("model_state:" + out["model_state"]),)
            if room_id in boundary_only:
                evidence += ("no_intra_room_links",)
            result[room_id] = RoomState(
                room_id=room_id,
                probability=out["probability"],
                label=out["label"],
                # A room whose links all cross room boundaries has no
                # intra-room measurement at all; its score is boundary
                # leakage, so a real score is reported with low confidence
                # rather than the usual heuristic grade.
                confidence=("low" if room_id in boundary_only
                            and out["confidence"].startswith("heuristic_")
                            else out["confidence"]),
                link_count=raw.link_count if raw else 0,
                data_quality=quality,
                updated_at=raw.updated_at if raw else None,
                evidence=evidence,
                top_links=raw.top_links if raw else (),
            )
        try:
            self._calibration_commit(dt_util.utcnow())
        except Exception:
            _LOGGER.exception("calibration commit failed")
        self._last_room_outputs = result
        self._invalidate_room_model_states()
        return result

    def _note_poll_link_ids(self, link_ids, stale_ids=()) -> None:
        """Track link presence; absent *and* stale rows count as misses.

        ``stale_ids`` are links whose row was reported this poll but flagged
        ``stale`` (frame age beyond the parser's freshness bound). Their
        evidence is unusable, so they miss exactly like links that stopped
        being reported — LINK_MISS_LIMIT then retires them instead of
        letting a persistent cached row immortalize dead links.
        """
        seen = {str(link_id) for link_id in link_ids}
        stale = {str(link_id) for link_id in stale_ids}
        for link_id in seen - stale:
            self._link_misses[link_id] = 0
        for link_id in list(self.links):
            if link_id in seen and link_id not in stale:
                continue
            misses = self._link_misses.get(link_id, 0) + 1
            if misses >= LINK_MISS_LIMIT:
                self.links.pop(link_id, None)
                self._link_misses.pop(link_id, None)
                # Drop its per-link history too, or link ids that churn
                # (or a feed inventing new ones) grow memory without bound.
                self.processor.forget(link_id)
            else:
                self._link_misses[link_id] = misses
        for link_id in list(self._link_misses):
            if link_id not in self.links:
                self._link_misses.pop(link_id, None)
        for link_id in list(self._link_signals):
            if link_id not in self.links:
                self._link_signals.pop(link_id, None)
        for link_id in list(self._link_counter_prev):
            if link_id not in self.links:
                self._link_counter_prev.pop(link_id, None)

    # -- per-link signal metrics & HA context -----------------------------------

    _LINK_SIGNAL_KEYS = (
        "last_rssi_dbm", "average_rssi_dbm", "frame_error_rate", "message_error_rate",
        "age_seconds", "path_cost", "link_quality_in", "link_quality_out", "rloc16",
        "rx_on_when_idle", "full_thread_device", "full_network_data", "is_child",
    )

    def _record_link_signals(self, samples) -> None:
        """Store the latest measured metrics per link for diagnostics.

        ``stale`` rows are skipped: their metrics describe a frame heard
        long ago, so refreshing the entry would present dead links as
        current and resurrect them in per-link summaries after the link
        itself was retired by miss-counting.
        """
        now = dt_util.utcnow()
        for sample in samples:
            if "stale" in (sample.quality_flags or ()):
                continue
            meta = sample.metadata or {}
            entry = self._link_signals.setdefault(sample.link_id, {})
            for key in self._LINK_SIGNAL_KEYS:
                entry[key] = meta.get(key)
            entry["rssi_dbm"] = sample.rssi_dbm
            entry["lqi"] = sample.lqi
            entry["source_id"] = sample.source_id
            entry["last_poll_ok"] = True
            entry["last_sample_at"] = now.isoformat()
            self._note_counter_deltas(sample.link_id, meta)

    _COUNTER_KEYS = ("link_frame_counter", "mle_frame_counter")

    def _note_counter_deltas(self, link_id: str, meta: dict) -> None:
        """Per-poll frame-counter deltas for diagnostics export only.

        Frame/MLE counters move with mesh traffic; their deltas are a weak
        liveness signal at best, so they inform diagnostics but never feed
        scoring. A decreasing counter means a reset/wrap — reported as
        ``None`` rather than a fabricated negative delta.
        """
        prev = self._link_counter_prev.setdefault(link_id, {})
        entry = self._link_signals.setdefault(link_id, {})
        for key in self._COUNTER_KEYS:
            current = meta.get(key)
            if (isinstance(current, bool)
                    or not isinstance(current, (int, float))):
                continue
            current = int(current)
            old = prev.get(key)
            entry[f"{key}_delta"] = (current - old
                                     if isinstance(old, int) and current >= old
                                     else None)
            prev[key] = current

    _RAW_SAMPLE_KEYS = (
        "average_rssi_dbm", "last_rssi_dbm", "age_seconds",
        "frame_error_rate", "message_error_rate",
        "link_quality_in", "link_quality_out", "path_cost", "rloc16",
        "rx_on_when_idle", "full_thread_device", "full_network_data",
        "is_child", "link_frame_counter", "mle_frame_counter",
    )

    def _raw_recording(self) -> bool:
        return bool(entry_value(self.entry, CONF_RECORD_RAW, False))

    def _record_raw_samples(self, samples, link_rooms: dict,
                            link_states: dict | None = None) -> None:
        """Buffer raw per-link measurements for the opt-in debug export.

        Records stay in memory only (bounded deque) until
        ``async_export_raw_samples`` writes them to a local JSONL file —
        nothing leaves the HA host and nothing is persisted by default.

        Each record carries everything a replay needs to reproduce the
        live pipeline: ``flags`` are the LinkState flags the processor
        computed for that exact sample (input flags like ``stale`` plus
        ``no_new_frame``/``counter_reset``/``topology_changed``/...),
        ``target_room``/``link_scope`` the resolved link-target
        attribution, and ``room`` the effective aggregation room. Path
        grouping uses ``link_endpoints`` from ``_meta``.
        """
        if not self._raw_recording():
            return
        now = dt_util.utcnow().isoformat()
        states = link_states or {}
        for sample in samples:
            meta = sample.metadata or {}
            state = states.get(sample.link_id)
            signals = self._link_signals.get(sample.link_id) or {}
            record = {"t": now, "link": sample.link_id, "src": sample.source_id,
                      "room": link_rooms.get(sample.link_id),
                      "rssi": sample.rssi_dbm, "lqi": sample.lqi,
                      "flags": list(state.flags) if state is not None else [],
                      "target_room": signals.get("target_room"),
                      "link_scope": signals.get("link_scope")}
            for key in self._RAW_SAMPLE_KEYS:
                record[key] = meta.get(key)
            self._raw_records.append(record)

    def _record_context_snapshot(self) -> None:
        """Buffer HA entity context for offline ground-truth correlation.

        One ``ctx`` record per room with the states of the entities assigned
        to its HA area (motion detectors, mmWave/radar sensors, lights, ... —
        whatever ``_room_context`` already collects) plus one ``sys`` record
        with the effective away-mode flags. These lines carry ``kind`` so
        they are distinguishable from raw link samples (which have none).
        """
        if not self._raw_recording():
            return
        now = dt_util.utcnow().isoformat()
        for room_id, info in self._room_context().items():
            self._raw_records.append({
                "t": now, "kind": "ctx", "room": room_id,
                # area_entity_count keeps rooms whose area has entities but
                # none usable as context distinguishable from unmapped rooms.
                "area_entity_count": info.get("area_entity_count"),
                "states": {entity_id: {"s": values.get("state"),
                                       "dc": values.get("device_class")}
                           for entity_id, values in
                           (info.get("entities") or {}).items()}})
        self._raw_records.append({
            "t": now, "kind": "sys",
            "common_mode": self._last_common_mode,
            "away_mode": self._away_mode,
            "away_manual": self._away_manual,
            "away_entity": self._away_entity,
            "away_entity_suppressed": self._away_entity_suppressed})

    def _export_targets(self) -> list[tuple[str, str]]:
        """``(directory, url_base)`` pairs an export is written to and served from.

        ``<config>/www/threadsense_exports`` maps to the core ``/local/``
        route — the most widely supported download path on every HA
        release. The integration's own ``www/exports`` maps to the panel
        static route (``/threadsense_static/exports/``) as a fallback for
        hosts where ``<config>/www`` does not exist. Like ``/local/`` the
        URLs are reachable on the LAN without login; delete exports when
        the analysis is done.
        """
        targets: list[tuple[str, str]] = []
        try:
            config = getattr(self.hass, "config", None)
            www = config.path("www") if config is not None else None
        except Exception:  # noqa: BLE001 - fallback target still applies
            www = None
        if www and os.path.isdir(www):
            targets.append((os.path.join(www, "threadsense_exports"),
                            "/local/threadsense_exports"))
        targets.append((os.fspath(EXPORT_DIR), EXPORT_URL_BASE))
        return targets

    async def async_export_raw_samples(self) -> dict:
        """Write buffered raw samples as JSONL and return download locations.

        The file is written to every available export target (see
        ``_export_targets``) so the panel can try each URL until one
        answers — a single broken static route must not make the export
        unreachable. The first line of each file is a ``_meta`` object with
        the model version, options and room mapping needed to replay the
        data offline; every following line is one record — raw link
        samples have no ``kind`` field, while ``ctx`` (per-room HA entity
        states: motion, mmWave, ...) and ``sys`` (away-mode flags) lines
        are evaluation context.
        """
        stamp = dt_util.utcnow().strftime("%Y%m%dT%H%M%SZ")
        # Second-resolution stamps collide when two exports run in the
        # same second (parallel entries, retries); a short uuid keeps every
        # file unique while preserving the sortable timestamp prefix.
        filename = (f"threadsense_raw_{self.entry.entry_id}_{stamp}_"
                    f"{uuid.uuid4().hex[:8]}.jsonl")
        meta = {
            "kind": "threadsense_raw_export",
            "generated_at": dt_util.utcnow().isoformat(),
            "entry_id": self.entry.entry_id,
            "source": entry_value(self.entry, CONF_SOURCE, MATTER_SOURCE),
            "model_version": MODEL_VERSION,
            "options": {
                "occupied_threshold": self._occupied_threshold(),
                "auto_threshold": self._auto_threshold(),
                "scan_interval": self._scan_interval(self.entry),
                "auto_baseline": self._auto_baseline(),
                "adaptive_baseline": self._adaptive_baseline(),
                "record_raw": self._raw_recording(),
            },
            "link_rooms": dict(self._last_link_rooms),
            # Endpoint pairs let replay group A->B / B->A into physical
            # paths exactly like the live pipeline; model payloads let a
            # replay warm-start from the calibrated state at export time.
            "link_endpoints": {k: list(v) for k, v in self._link_endpoints.items()},
            "room_model_payloads": {rid: m.to_dict()
                                    for rid, m in self.room_models.items()},
            # Capture-learned per-link evidence weights per room (empty
            # until paired captures produce a proposal that was applied);
            # replay uses them instead of neutral weights when present.
            "learned_link_weights": {rid: m.link_weights
                                     for rid, m in self.room_models.items()
                                     if m.link_weights},
            # node_id -> network type + EUI-64 candidates, so replay can
            # tell Thread routers from Wi-Fi-only nodes behind each
            # ``matter-<node>:`` link prefix.
            "node_identity": {str(node_id): {
                "network_type": info.get("network_type"),
                "ext_candidates": info.get("ext_candidates")}
                for node_id, info in self._node_identity.items()},
            "context_entities": self._context_entity_counts(
                self._room_context()),
            "room_states": self._room_states_summary(self.data or {}),
            "room_models": self.room_model_states(),
            "record_kinds": {
                "sample": ("raw per-link RF measurement (no kind field); "
                           "flags/target_room/link_scope annotate it"),
                "ctx": ("per-room HA entity states for the poll "
                        "(motion/mmWave context); emitted even for rooms "
                        "with zero context entities"),
                "sys": ("integration flags such as away mode and the "
                        "common-mode poll detector"),
            },
            "records": len(self._raw_records),
            "buffer_capacity": RAW_EXPORT_MAX_RECORDS,
        }
        records = list(self._raw_records)
        targets = self._export_targets()
        written: list[dict] = []
        failures: list[str] = []

        def _write() -> None:
            meta_line = json.dumps({"_meta": meta}, separators=(",", ":"),
                                   default=str) + "\n"
            for directory, url_base in targets:
                try:
                    os.makedirs(directory, exist_ok=True)
                    path = os.path.join(directory, filename)
                    with open(path, "w", encoding="utf-8") as handle:
                        handle.write(meta_line)
                        handle.writelines(
                            json.dumps(record, separators=(",", ":"),
                                       default=str) + "\n"
                            for record in records)
                    try:
                        siblings = sorted(
                            (os.path.join(directory, name)
                             for name in os.listdir(directory)
                             if name.startswith(
                                 f"threadsense_raw_{self.entry.entry_id}_")
                             and name.endswith(".jsonl")),
                            key=os.path.getmtime, reverse=True)
                        for old in siblings[RAW_EXPORT_KEEP_FILES:]:
                            os.remove(old)
                    except OSError:
                        pass
                    written.append({"path": path,
                                    "url": f"{url_base}/{filename}"})
                except OSError as err:
                    failures.append(f"{url_base}: {err}")

        await self.hass.async_add_executor_job(_write)
        if not written:
            raise OSError("raw export failed for all targets: "
                          + "; ".join(failures))
        urls = [item["url"] for item in written]
        return {"path": written[0]["path"], "url": urls[0], "urls": urls,
                "records": len(records),
                "warnings": failures or None}

    def _mark_link_poll_results(self, seen_link_ids) -> None:
        """Flag links missing from this poll's samples as not freshly measured."""
        seen = {str(link_id) for link_id in seen_link_ids}
        for link_id, entry in self._link_signals.items():
            entry["last_poll_ok"] = link_id in seen

    def _link_signals_summary(self) -> dict:
        """Per-link signal metrics merged with reader freshness for export."""
        freshness = (self.matter_reader.link_freshness(dt_util.utcnow())
                     if self._is_matter() else {})
        summary = {}
        for link_id, entry in self._link_signals.items():
            item = dict(entry)
            fresh = freshness.get(link_id) or {}
            item["seconds_since_change"] = fresh.get("seconds_since_change")
            item["seconds_since_seen"] = fresh.get("seconds_since_seen")
            item["updates"] = fresh.get("updates", 0)
            summary[link_id] = item
        return summary

    _CONTEXT_DOMAINS: ClassVar[frozenset[str]] = frozenset(
        {"binary_sensor", "sensor", "switch", "light"})
    _CONTEXT_MAX_ENTITIES = 40

    def _context_entity_counts(self, context: dict | None) -> dict[str, int]:
        """Configured room -> usable context-entity count (0 = none).

        Rooms missing from ``context`` entirely (no matching HA area, or
        registries unavailable) report 0, so diagnostics can distinguish
        "room has no area-mapped entities" from "context not collected".
        """
        counts = {rid: 0 for rid in self._configured_room_ids()
                  if rid != UNASSIGNED_ROOM}
        for rid, info in (context or {}).items():
            counts[rid] = len((info or {}).get("entities") or {})
        return counts

    def _room_context(self) -> dict:
        """HA entity states per configured room, as diagnostics context.

        Door/window, motion and light states are covariates that help
        interpret RF changes (an open door changes attenuation) and support
        manual empty/occupied labeling. They are context only: they never
        train the room model by themselves.
        """
        try:
            from homeassistant.helpers import device_registry as dr
            from homeassistant.helpers import entity_registry as er
            registry = er.async_get(self.hass)
            devices = dr.async_get(self.hass)
        except Exception:  # noqa: BLE001 - context is best-effort
            return {}
        context: dict[str, dict] = {}
        for room_id in self._configured_room_ids():
            if room_id == UNASSIGNED_ROOM:
                continue
            try:
                area_id = matching_area_id(self.hass, room_id)
            except Exception:  # noqa: BLE001
                area_id = None
            if not area_id:
                continue
            try:
                entity_ids = set(registry.async_entities_for_area(area_id))
            except Exception:  # noqa: BLE001 - older registries lack the helper
                entity_ids = set()
            # Most entities inherit their area from the device rather than
            # carrying an explicit area_id, so include devices assigned to
            # the area as well.
            try:
                area_device_ids = {device.id for device in
                                   dr.async_entries_for_area(devices, area_id)}
            except Exception:  # noqa: BLE001
                area_device_ids = set()
            if area_device_ids:
                for entity_id, reg_entry in getattr(registry, "entities", {}).items():
                    if (getattr(reg_entry, "area_id", None) in (None, area_id)
                            and getattr(reg_entry, "device_id", None) in area_device_ids):
                        entity_ids.add(entity_id)
            entities: dict[str, dict] = {}
            for entity_id in sorted(entity_ids):
                if len(entities) >= self._CONTEXT_MAX_ENTITIES:
                    break
                domain = entity_id.split(".", 1)[0]
                if domain not in self._CONTEXT_DOMAINS:
                    continue
                try:
                    reg_entry = registry.async_get(entity_id)
                    if reg_entry is not None and getattr(reg_entry, "platform", None) == DOMAIN:
                        continue  # never report our own entities as context
                except Exception:  # noqa: BLE001
                    pass
                state = self.hass.states.get(entity_id)
                if state is None:
                    continue
                entities[entity_id] = {"state": state.state,
                                       "device_class": state.attributes.get("device_class")}
            # Emit the room even with zero usable entities: an empty
            # ``entities`` map plus ``area_entity_count`` tells "area has
            # entities but none in context domains" apart from "area has
            # nothing mapped" — the difference between a config gap and a
            # genuinely empty room for offline ground truth.
            context[room_id] = {"area_id": area_id, "entities": entities,
                                "area_entity_count": len(entity_ids)}
        return context

    # -- sources ----------------------------------------------------------------

    def _unavailable(self, diagnostic: str, **extra) -> dict:
        """Unavailable payload that preserves the last known link context.

        A transient source failure must not blank ``link_room_mapping`` or
        drop already tracked links: the mapping and signal metrics survive
        until a successful poll replaces them.
        """
        quality = (sum(s.quality for s in self.links.values()) / max(len(self.links), 1)
                   if self.links else 0.0)
        return {"source": "unknown", "status": "source_unavailable", "sample": None,
                "links": dict(self.links), "rooms": {},
                "link_rooms": dict(self._last_link_rooms),
                "data_quality": round(quality, 4), "context": self._room_context(),
                "room_links": self._room_link_stats(),
                "diagnostic": diagnostic, "collector_available": False, "simulated": False,
                **extra}

    async def _async_update_data(self):
        """One poll cycle, guarded so a bug can never silence every entity.

        DataUpdateCoordinator marks *all* entities unavailable when the
        update raises; returning an honest ``unavailable`` payload instead
        keeps sensors alive and shows the actual error.
        """
        try:
            return await self._async_update_data_inner()
        except Exception as err:
            _LOGGER.exception("poll cycle failed")
            return self._unavailable(
                f"Internal update error ({type(err).__name__}: {err})",
                source=entry_value(self.entry, CONF_SOURCE, MATTER_SOURCE))

    async def _async_update_data_inner(self):
        poll_started = time.monotonic()
        self._invalidate_room_model_states()
        self._last_common_mode = None
        await self._ensure_models_loaded()
        # Options may change the room mapping, feed URL or away entity;
        # re-read each cycle.
        self.link_rooms = self._configured_link_rooms()
        self._sync_away_entity()
        await self._ensure_calibration_labeler()
        source = entry_value(self.entry, CONF_SOURCE, MATTER_SOURCE)
        if source == FEED_SOURCE:
            data = await self._update_feed()
        elif source == MATTER_SOURCE:
            data = await self._update_matter()
        else:
            # Legacy entries configured with the removed simulator source land
            # here: report unavailable instead of inventing samples.
            self._note_poll_link_ids(())
            return self._unavailable(
                f"Data source '{source}' is not supported; reconfigure the entry "
                "to Matter diagnostics or a neighbor feed", source=str(source))
        await self._maybe_save_models()
        if isinstance(data, dict):
            data["context"] = self._room_context()
            data["room_links"] = self._room_link_stats()
            # How long one coordinator cycle actually took — separates
            # "poll interval" from "work done per poll" in diagnostics.
            data["poll_seconds"] = round(time.monotonic() - poll_started, 3)
            self._record_context_snapshot()
        return data

    async def _update_feed(self) -> dict:
        url = self._diagnostics_url()
        if not valid_feed_url(url):
            # Options are validated on save, but entries can also arrive via
            # import/reload; never hand an unparseable URL to the HTTP client.
            self._note_poll_link_ids(())
            return self._unavailable("Diagnostics feed URL is missing or invalid",
                                     source=FEED_SOURCE)
        try:
            session = async_get_clientsession(self.hass)
            # No redirects: the feed is the URL the user configured, nothing else.
            # The token travels as a Bearer header — never inside the URL — so
            # it cannot leak into logs, redirects or the stored feed_url attr.
            headers = None
            token = self._feed_token()
            if token:
                headers = {"Authorization": f"Bearer {token}"}
            async with session.get(url, timeout=FEED_TIMEOUT, allow_redirects=False,
                                   headers=headers) as response:
                response.raise_for_status()
                if response.status != 200:
                    raise aiohttp.ClientResponseError(
                        response.request_info, (), status=response.status,
                        message="feed did not answer 200 (redirects are not followed)")
                # Accumulate to EOF but stop as soon as the cap is passed, so a
                # broken or hostile endpoint cannot exhaust HA's memory.
                # (A single read(n) may legally return fewer bytes than are
                # coming, which would truncate normal feeds and miss big ones.)
                body = bytearray()
                async for chunk in response.content.iter_chunked(64 * 1024):
                    body += chunk
                    if len(body) > MAX_FEED_BYTES:
                        self._note_poll_link_ids(())
                        return self._unavailable(
                            f"Diagnostics feed response exceeds {MAX_FEED_BYTES // 1024} KiB",
                            source=FEED_SOURCE)
            payload = json.loads(bytes(body))
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            _LOGGER.debug("neighbor feed request failed: %s", err)
            self._note_poll_link_ids(())
            return self._unavailable(f"Diagnostics feed request failed ({type(err).__name__})",
                                     source=FEED_SOURCE)
        try:
            samples = parse_feed_payload(payload)
        except (TypeError, ValueError):
            # One malformed row must not take down the whole update; the
            # parser sanitizes values, so this is a last-resort guard.
            _LOGGER.debug("neighbor feed payload malformed", exc_info=True)
            self._note_poll_link_ids(())
            return self._unavailable("Diagnostics feed payload is malformed",
                                     source=FEED_SOURCE)
        if not samples:
            self._note_poll_link_ids(())
            return self._unavailable("Feed contained no measured neighbor diagnostics",
                                     source=FEED_SOURCE, status="insufficient_thread_diagnostics")
        if len({sample.link_id for sample in samples}) > MAX_OBSERVED_LINKS:
            # Far beyond any real home mesh; refuse rather than track it.
            self._note_poll_link_ids(())
            return self._unavailable(f"Diagnostics feed lists more than {MAX_OBSERVED_LINKS} links",
                                     source=FEED_SOURCE)
        poll_states = {}
        stale_ids = set()
        for sample in samples:
            state = self.processor.add(sample)
            poll_states[sample.link_id] = state
            if "stale" in state.flags:
                # Stale rows carry no usable evidence; not storing them
                # lets miss-counting retire the link (see _note_poll_link_ids)
                # while the last fresh LinkState decays normally.
                stale_ids.add(sample.link_id)
            else:
                self.links[state.link_id] = state
        self.latest_sample = samples[-1]
        self._note_poll_link_ids((s.link_id for s in samples), stale_ids)
        common_mode = self._detect_common_mode_poll(samples)
        self._record_link_signals(samples)
        # Stale rows were reported but carry no usable evidence; they must
        # not count as fresh coverage for capture sessions either.
        self._mark_link_poll_results(
            s.link_id for s in samples if s.link_id not in stale_ids)
        link_rooms = self._effective_link_rooms()
        self._last_link_rooms = dict(link_rooms)
        self._record_raw_samples(samples, link_rooms, poll_states)
        link_extra = self._secondary_room_assignments(link_rooms)
        raw_rooms = self._aggregate_rooms(link_rooms,
                                          self._link_weight_map(link_rooms, link_extra),
                                          link_extra)
        rooms = self._apply_room_models(raw_rooms, eligible=True,
                                        common_mode=common_mode)
        quality = sum(s.quality for s in self.links.values()) / max(len(self.links), 1)
        return {"source": FEED_SOURCE, "status": "measured", "sample": samples[-1],
                "links": dict(self.links), "rooms": rooms, "link_rooms": link_rooms,
                "common_mode": common_mode,
                "data_quality": round(quality, 4),
                "diagnostic": f"{len(samples)} measured neighbor diagnostics parsed",
                "feed_url": url, "simulated": False}

    def _matter_client(self):
        """HA's Matter Server client, or ``None`` when Matter is not loaded.

        The Matter integration stores ``MatterEntryData(adapter, listen_task)``
        in ``hass.data["matter"]`` — it never sets ``entry.runtime_data``.
        """
        entries = self.hass.config_entries.async_loaded_entries(MATTER_DOMAIN)
        if not entries:
            return None
        try:
            # The integration's own helper (single-fabric assumption, same as
            # the Matter integration itself makes).
            from homeassistant.components.matter.helpers import get_matter
            return get_matter(self.hass).matter_client
        except Exception:
            _LOGGER.debug("get_matter() unavailable; scanning hass.data", exc_info=True)
        try:
            for entry_data in (self.hass.data.get(MATTER_DOMAIN) or {}).values():
                adapter = getattr(entry_data, "adapter", None)
                client = getattr(adapter, "matter_client", None)
                if client is not None:
                    return client
        except Exception:
            _LOGGER.debug("Matter adapter scan failed", exc_info=True)
        return None

    @staticmethod
    def _node_attributes(node) -> dict:
        attributes = getattr(getattr(node, "node_data", None), "attributes", None)
        return attributes if isinstance(attributes, dict) else {}

    @staticmethod
    def _cluster_object(node, cluster_id: int):
        """Structured cluster object from ``node.endpoints``.

        ``refresh_attribute`` writes its result here — into
        ``endpoint.clusters`` — *not* into ``node_data.attributes``, which is
        only fed by server-side attribute subscriptions. The diagnostics
        cluster is not subscribed, so the structured view is the only place
        on-demand reads become visible.
        """
        endpoints = getattr(node, "endpoints", None) or {}
        values = endpoints.values() if isinstance(endpoints, dict) else endpoints
        for endpoint in values:
            get_cluster = getattr(endpoint, "get_cluster", None)
            if get_cluster is not None:
                try:
                    cluster = get_cluster(cluster_id)
                except Exception:  # noqa: BLE001 - tolerate odd endpoint shapes
                    cluster = None
                if cluster is not None:
                    return cluster
            clusters = getattr(endpoint, "clusters", None)
            if isinstance(clusters, dict):
                cluster = clusters.get(cluster_id)
                if cluster is not None:
                    return cluster
        return None

    @staticmethod
    def _cluster_value_present(value) -> bool:
        return value is not None and type(value).__name__ != "NullValue"

    @staticmethod
    def _segment_matches(text, target: int) -> bool:
        """True when a path segment denotes ``target`` in decimal or hex.

        Attribute paths look like ``<endpoint>/<cluster>/<attribute>``; the
        cluster segment is matched as decimal or hex so both ``0/53/7`` and
        ``0/35/7`` spellings resolve to cluster 0x0035, and ``0x7``/``07``
        spellings resolve to attribute 7.
        """
        s = str(text)
        try:
            if int(s, 0) == target:
                return True
        except (TypeError, ValueError):
            pass
        try:
            return int(s, 16) == target
        except (TypeError, ValueError):
            return False

    def _cluster_attribute(self, node, cluster: int, attribute: int):
        """One attribute of ``cluster`` on the node, tolerant of path format.

        Attribute paths look like ``<endpoint>/<cluster>/<attribute>``; the
        cluster and attribute segments are matched as decimal or hex so both
        ``0/53/7`` and ``0/35/7`` spellings resolve to cluster 0x0035, and
        ``0x7``/``07`` spellings resolve to attribute 7.
        """
        cluster_obj = (self._cluster_object(node, cluster)
                       if cluster == THREAD_NETWORK_DIAGNOSTICS_CLUSTER else None)
        field = CLUSTER_SCALAR_FIELDS.get(attribute)
        # For the diagnostics cluster prefer the structured view: it carries
        # on-demand refresh_attribute results the raw attribute dict lacks.
        if cluster_obj is not None and field is not None:
            value = getattr(cluster_obj, field, None)
            if self._cluster_value_present(value):
                return value
        attributes = self._node_attributes(node)
        for spelling in (f"0/{cluster}/{attribute}",
                         f"0/0x{cluster:x}/0x{attribute:x}"):
            value = attributes.get(spelling)
            if value is not None:
                return value
        for path, val in attributes.items():
            parts = str(path).split("/")
            if (len(parts) == 3
                    and self._segment_matches(parts[0], 0)
                    and self._segment_matches(parts[1], cluster)
                    and self._segment_matches(parts[2], attribute)):
                return val
        return None

    def _neighbor_table(self, node):
        """The node's NeighborTable attribute value (cluster 0x0035, attr 0x0007)."""
        # Prefer the structured cluster object: refresh_attribute updates it,
        # while node_data.attributes only changes via server subscriptions.
        cluster = self._cluster_object(node, THREAD_NETWORK_DIAGNOSTICS_CLUSTER)
        table = getattr(cluster, "neighborTable", None) if cluster is not None else None
        if isinstance(table, (list, tuple)):
            return list(table)
        return self._cluster_attribute(node, THREAD_NETWORK_DIAGNOSTICS_CLUSTER,
                                       NEIGHBOR_TABLE_ATTRIBUTE)

    def _route_table(self, node):
        """The node's RouteTable attribute value (cluster 0x0035, attr 0x0008)."""
        cluster = self._cluster_object(node, THREAD_NETWORK_DIAGNOSTICS_CLUSTER)
        table = getattr(cluster, "routeTable", None) if cluster is not None else None
        if isinstance(table, (list, tuple)):
            return list(table)
        return self._cluster_attribute(node, THREAD_NETWORK_DIAGNOSTICS_CLUSTER,
                                       ROUTE_TABLE_ATTRIBUTE)

    def _network_attributes(self, node) -> dict | None:
        """Scalar Thread Network Diagnostics attributes present on the node.

        Values pass through ``_jsonable`` so binary/octet-string fields stay
        JSON-serializable for the diagnostics export.
        """
        info = {}
        for name, attribute in CLUSTER_ATTRIBUTE_IDS.items():
            value = self._cluster_attribute(node, THREAD_NETWORK_DIAGNOSTICS_CLUSTER, attribute)
            if value is not None:
                info[name] = _jsonable(value)
        return info or None

    def _matter_nodes(self):
        """All Matter client nodes, or ``None`` when Matter is not loaded."""
        client = self._matter_client()
        if client is None:
            return None
        try:
            return list(client.get_nodes())
        except Exception:
            _LOGGER.debug("Matter client get_nodes() failed", exc_info=True)
            return []

    def _matter_snapshots(self, nodes) -> list[MatterNodeSnapshot]:
        snapshots = []
        for node in nodes:
            try:
                snapshots.append(MatterNodeSnapshot(
                    node_id=node.node_id, available=bool(getattr(node, "available", False)),
                    neighbor_table=self._neighbor_table(node),
                    route_table=self._route_table(node),
                    network=self._network_attributes(node),
                    extra_diagnostics=self._extra_diagnostics(node)))
            except Exception:
                _LOGGER.debug("skipping malformed Matter node", exc_info=True)
        return snapshots

    def _extra_diagnostics(self, node) -> dict | None:
        """General/Wi-Fi diagnostics cluster attributes, cache-only.

        Context for the diagnostics export only: these describe the node's
        own interfaces, not Thread link measurements, so they never feed
        samples.
        """
        result: dict = {}
        for name, attrs, cluster in (
            ("general_diagnostics", GENERAL_DIAGNOSTICS_ATTRIBUTES,
             GENERAL_DIAGNOSTICS_CLUSTER),
            ("wifi_diagnostics", WIFI_DIAGNOSTICS_ATTRIBUTES,
             WIFI_NETWORK_DIAGNOSTICS_CLUSTER),
        ):
            values = {}
            for key, attribute_id in attrs.items():
                value = self._cluster_attribute(node, cluster, attribute_id)
                if value is not None:
                    values[key] = _jsonable(value)
            if values:
                result[name] = values
        return result or None

    async def _refresh_node_identities(self, client, nodes,
                                       deadline: float) -> None:
        """Resolve network type + MAC candidates per node, once, bounded.

        ``node_diagnostics`` performs interface/IP lookups, so it is only
        called for nodes not yet resolved (failures retried after a delay).
        ``deadline`` is a ``time.monotonic()`` timestamp shared with the
        table refreshes so all on-demand reads fit one poll budget.
        """
        resolver = getattr(client, "node_diagnostics", None)
        if resolver is None:
            return
        now = time.monotonic()
        pending = [
            node for node in nodes
            if getattr(node, "available", False)
            and getattr(node, "node_id", None) is not None
            and node.node_id not in self._node_identity
            and now - self._node_identity_failed.get(node.node_id, -1e9)
            >= NODE_IDENTITY_RETRY_SECONDS
        ]
        for node in pending[:NODE_IDENTITY_PER_POLL]:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                info = await asyncio.wait_for(
                    resolver(node.node_id),
                    timeout=min(MATTER_REFRESH_TIMEOUT, remaining))
                network_type = getattr(info, "network_type", None)
                self._node_identity[node.node_id] = {
                    "network_type": getattr(network_type, "value", network_type),
                    "ext_candidates": _mac_ext_candidates(
                        getattr(info, "mac_address", None)),
                    "ip_count": len(getattr(info, "ip_adresses", None) or []),
                }
            except Exception:  # noqa: BLE001 - identity lookup must not stall polling
                self._node_identity_failed[node.node_id] = now

    def _annotate_link_targets(self, link_rooms, link_ext, observer_rooms) -> None:
        """Resolve each link's ExtAddress to a Matter node and its room.

        Best-effort: neighbor ExtAddresses may be random and not match any
        known node; those links are marked ``unknown_target``.
        """
        ext_to_node = {}
        for node_id, identity in self._node_identity.items():
            for candidate in identity.get("ext_candidates") or []:
                canonical = normalize_ext_address(candidate)
                if canonical is not None:
                    ext_to_node.setdefault(canonical, node_id)
        for link, room in link_rooms.items():
            entry = self._link_signals.setdefault(link, {})
            raw_ext = link_ext.get(link)
            target_node = ext_to_node.get(
                normalize_ext_address(raw_ext) or str(raw_ext))
            target_room = (observer_rooms.get(observer_id(target_node))
                           if target_node is not None else None)
            if room == UNASSIGNED_ROOM:
                # The observer's own room is unknown, so intra/inter-room
                # classification is meaningless regardless of the target.
                scope = "unassigned_link"
            elif target_node is None:
                scope = "unknown_target"
            elif target_room is None:
                scope = "unassigned_target"
            elif target_room == room:
                scope = "intra_room"
            else:
                scope = "inter_room"
            entry["target_node"] = (observer_id(target_node)
                                    if target_node is not None else None)
            entry["target_room"] = target_room
            entry["link_scope"] = scope
        for link in list(self._link_signals):
            if link not in link_rooms:
                self._link_signals.pop(link, None)

    async def _refresh_matter_tables(self, client, nodes,
                                     deadline: float) -> dict:
        """Pull fresh NeighborTable/RouteTable values into the Matter cache.

        Returns per-poll counters for diagnostics. Nodes are refreshed
        round-robin, at most once per ``MATTER_NODE_REFRESH_MIN_INTERVAL``,
        at most ``MATTER_REFRESH_PER_POLL`` nodes per poll, and only while
        the shared ``deadline`` (``time.monotonic()``) still has budget.
        All refresh paths are read in a single ``refresh_attribute`` command
        per node (the client accepts a path list), so Thread traffic stays
        bounded regardless of network size or scan interval. Each node read
        is isolated: a single failing node never aborts the cycle, and the
        node's cache entry is still marked attempted so a dead node is not
        hammered every poll.
        """
        stats = {"table_refreshes": 0, "table_refresh_failures": 0, "nodes_refreshed": 0}
        refresh = getattr(client, "refresh_attribute", None)
        if refresh is None:
            return stats
        info = getattr(client, "server_info", None)
        schema = getattr(info, "schema_version", None)
        if schema is not None and schema < 9:
            # read_attribute requires api schema 9; older servers stay
            # cache-only rather than failing every node every minute.
            return stats
        interval, per_poll = self._refresh_profile()
        now = time.monotonic()
        due = []
        for node in nodes:
            node_id = getattr(node, "node_id", None)
            if node_id is None or not getattr(node, "available", False):
                continue
            last = self._matter_refresh_at.get(node_id)
            if last is None or now - last >= interval:
                due.append((last if last is not None else 0.0, node_id))
        due.sort()
        for _, node_id in due[:per_poll]:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                # Budget exhausted: leave the node unmarked so it stays due
                # and is picked up first on a later poll.
                break
            stats["nodes_refreshed"] += 1
            stats["table_refreshes"] += len(REFRESH_PATHS)
            try:
                # One command covers every refresh path; the client's
                # read_attribute accepts a list of attribute paths.
                await asyncio.wait_for(
                    refresh(node_id, list(REFRESH_PATHS)),
                    timeout=min(MATTER_REFRESH_TIMEOUT, remaining))
            except Exception:
                stats["table_refresh_failures"] += len(REFRESH_PATHS)
                _LOGGER.debug("diagnostics refresh failed for node %s", node_id,
                              exc_info=True)
            # Mark attempted either way so a dead node is not hammered every poll.
            self._matter_refresh_at[node_id] = now
        return stats

    def _refresh_profile(self) -> tuple[float, int]:
        """(min interval seconds, nodes per poll) for diagnostics refreshes.

        Faster while any capture session is running so link coverage can
        accumulate inside the session window; conservative otherwise.
        """
        if self._capture_sessions:
            return MATTER_NODE_REFRESH_CAPTURE_INTERVAL, MATTER_REFRESH_PER_POLL_CAPTURE
        return MATTER_NODE_REFRESH_MIN_INTERVAL, MATTER_REFRESH_PER_POLL

    @staticmethod
    def _matter_network_summary(snapshots) -> dict:
        """First non-null scalar diagnostics attribute per key, plus coverage."""
        summary: dict = {}
        for snap in snapshots:
            for key, value in (snap.network or {}).items():
                if key not in summary and value is not None:
                    summary[key] = value
        summary["nodes_reporting"] = sum(1 for snap in snapshots if snap.network)
        return summary

    @staticmethod
    def _matter_extra_summary(snapshots) -> dict:
        """Per-node General/Wi-Fi diagnostics context, if anything reports."""
        extra = {f"matter-{snap.node_id}": snap.extra_diagnostics
                 for snap in snapshots if snap.extra_diagnostics}
        return extra or {}

    @staticmethod
    def _room_states_summary(data) -> dict:
        """Current room outputs for the diagnostics export."""
        summary = {}
        for room_id, room in (data.get("rooms") or {}).items():
            summary[room_id] = {
                "probability": room.probability,
                "label": room.label,
                "confidence": room.confidence,
                "link_count": room.link_count,
                "data_quality": room.data_quality,
                "top_links": [{"link": link, "weight": weight}
                              for link, weight in getattr(room, "top_links", ())],
            }
        return summary

    @staticmethod
    def _matter_node_activity(snapshots) -> dict:
        """Per-node Thread activity counters (TX/RX totals, error counts).

        These cumulative counters are the liveness signal that actually
        moves with mesh traffic; exported per node so sparse neighbor
        tables can be cross-checked against real on-air activity.
        """
        keys = {"overrun_count", "attach_attempt_count",
                "partition_id_change_count", "parent_change_count",
                "tx_total_count", "tx_unicast_count", "tx_ack_requested_count",
                "tx_acked_count", "tx_retry_count", "tx_err_cca_count",
                "rx_total_count", "rx_unicast_count", "rx_data_count",
                "rx_err_sec_count", "rx_err_fcs_count"}
        activity = {}
        for snap in snapshots:
            counters = {k: v for k, v in (snap.network or {}).items() if k in keys}
            if counters:
                activity[f"matter-{snap.node_id}"] = counters
        return activity

    async def _update_matter(self) -> dict:
        """Read Thread diagnostics from HA's Matter attribute cache.

        Every successfully read neighbor row is a measurement — including
        unchanged values, which are exactly what an empty room produces — so
        each poll feeds the link processors and room models. Value *changes*
        are tracked separately for freshness diagnostics only.
        """
        nodes = self._matter_nodes()
        if nodes is None:
            self._note_poll_link_ids(())
            return self._unavailable("Home Assistant Matter integration is not loaded",
                                     source=MATTER_SOURCE)
        client = self._matter_client()
        refresh_deadline = time.monotonic() + MATTER_REFRESH_BUDGET
        refresh_stats = (await self._refresh_matter_tables(client, nodes, refresh_deadline)
                         if client is not None else {})
        if client is not None:
            await self._refresh_node_identities(client, nodes, refresh_deadline)
        snapshots = self._matter_snapshots(nodes)
        result = self.matter_reader.poll(snapshots, now=dt_util.utcnow())
        if result.nodes_with_neighbor_table:
            self._matter_last_ok_at = time.monotonic()
            last_poll_age = 0.0
        elif self._matter_last_ok_at is not None:
            last_poll_age = round(time.monotonic() - self._matter_last_ok_at, 1)
        else:
            last_poll_age = None
        self._matter_stats = {"nodes": result.nodes_seen, "nodes_available": result.nodes_available,
                              "nodes_with_neighbor_table": result.nodes_with_neighbor_table,
                              "nodes_with_route_table": result.nodes_with_route_table,
                              "routes_seen": result.routes_seen,
                              "changed_links": result.changed_links,
                              "last_poll_age_seconds": last_poll_age,
                              "network": self._matter_network_summary(snapshots),
                              "device_diagnostics": self._matter_extra_summary(snapshots),
                              "node_activity": self._matter_node_activity(snapshots),
                              **refresh_stats}
        if not result.nodes_with_neighbor_table:
            self._note_poll_link_ids(())
            return self._unavailable(
                f"None of {result.nodes_seen} Matter nodes exposes a Thread neighbor table",
                source=MATTER_SOURCE, status="insufficient_thread_diagnostics",
                **self._matter_stats)
        if len(result.observed_link_ids) > MAX_OBSERVED_LINKS:
            # A malfunctioning or hostile node reporting huge tables must not
            # grow link state without bound; refuse the poll honestly.
            self._note_poll_link_ids(())
            return self._unavailable(
                f"Matter nodes report more than {MAX_OBSERVED_LINKS} links",
                source=MATTER_SOURCE, status="insufficient_thread_diagnostics",
                **self._matter_stats)
        poll_states = {}
        stale_ids = set()
        for sample in result.samples:
            state = self.processor.add(sample)
            poll_states[sample.link_id] = state
            if "stale" in state.flags:
                # Same stale-row handling as the feed path: unusable
                # evidence must not keep dead links alive in self.links.
                stale_ids.add(sample.link_id)
            else:
                self.links[state.link_id] = state
        self._note_poll_link_ids(result.observed_link_ids, stale_ids)
        common_mode = self._detect_common_mode_poll(result.samples)
        self._record_link_signals(result.samples)
        self._mark_link_poll_results(
            link for link in result.observed_link_ids if link not in stale_ids)
        if not self.links:
            return self._unavailable(
                "Thread neighbor tables have no measured rows",
                source=MATTER_SOURCE, status="insufficient_thread_diagnostics",
                **self._matter_stats)
        observer_rooms = self._observer_room_map(nodes)
        link_rooms = self._effective_link_rooms(nodes, observer_rooms)
        self._last_link_rooms = dict(link_rooms)
        self._annotate_link_targets(link_rooms,
                                    self.matter_reader.link_ext_addresses,
                                    observer_rooms)
        # Recorded after _annotate_link_targets so target_room/link_scope
        # reflect this poll's resolution, not the previous one.
        self._record_raw_samples(result.samples, link_rooms, poll_states)
        self._refresh_link_endpoints()
        link_extra = self._secondary_room_assignments(link_rooms)
        raw_rooms = self._aggregate_rooms(link_rooms,
                                          self._link_weight_map(link_rooms, link_extra),
                                          link_extra,
                                          link_endpoints=self._link_endpoints)
        rooms = self._apply_room_models(raw_rooms, eligible=bool(result.samples),
                                        common_mode=common_mode)
        if result.samples:
            self.latest_sample = result.samples[-1]
        quality = sum(s.quality for s in self.links.values()) / max(len(self.links), 1)
        return {"source": MATTER_SOURCE, "status": "measured",
                "common_mode": common_mode,
                "sample": result.samples[-1] if result.samples else self.latest_sample,
                "links": dict(self.links), "rooms": rooms, "link_rooms": link_rooms,
                "data_quality": round(quality, 4),
                "diagnostic": (f"{result.changed_links} changed and {result.unchanged_links} "
                               f"unchanged neighbor rows from "
                               f"{result.nodes_with_neighbor_table} Matter nodes"),
                "simulated": False, **self._matter_stats}

    def _matter_observers(self, nodes=None) -> list[dict]:
        """Matter observers with their HA device name and area, for mapping rooms.

        ``nodes`` may reuse the list the current poll already fetched; ``None``
        fetches fresh nodes (used by diagnostics and one-off lookups).
        """
        client = self._matter_client()
        if client is None:
            return []
        try:
            from homeassistant.components.matter.helpers import get_device_id
            from homeassistant.helpers import area_registry as ar
            from homeassistant.helpers import device_registry as dr

            devices, areas = dr.async_get(self.hass), ar.async_get(self.hass)
            server_info = client.server_info
            # Matter devices are owned by the Matter config entry; scoped
            # lookups need its id to resolve unambiguously.
            try:
                entries = self.hass.config_entries.async_loaded_entries(MATTER_DOMAIN)
                matter_entry_id = entries[0].entry_id if entries else None
            except Exception:  # noqa: BLE001 - unscoped lookup still works
                matter_entry_id = None
        except Exception:  # noqa: BLE001 - names are a convenience only
            return []
        if nodes is None:
            try:
                nodes = client.get_nodes()
            except Exception:
                _LOGGER.debug("Matter client get_nodes() failed", exc_info=True)
                return []
        observers = []
        for node in nodes:
            node_id = getattr(node, "node_id", None)
            if node_id is None:
                continue
            name = area = None
            device = None
            try:
                device_id = get_device_id(server_info, node.endpoints[0])
                identifier = (MATTER_DOMAIN, f"deviceid_{device_id}")
                device = None
                # Newer registries scope identifiers per config entry:
                # async_get_device_by_identifier(identifier, config_entry_id).
                lookup = getattr(devices, "async_get_device_by_identifier", None)
                if lookup is not None and matter_entry_id:
                    device = lookup(identifier, matter_entry_id)
                if device is None:
                    devices_for = getattr(devices, "async_get_devices", None)
                    if devices_for is not None:
                        found = devices_for(identifiers={identifier},
                                            config_entry_id=matter_entry_id)
                        device = found[0] if found else None
                    else:
                        device = devices.async_get_device(identifiers={identifier})
                if device:
                    name = device.name_by_user or device.name
                    area_entry = areas.async_get_area(device.area_id) if device.area_id else None
                    area = area_entry.name if area_entry else None
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("device lookup failed for Matter node %s: %s", node_id, err)
            observers.append({
                "observer": observer_id(node_id), "node_id": node_id,
                "device": name, "area": area, "area_id": device.area_id if device else None,
                "available": bool(getattr(node, "available", False)),
                "neighbor_table": isinstance(self._neighbor_table(node), list),
                "route_table": isinstance(self._route_table(node), list),
            })
        return observers

    def _expected_entities(self) -> dict:
        """Entity unique-ids this integration creates, for diagnostics.

        Entity registry names depend on HA's slugification, so this lists
        the stable unique-id suffixes per room instead — enough to verify
        that e.g. the calibration sensor exists at all.
        """
        rooms = [r for r in entity_rooms(self.entry) if r != UNASSIGNED_ROOM]
        per_room = {}
        for room in rooms:
            per_room[room] = {
                "sensors": [f"{self.entry.entry_id}_room_{room}_{kind}"
                            for kind in ("score", "state", "calibration")],
                "buttons": [f"{self.entry.entry_id}_room_{room}_{kind}"
                            for kind in ("capture_baseline", "capture_occupied",
                                         "abort_capture", "reset_model",
                                         "apply_link_weights")],
            }
        return {"data_quality": f"{self.entry.entry_id}_data_quality",
                "rooms": per_room}

    async def async_get_config_entry_diagnostics(self):
        data = self.data or {}
        interval, per_poll = self._refresh_profile()
        context = data.get("context") or self._room_context()
        return {
            "source": entry_value(self.entry, CONF_SOURCE, MATTER_SOURCE),
            "coordinator_status": data.get("status", "not_ready"),
            "diagnostic": data.get("diagnostic"),
            "data_quality": data.get("data_quality", 0.0),
            "sample_count": sum(s.sample_count for s in data.get("links", {}).values()),
            "link_room_mapping": data.get("link_rooms", {}),
            # Measured per-link RF metrics (last/average RSSI, LQI, error
            # rates, route cost, poll freshness) — real diagnostics values,
            # never synthesized.
            "link_signals": self._link_signals_summary(),
            "signal_values_included": True,
            "context": context,
            # Per-room usable context-entity counts; a room at 0 has no
            # area-mapped entities feeding offline ground truth.
            "context_entities": self._context_entity_counts(context),
            # Set only on the poll where the common-mode detector fired.
            "common_mode": data.get("common_mode"),
            "room_links": data.get("room_links") or self._room_link_stats(),
            # Current per-room output: score, label and the links that drove
            # it — the traceability layer between raw diagnostics and the
            # user-visible occupancy state.
            "room_states": self._room_states_summary(data),
            "feed_configured": bool(self._diagnostics_url()),
            # Effective option values per poll, so a diagnostics export can
            # be tied back to the exact configuration that produced it.
            "options": {
                "occupied_threshold": self._occupied_threshold(),
                "auto_threshold": self._auto_threshold(),
                "scan_interval": self._scan_interval(self.entry),
                "auto_baseline": self._auto_baseline(),
                "adaptive_baseline": self._adaptive_baseline(),
                "away_entity": entry_value(self.entry, CONF_AWAY_ENTITY, "") or "",
                "away_mode": {"manual": self._away_manual,
                              "entity": self._away_entity,
                              "effective": self._away_mode},
                # Self-calibration configuration and debug recording flag,
                # so an export shows whether automatic labels can run at all.
                "calibration_sources": entry_value(
                    self.entry, CONF_CALIBRATION_SOURCES, {}),
                "record_raw": bool(entry_value(self.entry, CONF_RECORD_RAW, False)),
            },
            "room_models": self.room_model_states(),
            # Plain-language calibration view: status, instruction and last
            # session outcome per room, ready to render on a dashboard card.
            "capture_status": {rid: capture_status(m)
                               for rid, m in self.room_model_states().items()},
            "model_version": MODEL_VERSION,
            # Timing transparency: how long the last coordinator cycle took
            # versus the configured interval, and the effective per-node
            # diagnostics refresh cadence.
            "poll": {
                "last_duration_seconds": data.get("poll_seconds"),
                "scan_interval_seconds": self._scan_interval(self.entry),
                "node_refresh_min_interval_seconds": interval,
                "node_refresh_per_poll": per_poll,
                "capture_sessions_active": len(self._capture_sessions),
            },
            # Entities this integration creates per room, so a missing card
            # can be told apart from a missing entity.
            "entities": self._expected_entities(),
            # Matter source only: which nodes can be mapped to rooms, the
            # network summary, and per-link change vs. poll freshness.
            "matter": ({**self._matter_stats,
                        "observers": self._matter_observers(),
                        "link_freshness": self.matter_reader.link_freshness(dt_util.utcnow())}
                       if self._is_matter()
                       else None),
        }
