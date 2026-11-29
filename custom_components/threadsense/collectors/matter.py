"""Thread neighbor diagnostics read from Home Assistant's Matter integration.

Matter nodes on Thread may implement the Thread Network Diagnostics cluster
(0x0035) on endpoint 0. Its ``NeighborTable`` attribute (0x0007) lists each
direct neighbor with ``AverageRssi``/``LastRssi``/``LQI``/``Age`` and frame
counters, ``RouteTable`` (0x0008) adds per-destination ``PathCost``/``LQIIn``/
``LQIOut`` where supported, and the cluster's scalar attributes (``Channel``,
``RoutingRole``, ``NetworkName``, ``PanId``, ``ExtendedPanId``,
``MeshLocalPrefix``, ``OverrunCount``) describe the network itself.
Home Assistant's Matter integration already keeps every node's attributes
cached from the Matter Server's subscription, so ThreadSense reads that
cache. The cache is passive, though: nothing subscribes to the Thread
Network Diagnostics cluster, so the coordinator issues a small number of
bounded on-demand ``refresh_attribute`` reads per poll to keep the snapshot
live instead of letting it age out.

Every row present in a successfully read table is a measurement of the
last-reported link state, whether or not its value changed since the
previous poll — an unchanged reading from a quiet room is still valid data.
The reader therefore emits a sample for every observed row on every poll and
tracks value changes separately, purely for diagnostics freshness reporting.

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
ROUTE_TABLE_ATTRIBUTE = 0x0008
NEIGHBOR_TABLE_PATH = f"0/{THREAD_NETWORK_DIAGNOSTICS_CLUSTER}/{NEIGHBOR_TABLE_ATTRIBUTE}"
ROUTE_TABLE_PATH = f"0/{THREAD_NETWORK_DIAGNOSTICS_CLUSTER}/{ROUTE_TABLE_ATTRIBUTE}"
# Scalar attributes of the diagnostics cluster (endpoint 0). Packet counters
# behind optional features are not read: they are not uniformly implemented.
CLUSTER_ATTRIBUTE_IDS = {
    "channel": 0x0000,
    "routing_role": 0x0001,
    "network_name": 0x0002,
    "pan_id": 0x0003,
    "extended_pan_id": 0x0004,
    "mesh_local_prefix": 0x0005,
    "overrun_count": 0x0006,
}


def cluster_attribute_path(attribute_id: int) -> str:
    """Attribute path for a diagnostics-cluster scalar, e.g. ``0/53/0``."""
    return f"0/{THREAD_NETWORK_DIAGNOSTICS_CLUSTER}/{attribute_id}"


# NeighborTableStruct field tags (Matter Thread Network Diagnostics cluster)
# mapped onto the field names ``parse_neighbor_table`` reads.
_FIELD_NAMES = {
    0: "ExtAddress",
    1: "Age",
    2: "Rloc16",
    3: "LinkFrameCounter",
    4: "MleFrameCounter",
    5: "LQI",
    6: "AverageRssi",
    7: "LastRssi",
    8: "FrameErrorRate",
    9: "MessageErrorRate",
    10: "RxOnWhenIdle",
    11: "FullThreadDevice",
    12: "FullNetworkData",
    13: "IsChild",
}
# The same fields as named by the CHIP SDK's Python cluster objects.
_CAMEL_TAGS = {
    "extAddress": 0,
    "age": 1,
    "rloc16": 2,
    "linkFrameCounter": 3,
    "mleFrameCounter": 4,
    "lqi": 5,
    "averageRssi": 6,
    "lastRssi": 7,
    "frameErrorRate": 8,
    "messageErrorRate": 9,
    "rxOnWhenIdle": 10,
    "fullThreadDevice": 11,
    "fullNetworkData": 12,
    "isChild": 13,
}
# RouteTableStruct field tags mapped onto parser-friendly names.
_ROUTE_FIELD_NAMES = {
    0: "ExtAddress",
    1: "Rloc16",
    2: "RouterId",
    3: "NextHop",
    4: "PathCost",
    5: "LQIIn",
    6: "LQIOut",
    7: "Age",
    8: "LinkEstablished",
}
_ROUTE_CAMEL_TAGS = {
    "extAddress": 0,
    "rloc16": 1,
    "routerId": 2,
    "nextHop": 3,
    "pathCost": 4,
    "lqiIn": 5,
    "lqiOut": 6,
    "age": 7,
    "linkEstablished": 8,
}
# Numeric fields checked against the ranges ``SignalSample`` accepts, so one
# malformed row degrades to "missing" instead of raising. OpenThread reports
# an unknown RSSI as 127, which falls outside the plausible radio range.
_VALUE_RANGES = {5: (0, 255), 6: (-150, 20), 7: (-150, 20)}


def observer_id(node_id: int) -> str:
    """Observer id used in link ids and room mappings, e.g. ``matter-5``."""
    return f"matter-{node_id}"


def _tag(key: Any, camel: dict[str, int]) -> int | None:
    if isinstance(key, bool):
        return None
    if isinstance(key, int):
        return key
    if isinstance(key, str):
        if key.isdigit():
            return int(key)
        return camel.get(key)
    return None


def _struct_rows(value: Any, field_names: dict[int, str],
                 camel: dict[str, int], ranges: dict[int, tuple[float, float]]) -> list[dict[str, Any]] | None:
    """Map a raw struct-list attribute value onto named-field rows.

    Returns ``None`` when the attribute is absent or not a list, meaning the
    node does not expose that table. Struct keys may be numeric field tags
    (as cached by the Matter Server, as strings or ints) or CHIP SDK
    attribute names.
    """
    if not isinstance(value, list):
        return None
    rows: list[dict[str, Any]] = []
    for entry in value:
        if not isinstance(entry, dict):
            continue
        row: dict[str, Any] = {}
        for key, raw in entry.items():
            tag = _tag(key, camel)
            if tag not in field_names:
                continue
            if tag in ranges:
                low, high = ranges[tag]
                if not (isinstance(raw, (int, float)) and not isinstance(raw, bool)
                        and low <= raw <= high):
                    raw = None
            row[field_names[tag]] = raw
        rows.append(row)
    return rows


def neighbor_rows(value: Any) -> list[dict[str, Any]] | None:
    """Map a raw ``NeighborTable`` value onto parser rows (see module docstring)."""
    return _struct_rows(value, _FIELD_NAMES, _CAMEL_TAGS, _VALUE_RANGES)


def route_rows(value: Any) -> list[dict[str, Any]] | None:
    """Map a raw ``RouteTable`` value onto named-field rows.

    Route entries describe mesh forwarding state toward a destination, not a
    direct RF measurement; they enrich neighbor rows with ``PathCost`` and
    directional LQI where the node reports both tables.
    """
    return _struct_rows(value, _ROUTE_FIELD_NAMES, _ROUTE_CAMEL_TAGS, {})


def _ext_key(value: Any) -> Any:
    """Normalize an extended address for cross-table matching.

    Neighbor and route rows may spell the same address as int, decimal or
    hex string; compare by integer value where possible, else by text.
    """
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, int):
        return value
    text = str(value).strip()
    for base in (0, 10, 16):
        try:
            return int(text, base)
        except ValueError:
            continue
    return text.lower()


def merge_route_metrics(rows: list[dict[str, Any]],
                        routes: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Attach route-table metrics to neighbor rows with the same ExtAddress.

    Only fills metrics the neighbor row does not already carry, so direct
    neighbor measurements always win over forwarded-route estimates.
    """
    if not routes:
        return rows
    by_ext = {_ext_key(r.get("ExtAddress")): r for r in routes if r.get("ExtAddress") is not None}
    if not by_ext:
        return rows
    mapping = {"PathCost": "PathCost", "LQIIn": "LinkQualityIn", "LQIOut": "LinkQualityOut"}
    for row in rows:
        route = by_ext.get(_ext_key(row.get("ExtAddress")))
        if route is None:
            continue
        for src, dst in mapping.items():
            if row.get(dst) is None and route.get(src) is not None:
                row[dst] = route[src]
    return rows


