"""Normalize Thread neighbor diagnostics without manufacturing measurements."""
from __future__ import annotations

from datetime import datetime
from hashlib import sha256
from math import isfinite
from typing import Any, Iterable

from .samples import SignalSample

_RSSI_RANGE = (-150.0, 20.0)


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    return number if isfinite(number) else None


def _bounded(value: Any, low: float, high: float) -> float | None:
    number = _number(value)
    return number if number is not None and low <= number <= high else None


def _counter(value: Any) -> int | None:
    number = _bounded(value, 0, 0xFFFFFFFF)
    return int(number) if number is not None and number.is_integer() else None


def _bool(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def neighbor_token(value: Any) -> str:
    """Preserve existing derived IDs for supported address inputs."""
    return sha256(str(value)[:256].encode("utf-8", errors="surrogatepass")).hexdigest()[:12]


def _opaque_neighbor(value: Any) -> str:
    return neighbor_token(value)


def _neighbors(rows: Iterable[dict[str, Any]]) -> dict[str, tuple]:
    seen: dict[str, tuple] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        address = row.get("ExtAddress")
        if not isinstance(address, (str, bytes, int)) or isinstance(address, bool):
            continue
        if isinstance(address, (str, bytes)) and (not address.strip() or len(address) > 256):
            continue
        if isinstance(address, int) and not 0 <= address <= 0xFFFFFFFFFFFFFFFF:
            continue
        avg = _bounded(row.get("AverageRssi"), *_RSSI_RANGE)
        last = _bounded(row.get("LastRssi"), *_RSSI_RANGE)
        lqi = _bounded(row.get("LQI"), 0, 255)
        age = _bounded(row.get("Age"), 0, float("inf"))
        # Exactly 0.0 dBm is a firmware sentinel for "no measurement", not a
        # real RSSI: no Thread hop measures 0 dBm, and accepting it fabricates
        # a saturated positive deviation against any realistic baseline.
        if last == 0.0:
            last = None
        if avg == 0.0:
            avg = None
        if last is None and avg is None and lqi is None:
            continue
        # Fresh rows precede unknown age and stale rows; RSSI breaks ties.
        age_class = 1 if age is None else 0 if age <= 120 else 2
        rank = (age_class, last is None and avg is None, age if age is not None else float("inf"), last is None)
        token = neighbor_token(address)
        old = seen.get(token)
        if old is None or rank < old[0]:
            seen[token] = (rank, row, avg, last, lqi, age)
    return seen


def parse_neighbor_table(observer_id: str, rows: Iterable[dict[str, Any]], *, timestamp: datetime,
                         source_id: str = "thread_network_diagnostics") -> list[SignalSample]:
    """Return at most one observation per directed link and poll."""
    if timestamp.utcoffset() is None:
        raise ValueError("timestamp must be timezone-aware")
    result = []
    for token, (_, row, avg, last, lqi, age) in _neighbors(rows).items():
        flags = ["thread_diagnostic"]
        if age is not None and age > 120:
            flags.append("stale")
        if _number(row.get("LastRssi")) == 0.0 or _number(row.get("AverageRssi")) == 0.0:
            flags.append("rssi_sentinel_dropped")
        metadata = {"measurement": "neighbor_link_diagnostic", "average_rssi_dbm": avg,
                    "last_rssi_dbm": last, "age_seconds": age,
                    "rloc16": _bounded(row.get("Rloc16"), 0, 65535),
                    "frame_error_rate": _bounded(row.get("FrameErrorRate"), 0, 100),
                    "message_error_rate": _bounded(row.get("MessageErrorRate"), 0, 100),
                    "link_frame_counter": _counter(row.get("LinkFrameCounter")),
                    "mle_frame_counter": _counter(row.get("MleFrameCounter")),
                    "link_quality_in": _number(row.get("LinkQualityIn")),
                    "link_quality_out": _number(row.get("LinkQualityOut")),
                    "path_cost": _number(row.get("PathCost")),
                    "rx_on_when_idle": _bool(row.get("RxOnWhenIdle")),
                    "full_thread_device": _bool(row.get("FullThreadDevice")),
                    "full_network_data": _bool(row.get("FullNetworkData")),
                    "is_child": _bool(row.get("IsChild"))}
        result.append(SignalSample(source_id=source_id, link_id=f"{observer_id}:{token}",
                                   timestamp=timestamp, rssi_dbm=last if last is not None else avg,
                                   lqi=lqi, quality_flags=tuple(dict.fromkeys(flags)), metadata=metadata))
    return result


def diagnostic_capability_summary(nodes: Iterable[dict[str, Any]]) -> dict[str, int | bool]:
    """Count distinct selected RSSI links per observer; not sensing readiness."""
    supported = links = 0
    for node in nodes:
        rows = node.get("NeighborTable") if isinstance(node, dict) else None
        if isinstance(rows, list):
            supported += 1
            links += sum(avg is not None or last is not None
                         for _, _, avg, last, _, _ in _neighbors(rows).values())
    return {"nodes_with_neighbor_diagnostics": supported, "measured_direct_links": links,
            "has_any_measured_diagnostics": links > 0}
