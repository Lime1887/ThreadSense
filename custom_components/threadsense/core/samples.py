"""Transport-neutral ThreadSense data models."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import math
from typing import Any


def _finite(value) -> bool:
    """Finite int/float; bools and ints too large for float() are not."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


@dataclass(frozen=True, slots=True)
class SignalSample:
    """A normalized observation. Missing measurements stay None; never fabricated."""

    source_id: str
    link_id: str
    timestamp: datetime
    rssi_dbm: float | None = None
    lqi: float | None = None
    channel: int | None = None
    quality_flags: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict, compare=False)

    def __post_init__(self) -> None:
        if not self.source_id or not self.link_id:
            raise ValueError("source_id and link_id are required")
        if self.timestamp.tzinfo is None:
            raise ValueError("timestamp must be timezone-aware")
        if self.rssi_dbm is None and self.lqi is None:
            raise ValueError("sample must contain at least one measured signal value")
        if self.rssi_dbm is not None and (
                isinstance(self.rssi_dbm, bool)
                or not _finite(self.rssi_dbm)
                or not -150 <= self.rssi_dbm <= 20):
            raise ValueError("rssi_dbm outside plausible radio range")
        if self.lqi is not None and (
                isinstance(self.lqi, bool)
                or not _finite(self.lqi)
                or not 0 <= self.lqi <= 255):
            raise ValueError("lqi must be between 0 and 255")

    @classmethod
    def now(cls, **kwargs: Any) -> "SignalSample":
        return cls(timestamp=datetime.now(timezone.utc), **kwargs)


@dataclass(frozen=True, slots=True)
class LinkState:
    link_id: str
    sample_count: int
    baseline: float | None
    median_absolute_deviation: float | None
    latest_value: float | None
    normalized_deviation: float | None
    quality: float
    feature: float | None
    updated_at: datetime | None
    flags: tuple[str, ...] = ()
    # All calibrated per-link features as (name, value) pairs, so the
    # provenance of the combined ``feature`` stays inspectable.
    features: tuple[tuple[str, float], ...] = ()
    # Timestamp of the new frame that produced ``feature``. ``None`` means
    # the feature is treated as fresh (directly constructed states); a
    # carried feature keeps the stamp of the frame it describes so
    # aggregation can decay it with age.
    feature_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class RoomState:
    room_id: str
    probability: float | None
    label: str
    confidence: str
    link_count: int
    data_quality: float
    updated_at: datetime | None
    evidence: tuple[str, ...] = ()
    # Strongest contributing links as (link_id, weight) pairs, so a score
    # can be traced back to concrete observer->neighbor measurements.
    top_links: tuple[tuple[str, float], ...] = ()
    # Per-link raw evidence (feature * quality, after common-mode rejection
    # when applied, before room/link weights) as (link_id, value) pairs.
    # Captures use it to learn which links actually discriminate empty from
    # occupied; it is bounded and link ids stay opaque.
    link_evidence: tuple[tuple[str, float], ...] = ()
