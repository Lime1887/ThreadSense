"""Normalize existing Thread neighbor diagnostics without inventing RF samples.

This parser consumes records from an existing Thread/Matter diagnostics source.
It does not connect to OTBR or the Home Assistant Matter Server itself; that
transport must be capability-checked separately for each supported stack.
"""
from __future__ import annotations

from datetime import datetime
import math
from typing import Any, Iterable

from .samples import SignalSample


def parse_neighbor_table(
    observer_id: str,
    rows: Iterable[dict[str, Any]],
    *,
    timestamp: datetime,
    source_id: str = "thread_network_diagnostics",
) -> list[SignalSample]:
    """Convert documented Thread neighbor entries into one sample per direct link.

    Matter Thread Network Diagnostics field spellings are used as input keys.
    Rows without an actual RSSI are skipped; LQI alone is retained if supplied.
    Device addresses are reduced to a stable opaque link token in the returned
    sample ID. Callers should avoid logging raw diagnostic rows.
    """
    if timestamp.tzinfo is None:
        raise ValueError("timestamp must be timezone-aware")
    samples: list[SignalSample] = []
    for row in rows:
        neighbor = row.get("ExtAddress")
        if neighbor is None:
            continue
        average = _bounded(row.get("AverageRssi"), -150.0, 20.0)
        latest = _bounded(row.get("LastRssi"), -150.0, 20.0)
        lqi = _bounded(row.get("LQI"), 0.0, 255.0)
        measured_rssi = latest if latest is not None else average
        if measured_rssi is None and lqi is None:
            continue
        flags = ["thread_diagnostic"]
        age = _number(row.get("Age"))
        if age is not None and age > 120:
            flags.append("stale")
        link_id = f"{observer_id}:{_opaque_neighbor(neighbor)}"
        metadata = {
            "measurement": "neighbor_link_diagnostic",
            "average_rssi_dbm": average,
            "last_rssi_dbm": latest,
            "age_seconds": age,
            "rloc16": _bounded(row.get("Rloc16"), 0.0, 65535.0),
            "frame_error_rate": _number(row.get("FrameErrorRate")),
            "message_error_rate": _number(row.get("MessageErrorRate")),
            "link_frame_counter": _counter(row.get("LinkFrameCounter")),
            "mle_frame_counter": _counter(row.get("MleFrameCounter")),
            "link_quality_in": _number(row.get("LinkQualityIn")),
            "link_quality_out": _number(row.get("LinkQualityOut")),
            "path_cost": _number(row.get("PathCost")),
            "rx_on_when_idle": _bool(row.get("RxOnWhenIdle")),
            "full_thread_device": _bool(row.get("FullThreadDevice")),
            "full_network_data": _bool(row.get("FullNetworkData")),
            "is_child": _bool(row.get("IsChild")),
        }
        samples.append(SignalSample(
            source_id=source_id,
            link_id=link_id,
            timestamp=timestamp,
            rssi_dbm=measured_rssi,
            lqi=lqi,
            quality_flags=tuple(flags),
            metadata=metadata,
        ))
    return samples


def diagnostic_capability_summary(nodes: Iterable[dict[str, Any]]) -> dict[str, int | bool]:
    """Summarize observed diagnostic coverage, without claiming sensing readiness.

    Whether a given network can detect motion depends on cadence, topology,
    location sensitivity and field evaluation. A raw node/link count is not a
    valid readiness decision.
    """
    supported_nodes = 0
    links = 0
    for node in nodes:
        neighbors = node.get("NeighborTable")
        if isinstance(neighbors, list):
            supported_nodes += 1
            links += sum(
                1 for item in neighbors
                if isinstance(item, dict)
                and (_bounded(item.get("LastRssi"), -150.0, 20.0) is not None
                     or _bounded(item.get("AverageRssi"), -150.0, 20.0) is not None)
            )
    return {
        "nodes_with_neighbor_diagnostics": supported_nodes,
        "measured_direct_links": links,
        "has_any_measured_diagnostics": links > 0,
    }


def _bool(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        if isinstance(value, (int, float)):
            number = float(value)
        elif isinstance(value, str):
            number = float(value.strip())
        else:
            return None
    except (TypeError, ValueError, OverflowError):
        return None
    # json.loads accepts NaN/Infinity literals; they are not measurements.
    return number if math.isfinite(number) else None


def _counter(value: Any) -> int | None:
    """Frame/MLE counter as a non-negative uint32, or ``None`` when malformed.

    These values only feed diagnostics deltas; a NaN/Infinity or fractional
    report must degrade to missing instead of breaking the poll later.
    """
    number = _number(value)
    if (number is None or not number.is_integer()
            or not 0 <= number <= 0xFFFFFFFF):
        return None
    return int(number)


def _bounded(value: Any, low: float, high: float) -> float | None:
    """``_number`` restricted to the range ``SignalSample`` accepts.

    OpenThread reports an unknown RSSI as 127 and LQI scaling differs across
    implementations, so an out-of-range value is missing data, not an error:
    it degrades to ``None`` instead of aborting the whole neighbor table.
    """
    number = _number(value)
    if number is None or not low <= number <= high:
        return None
    return number


def neighbor_token(value: Any) -> str:
    """Stable non-literal address token to keep MAC/EUI out of derived IDs."""
    import hashlib

    # Addresses are short; cap the hashed input so an oversized feed value
    # cannot burn CPU on a megabyte-scale digest per row.
    return hashlib.sha256(str(value)[:256].encode("utf-8")).hexdigest()[:12]


def _opaque_neighbor(value: Any) -> str:
    return neighbor_token(value)
