"""Parser for externally supplied Thread neighbor-diagnostics feeds.

The feed contract is deliberately small and transport-agnostic: any JSON
endpoint that exposes the existing Thread/Matter neighbor table fields can
feed ThreadSense. The integration never invents measurements; rows without
real RSSI/LQI values are skipped by ``parse_neighbor_table``.

Accepted payload shapes::

    [ {"ObserverId": "node-1", "NeighborTable": [ {...}, ... ]}, ... ]
    {"nodes": [ ...same... ]}
    {"NeighborTable": [ ... ]}          # single observer, id "observer"

Per node the observer id is read from ``ObserverId``, ``observer_id``,
``id`` or ``name`` (fallback ``observer``). Neighbor rows are read from
``NeighborTable`` or ``neighbors``.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Iterable

from ..core.thread_diagnostics import parse_neighbor_table
from ..core.samples import SignalSample

FEED_SOURCE_ID = "thread_neighbor_feed"
# Hard bound on neighbor rows parsed from one payload. The coordinator
# rejects feeds with more than MAX_FEED_LINKS *links*, but rows are parsed
# before that check; without a row cap a 1 MiB payload of tiny rows could
# still allocate tens of thousands of samples per poll.
MAX_FEED_ROWS = 4096


def iter_feed_nodes(payload: Any) -> Iterable[dict[str, Any]]:
    """Yield node dicts from a supported feed payload shape."""
    if isinstance(payload, list):
        nodes = payload
    elif isinstance(payload, dict):
        nodes = payload.get("nodes")
        if nodes is None and ("NeighborTable" in payload or "neighbors" in payload):
            nodes = [payload]
        nodes = nodes or []
    else:
        nodes = []
    for node in nodes:
        if isinstance(node, dict):
            yield node


def feed_observer_id(node: dict[str, Any]) -> str:
    for key in ("ObserverId", "observer_id", "id", "name", "Observer"):
        value = node.get(key)
        if value:
            # The id becomes part of every link_id this node produces; cap it
            # so a hostile or broken feed cannot inflate link keys unboundedly.
            return str(value)[:128]
    return "observer"


def feed_neighbor_rows(node: dict[str, Any]) -> list[dict[str, Any]]:
    rows = node.get("NeighborTable") or node.get("neighbors") or []
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, dict)]


def parse_feed_payload(payload: Any, *, timestamp: datetime | None = None) -> list[SignalSample]:
    """Convert a feed payload into normalized samples; empty when nothing measured.

    A neighbor listed twice (duplicate row or repeated node entry) yields one
    sample, matching the Matter collector: replaying the same link twice would
    double-count it in the per-link baseline and history.
    """
    when = timestamp or datetime.now(timezone.utc)
    samples: list[SignalSample] = []
    seen: set[str] = set()
    row_budget = MAX_FEED_ROWS
    for node in iter_feed_nodes(payload):
        rows = feed_neighbor_rows(node)
        if len(rows) > row_budget:
            raise ValueError("feed exceeds the neighbor-row limit")
        row_budget -= len(rows)
        for sample in parse_neighbor_table(
            feed_observer_id(node),
            rows,
            timestamp=when,
            source_id=FEED_SOURCE_ID,
        ):
            if sample.link_id in seen:
                continue
            seen.add(sample.link_id)
            samples.append(sample)
    return samples