@dataclass(frozen=True)
class MatterNodeSnapshot:
    """The parts of a Matter client node ThreadSense needs."""

    node_id: int
    available: bool
    neighbor_table: Any = None
    route_table: Any = None
    network: dict[str, Any] | None = None


@dataclass
class MatterPollResult:
    """One poll of the Matter attribute cache."""

    samples: list[SignalSample] = field(default_factory=list)
    observed_link_ids: set[str] = field(default_factory=set)
    nodes_seen: int = 0
    nodes_available: int = 0
    nodes_with_neighbor_table: int = 0
    nodes_with_route_table: int = 0
    routes_seen: int = 0
    changed_links: int = 0
    unchanged_links: int = 0


def _fingerprint(sample: SignalSample) -> tuple:
    meta = sample.metadata
    return (sample.rssi_dbm, sample.lqi, meta.get("average_rssi_dbm"), meta.get("age_seconds"),
            meta.get("link_frame_counter"), meta.get("mle_frame_counter"),
            meta.get("frame_error_rate"), meta.get("message_error_rate"),
            meta.get("path_cost"))


class MatterNeighborReader:
    """Turn cached neighbor tables into one sample per observed link per poll.

    Every row present in a successfully read table is a real measurement of
    the last-reported link state — including unchanged values from a quiet
    (empty) room — so each poll emits a sample for every observed row.
    Fingerprints are still tracked, but only to report *when a value last
    changed* for diagnostics; they no longer gate sampling. A link counts as
    observed for exactly the polls in which its row is present on an
    available node.
    """

    def __init__(self) -> None:
        self._fingerprints: dict[str, tuple] = {}
        self._last_change: dict[str, datetime] = {}
        self._last_seen: dict[str, datetime] = {}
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
            routes = route_rows(node.route_table)
            if routes:
                result.nodes_with_route_table += 1
                result.routes_seen += len(routes)
                rows = merge_route_metrics(rows, routes)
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
                    # double-count the link in baselines and room aggregates.
                    continue
                seen.add(link)
                self._last_seen[link] = now
                fingerprint = _fingerprint(sample)
                if self._fingerprints.get(link) != fingerprint:
                    self._fingerprints[link] = fingerprint
                    self._last_change[link] = now
                    self.updates[link] = self.updates.get(link, 0) + 1
                    result.changed_links += 1
                else:
                    result.unchanged_links += 1
                result.samples.append(sample)
                result.observed_link_ids.add(link)
        for link in list(self._fingerprints):
            if link not in seen:
                self._fingerprints.pop(link, None)
                self._last_change.pop(link, None)
                self._last_seen.pop(link, None)
                self.updates.pop(link, None)
        return result

    def link_freshness(self, now: datetime) -> dict[str, dict[str, float | int]]:
        """Per-link change/seen ages and update counts (diagnostics).

        ``seconds_since_change`` grows while a link reports the same values;
        ``seconds_since_seen`` resets on every poll that still lists the row,
        so a long unchanged-but-polled link stays distinguishable from a link
        whose source went quiet.
        """
        freshness: dict[str, dict[str, float | int]] = {}
        for link, when in self._last_change.items():
            entry: dict[str, float | int] = {
                "seconds_since_change": round((now - when).total_seconds(), 1),
                "updates": self.updates.get(link, 0),
            }
            seen_at = self._last_seen.get(link)
            if seen_at is not None:
                entry["seconds_since_seen"] = round((now - seen_at).total_seconds(), 1)
            freshness[link] = entry
        return freshness
