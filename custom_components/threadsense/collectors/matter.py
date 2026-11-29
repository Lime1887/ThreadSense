"""Thread neighbor diagnostics read from Home Assistant's Matter integration.

Matter nodes on Thread may implement the Thread Network Diagnostics cluster
(0x0035) on endpoint 0, whose ``NeighborTable`` attribute (0x0007) lists each
direct neighbor with ``AverageRssi``/``LastRssi``/``LQI``/``Age`` and frame
counters. Home Assistant's Matter integration already keeps every node's
attributes cached from the Matter Server's subscription, so ThreadSense
reads that cache. The cache is passive, though: nothing subscribes to the
Thread Network Diagnostics cluster, so the coordinator issues a small number
of bounded on-demand ``refresh_attribute`` reads per poll to keep the
snapshot live instead of letting it age out.

The cluster is optional. Nodes that do not implement it, or report rows
without measured values, contribute nothing. Nothing is synthesized.

This module stays independent of Home Assistant: the coordinator turns
Matter client nodes into :class:`MatterNodeSnapshot` objects.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import logging
from typing import Any, Iterable

from ..core.samples import SignalSample
from ..core.thread_diagnostics import parse_neighbor_table

_LOGGER = logging.getLogger(__name__)

MATTER_SOURCE_ID = "matter_thread_diagnostics"
THREAD_NETWORK_DIAGNOSTICS_CLUSTER = 0x0035
NEIGHBOR_TABLE_ATTRIBUTE = 0x0007
NEIGHBOR_TABLE_PATH = f"0/{THREAD_NETWORK_DIAGNOSTICS_CLUSTER}/{NEIGHBOR_TABLE_ATTRIBUTE}"
# A link whose neighbor row has not changed for this long is no longer
# treated as observed, so it ages out of the room aggregates.
DEFAULT_STALE_AFTER_SECONDS = 600.0

# NeighborTableStruct field tags (Matter Thread Network Diagnostics cluster)
# mapped onto the field names ``parse_neighbor_table`` reads.
_FIELD_NAMES = {
    0: "ExtAddress",
    1: "Age",
    3: "LinkFrameCounter",
    4: "MleFrameCounter",
    5: "LQI",
    6: "AverageRssi",
    7: "LastRssi",
    8: "FrameErrorRate",
}
# The same fields as named by the CHIP SDK's Python cluster objects.
_CAMEL_TAGS = {
    "extAddress": 0,
    "age": 1,
    "linkFrameCounter": 3,
    "mleFrameCounter": 4,
    "lqi": 5,
    "averageRssi": 6,
    "lastRssi": 7,
    "frameErrorRate": 8,
}
# Numeric fields checked against the ranges ``SignalSample`` accepts, so one
# malformed row degrades to "missing" instead of raising. OpenThread reports
# an unknown RSSI as 127, which falls outside the plausible radio range.
_VALUE_RANGES = {6: (-150, 20), 7: (-150, 20), 5: (0, 255)}


def observer_id(node_id: int) -> str:
    """Observer id used in link ids and room mappings, e.g. ``matter-5``."""
    return f"matter-{node_id}"


def _tag(key: Any) -> int | None:
    if isinstance(key, bool):
        return None
    if isinstance(key, int):
        return key
    if isinstance(key, str):
        if key.isdigit():
            return int(key)
        return _CAMEL_TAGS.get(key)
    return None


def neighbor_rows(value: Any) -> list[dict[str, Any]] | None:
    """Map a raw ``NeighborTable`` value onto parser rows.

    Returns ``None`` when the attribute is absent or not a list, meaning the
    node does not expose neighbor diagnostics. Struct keys may be numeric
    field tags (as cached by the Matter Server, as strings or ints) or CHIP
    SDK attribute names.
    """
    if not isinstance(value, list):
        return None
    rows: list[dict[str, Any]] = []
    for entry in value:
        if not isinstance(entry, dict):
            continue
        row: dict[str, Any] = {}
        for key, raw in entry.items():
            tag = _tag(key)
            if tag not in _FIELD_NAMES:
                continue
            if tag in _VALUE_RANGES:
                low, high = _VALUE_RANGES[tag]
                if not (isinstance(raw, (int, float)) and not isinstance(raw, bool)
                        and low <= raw <= high):
                    raw = None
            row[_FIELD_NAMES[tag]] = raw
        rows.append(row)
    return rows


@dataclass(frozen=True)
class MatterNodeSnapshot:
    """The parts of a Matter client node ThreadSense needs."""

    node_id: int
    available: bool
    neighbor_table: Any = None


@dataclass
class MatterPollResult:
    """One poll of the Matter attribute cache."""

    samples: list[SignalSample] = field(default_factory=list)
    observed_link_ids: set[str] = field(default_factory=set)
    nodes_seen: int = 0
    nodes_available: int = 0
    nodes_with_neighbor_table: int = 0
    unchanged_links: int = 0


def _fingerprint(sample: SignalSample) -> tuple:
    meta = sample.metadata
    return (sample.rssi_dbm, sample.lqi, meta.get("average_rssi_dbm"), meta.get("age_seconds"),
            meta.get("link_frame_counter"), meta.get("mle_frame_counter"))


class MatterNeighborReader:
    """Turn cached neighbor tables into samples, only when a row changed.

    The cache holds the last reported value, so re-reading it every poll
    would replay one measurement as many identical samples and make the
    link baseline look falsely stable. A row becomes a new sample only when
    its RSSI, LQI, age or frame counters differ from the previous poll.
    Unchanged rows still count as observed until ``stale_after`` seconds
    pass without a change.
    """

    def __init__(self, stale_after: float = DEFAULT_STALE_AFTER_SECONDS) -> None:
        self.stale_after = stale_after
        self._fingerprints: dict[str, tuple] = {}
        self._last_change: dict[str, datetime] = {}
        self.updates: dict[str, int] = {}

    def poll(self, nodes: Iterable[MatterNodeSnapshot], *, now: datetime) -> MatterPollResult:
        result = MatterPollResult()
        seen: set[str] = set()
        for node in nodes:
            result.nodes_seen += 1
            if not node.available:
                # An offline node's cached table is frozen; never replay it.
                continue
            result.nodes_available += 1
            rows = neighbor_rows(node.neighbor_table)
            if rows is None:
                continue
            result.nodes_with_neighbor_table += 1
            try:
                samples = parse_neighbor_table(observer_id(node.node_id), rows,
                                               timestamp=now, source_id=MATTER_SOURCE_ID)
            except (TypeError, ValueError):
                # One malformed table must not stop sensing for every node.
                _LOGGER.debug("skipping malformed neighbor table from node %s", node.node_id)
                continue
            for sample in samples:
                link = sample.link_id
                if link in seen:
                    # A table listing the same neighbor twice would otherwise
                    # alternate fingerprints and look "changed" every poll.
                    continue
                seen.add(link)
                fingerprint = _fingerprint(sample)
                if self._fingerprints.get(link) != fingerprint:
                    self._fingerprints[link] = fingerprint
                    self._last_change[link] = now
                    self.updates[link] = self.updates.get(link, 0) + 1
                    result.samples.append(sample)
                else:
                    result.unchanged_links += 1
                if (now - self._last_change[link]).total_seconds() <= self.stale_after:
                    result.observed_link_ids.add(link)
        for link in list(self._fingerprints):
            if link not in seen:
                self._fingerprints.pop(link, None)
                self._last_change.pop(link, None)
                self.updates.pop(link, None)
        return result

    def link_freshness(self, now: datetime) -> dict[str, dict[str, float | int]]:
        """Per-link seconds since last change and update count (diagnostics)."""
        return {link: {"seconds_since_change": round((now - when).total_seconds(), 1),
                       "updates": self.updates.get(link, 0)}
                for link, when in self._last_change.items()}
