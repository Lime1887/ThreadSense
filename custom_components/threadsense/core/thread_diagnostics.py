"""Normalize Thread neighbor diagnostics without manufacturing measurements.

Every supported source (Matter ThreadNetworkDiagnostics cluster, OTBR /
``ot-ctl`` feeds, generic JSON feeds) is adapted onto the single typed
:class:`NeighborRow` schema before samples are built. Fields that a source
does not report stay ``None`` — nothing is synthesized.

Verified source facts (see docs/signal_model.md):

- Matter ``NeighborTableStruct`` (cluster 0x0035, attribute 0x0007) carries
  ``lqi`` populated from ``otNeighborInfo.mLinkQualityIn`` — the OpenThread
  link-quality enum 0..3, *not* an 802.15.4 LQI 0..255
  (connectedhomeip ``GenericThreadStackManagerImpl_OpenThread.cpp``,
  ``NeighborTableList`` encoder; observed ``Lqi: 3`` in chip-tool output,
  issue #19844). ``PathCost``/``LQIIn``/``LQIOut`` exist only in
  ``RouteTableStruct`` and describe forwarding state, not a direct link
  measurement, so they are not neighbor-row fields.
- OpenThread reports an unknown RSSI as ``OT_RADIO_RSSI_INVALID = 127``
  (``include/openthread/platform/radio.h``). Exactly ``0.0`` dBm is a
  firmware sentinel for "no measurement". Both are dropped explicitly.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from math import isfinite
from typing import Any, Iterable, Mapping

from .samples import SignalSample

_RSSI_RANGE = (-150.0, 20.0)
# Values at or above this are treated like sentinels: no Thread link
# measures this strong outside direct contact, and observed -14..-17 dBm
# averages are firmware artifacts, not measurements.
RSSI_PLAUSIBLE_MAX_DBM = -25.0
# OpenThread OT_RADIO_RSSI_INVALID; also outside _RSSI_RANGE but handled
# explicitly so the sentinel is documented rather than incidental.
_RSSI_INVALID_SENTINELS = (0.0, 127.0)
_MAX_EXT_HEX_DIGITS = 16


@dataclass(frozen=True)
class NeighborRow:
    """One neighbor-table entry in the internal, source-neutral schema.

    ``ext_address`` is the canonical 16-uppercase-hex EUI-64 (or ``None``
    when the source value cannot be interpreted as an address). RSSI fields
    are last-frame and averaged measurements respectively; ``lqi`` is a
    coarse link-quality hint (0..3 on OpenThread-derived sources) used only
    as a quality factor, never as a deviation measurement channel.
    """

    ext_address: str | None
    age_seconds: float | None = None
    rloc16: int | None = None
    link_frame_counter: int | None = None
    mle_frame_counter: int | None = None
    lqi: float | None = None
    rssi_last_dbm: float | None = None
    rssi_avg_dbm: float | None = None
    frame_error_rate: float | None = None
    message_error_rate: float | None = None
    rx_on_when_idle: bool | None = None
    full_thread_device: bool | None = None
    full_network_data: bool | None = None
    is_child: bool | None = None
    rssi_sentinel_dropped: bool = False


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


def rssi_dbm(value: Any) -> tuple[float | None, bool]:
    """Bounded RSSI in dBm, with firmware sentinels dropped explicitly.

    Returns ``(value, sentinel_dropped)``. ``None`` input stays ``None``
    (nullable Matter fields mean "not measured", not an error). Exactly
    ``0.0`` and ``127.0`` are sentinels — no Thread hop measures 0 dBm and
    127 is ``OT_RADIO_RSSI_INVALID``. Values at or above
    ``RSSI_PLAUSIBLE_MAX_DBM`` are also dropped and flagged as sentinels:
    they are physically implausible for a Thread link and observed values
    like -14/-17 dBm averages are firmware artifacts.
    """
    number = _number(value)
    if number is None:
        return None, False
    if number in _RSSI_INVALID_SENTINELS:
        return None, True
    if not _RSSI_RANGE[0] <= number <= _RSSI_RANGE[1]:
        return None, False
    if number >= RSSI_PLAUSIBLE_MAX_DBM:
        return None, True
    return number, False


def normalize_ext_address(value: Any) -> str | None:
    """Canonical EUI-64 form: 16 uppercase hex digits, no separators.

    ``int``/``bytes`` map directly; strings may carry any separators or a
    ``0x`` prefix. Hex spellings shorter than 16 digits are left-padded
    with zeros so ``0xAA``, ``"aa"`` and ``170`` all name the same address.
    Values that are not interpretable as an address return ``None`` — the
    row is then dropped rather than hashed under an unstable spelling.
    """
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        if not 0 <= value <= 0xFFFFFFFFFFFFFFFF:
            return None
        return f"{value:016X}"
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
        if len(raw) != 8:
            return None
        return raw.hex().upper()
    if isinstance(value, str):
        text = value.strip()
        if not text or len(text) > 256:
            return None
        digits = "".join(ch for ch in text if ch in "0123456789abcdefABCDEFxX")
        # A "0x"/"0X" prefix contributes an 'x' we must not count as data;
        # strip it before validating so "0x0011..." still parses.
        digits = digits.replace("x", "").replace("X", "")
        if not digits or len(digits) > _MAX_EXT_HEX_DIGITS:
            return None
        try:
            int(digits, 16)
        except ValueError:
            return None
        return digits.upper().rjust(_MAX_EXT_HEX_DIGITS, "0")
    return None


def neighbor_token(value: Any) -> str:
    """Stable opaque token for a neighbor address.

    The address is normalized to its canonical 16-hex form *before* hashing,
    so the same EUI-64 spelled as int, bytes or hex string yields one token.
    Tokens change vs. releases that hashed the raw spelling — a deliberate
    re-keying covered by the model-version bump.
    """
    canonical = normalize_ext_address(value)
    if canonical is None:
        # Unparseable addresses never reach here in practice (the row is
        # dropped); keep a deterministic fallback for direct callers.
        canonical = str(value)[:256]
    return sha256(canonical.encode("utf-8", errors="surrogatepass")).hexdigest()[:12]


def _opaque_neighbor(value: Any) -> str:
    return neighbor_token(value)


def row_from_mapping(row: Mapping[str, Any]) -> NeighborRow | None:
    """Adapt an OTBR/``ot-ctl``/JSON-feed row (PascalCase keys) to NeighborRow.

    This is the ``otbr`` adapter: keys like ``ExtAddress``, ``AverageRssi``,
    ``LinkFrameCounter``. Unknown or missing fields stay ``None``.
    """
    if not isinstance(row, Mapping):
        return None
    avg, avg_sentinel = rssi_dbm(row.get("AverageRssi", row.get("average_rssi_dbm")))
    last, last_sentinel = rssi_dbm(row.get("LastRssi", row.get("last_rssi_dbm")))
    rloc16_raw = _counter(row.get("Rloc16", row.get("rloc16")))
    ext_raw = row.get("ExtAddress", row.get("ext_address"))
    ext = normalize_ext_address(ext_raw)
    if ext is None and ext_raw is not None and not isinstance(ext_raw, bool):
        # Opaque non-EUI-64 identifiers (some feeds label neighbors by name)
        # cannot be canonicalized; keep the raw spelling so the row still
        # produces a stable hashed token instead of being dropped.
        text = str(ext_raw).strip()
        if text and len(text) <= 128:
            ext = text
    return NeighborRow(
        ext_address=ext,
        age_seconds=_bounded(row.get("Age", row.get("age_seconds")), 0, float("inf")),
        rloc16=int(rloc16_raw) if rloc16_raw is not None else None,
        link_frame_counter=_counter(row.get("LinkFrameCounter", row.get("link_frame_counter"))),
        mle_frame_counter=_counter(row.get("MleFrameCounter", row.get("mle_frame_counter"))),
        lqi=_bounded(row.get("LQI", row.get("lqi")), 0, 255),
        rssi_last_dbm=last,
        rssi_avg_dbm=avg,
        frame_error_rate=_bounded(row.get("FrameErrorRate", row.get("frame_error_rate")), 0, 100),
        message_error_rate=_bounded(row.get("MessageErrorRate", row.get("message_error_rate")), 0, 100),
        rx_on_when_idle=_bool(row.get("RxOnWhenIdle", row.get("rx_on_when_idle"))),
        full_thread_device=_bool(row.get("FullThreadDevice", row.get("full_thread_device"))),
        full_network_data=_bool(row.get("FullNetworkData", row.get("full_network_data"))),
        is_child=_bool(row.get("IsChild", row.get("is_child"))),
        rssi_sentinel_dropped=avg_sentinel or last_sentinel,
    )


def coerce_neighbor_row(value: Any) -> NeighborRow | None:
    """Accept a NeighborRow or a feed-style mapping; ``None`` when unusable."""
    if isinstance(value, NeighborRow):
        return value
    if isinstance(value, Mapping):
        return row_from_mapping(value)
    return None


def _rows(rows: Iterable[Any]) -> dict[str, tuple]:
    """Deduplicate rows per canonical address, freshest/best first."""
    seen: dict[str, tuple] = {}
    for raw in rows:
        row = coerce_neighbor_row(raw)
        if row is None or row.ext_address is None:
            continue
        if (row.rssi_last_dbm is None and row.rssi_avg_dbm is None
                and row.lqi is None):
            continue
        # Fresh rows precede unknown age and stale rows; RSSI breaks ties.
        age = row.age_seconds
        last = row.rssi_last_dbm if row.rssi_last_dbm is not None else row.rssi_avg_dbm
        age_class = 1 if age is None else 0 if age <= 120 else 2
        rank = (age_class, last is None, age if age is not None else float("inf"),
                last is None)
        token = neighbor_token(row.ext_address)
        old = seen.get(token)
        if old is None or rank < old[0]:
            seen[token] = (rank, row)
    return seen


def parse_neighbor_table(observer_id: str, rows: Iterable[Any], *, timestamp: datetime,
                         source_id: str = "thread_network_diagnostics") -> list[SignalSample]:
    """Return at most one observation per directed link and poll.

    ``rows`` may be :class:`NeighborRow` objects (Matter adapter) or
    feed-style mappings (OTBR adapter). ``sample.rssi_dbm`` carries the
    *last-frame* RSSI when present, else the average — the processor
    re-derives which channel produced it from the metadata fields, so the
    two are never silently mixed.
    """
    if timestamp.utcoffset() is None:
        raise ValueError("timestamp must be timezone-aware")
    result = []
    for token, (_, row) in _rows(rows).items():
        assert row is not None
        flags = ["thread_diagnostic"]
        age = row.age_seconds
        if age is not None and age > 120:
            flags.append("stale")
        if row.rssi_sentinel_dropped:
            flags.append("rssi_sentinel_dropped")
        metadata = {"measurement": "neighbor_link_diagnostic",
                    "average_rssi_dbm": row.rssi_avg_dbm,
                    "last_rssi_dbm": row.rssi_last_dbm,
                    "age_seconds": age,
                    "rloc16": row.rloc16,
                    "frame_error_rate": row.frame_error_rate,
                    "message_error_rate": row.message_error_rate,
                    "link_frame_counter": row.link_frame_counter,
                    "mle_frame_counter": row.mle_frame_counter,
                    "rx_on_when_idle": row.rx_on_when_idle,
                    "full_thread_device": row.full_thread_device,
                    "full_network_data": row.full_network_data,
                    "is_child": row.is_child}
        # The sample's single rssi slot prefers last-frame (faster) over the
        # averaged value; metadata keeps both so the processor can pick the
        # channel deterministically.
        rssi = row.rssi_last_dbm if row.rssi_last_dbm is not None else row.rssi_avg_dbm
        if row.rssi_last_dbm is None and row.rssi_avg_dbm is None:
            flags.append("no_rssi")
        result.append(SignalSample(source_id=source_id, link_id=f"{observer_id}:{token}",
                                   timestamp=timestamp, rssi_dbm=rssi,
                                   lqi=row.lqi, quality_flags=tuple(dict.fromkeys(flags)),
                                   metadata=metadata))
    return result


def diagnostic_capability_summary(nodes: Iterable[dict[str, Any]]) -> dict[str, int | bool]:
    """Count distinct selected RSSI links per observer; not sensing readiness."""
    supported = links = 0
    for node in nodes:
        rows = node.get("NeighborTable") if isinstance(node, dict) else None
        if isinstance(rows, list):
            supported += 1
            links += sum(
                1 for _, row in _rows(rows).values()
                if row is not None
                and (row.rssi_last_dbm is not None or row.rssi_avg_dbm is not None))
    return {"nodes_with_neighbor_diagnostics": supported, "measured_direct_links": links,
            "has_any_measured_diagnostics": links > 0}
