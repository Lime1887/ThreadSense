"""Bounded RF link features and shadow-room aggregation."""
from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass
from math import isfinite
from statistics import median
from typing import Iterable

from .samples import LinkState, RoomState, SignalSample

MAD_SCALE = 1.4826
MIN_BASELINE_SAMPLES = 5
DEVIATION_FEATURE_FLOOR = 3.0
DEVIATION_FEATURE_SCALE = 6.0
BASELINE_ADMISSION_DEVIATION = 2.0
NOISE_FLOOR_DB = 1.0
CHANGE_NOISE_MULT = 1.5
CHANGE_FEATURE_SCALE = 3.0
DIVERGENCE_FEATURE_SCALE_DB = 10.0
ROOM_TOP_LINKS = 5
MAX_LINK_EVIDENCE = 128
# A body perturbs several mesh links at once; a single noisy link must not
# be able to dominate a room score just by ranking in the top-k. The top-k
# mean is damped unless enough *weighted* link evidence corroborates it:
# once CORROBORATION_FULL_FRACTION of the room's link weight shows elevated
# raw evidence, the damp is fully released. BREADTH_DAMPING bounds how far
# an uncorroborated spike can be scaled down (never amplified).
CORROBORATION_FULL_FRACTION = 0.25
BREADTH_DAMPING = 0.35
ELEVATED_RAW = 0.3
INVALID_FLAGS = frozenset({"stale", "malformed", "discontinuous", "missing", "duplicate_or_old"})


def _finite(x: object) -> float | None:
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return None
    try:
        value = float(x)
    except OverflowError:
        return None
    return value if isfinite(value) else None


def _link_health(metadata: dict) -> float | None:
    rates = [rate for key in ("frame_error_rate", "message_error_rate")
             if (rate := _finite(metadata.get(key))) is not None and 0 <= rate <= 100]
    return 1 - max(rates) / 100 if rates else None


def robust_mad(values: Iterable[float]) -> tuple[float | None, float | None]:
    data = [v for x in values if (v := _finite(x)) is not None]
    if not data:
        return None, None
    center = median(data)
    return center, median(abs(x - center) for x in data)


@dataclass
class LinkProcessor:
    baseline_window: int = 60
    history_window: int = 12
    minimum_samples: int = MIN_BASELINE_SAMPLES

    def __post_init__(self) -> None:
        if not 1 <= self.minimum_samples <= self.baseline_window or self.history_window < 2:
            raise ValueError("requires 1 <= minimum_samples <= baseline_window and history_window >= 2")
        self._baseline: dict[str, deque[float]] = defaultdict(lambda: deque(maxlen=self.baseline_window))
        self._history: dict[str, deque[float]] = defaultdict(lambda: deque(maxlen=self.history_window))
        self._units: dict[str, str] = {}
        self._timestamps = {}

    def forget(self, link_id: str) -> None:
        self._baseline.pop(link_id, None)
        self._history.pop(link_id, None)
        self._units.pop(link_id, None)
        self._timestamps.pop(link_id, None)

    @property
    def tracked_links(self) -> int:
        return len(self._timestamps)

    def add(self, sample: SignalSample) -> LinkState:
        link = sample.link_id
        stamp = sample.timestamp
        flags = list(sample.quality_flags)
        rssi, lqi = _finite(sample.rssi_dbm), _finite(sample.lqi)
        rssi = rssi if rssi is not None and -150 <= rssi <= 20 else None
        lqi = lqi if lqi is not None and 0 <= lqi <= 255 else None
        value = rssi if rssi is not None else lqi
        previous = self._timestamps.get(link)
        if stamp.utcoffset() is None or value is None:
            flags.append("malformed")
        elif previous is not None and stamp <= previous:
            flags.append("duplicate_or_old")
        if INVALID_FLAGS.intersection(flags):
            return LinkState(link, len(self._history.get(link, ())), None, None, value,
                             None, 0.0, None, stamp, tuple(dict.fromkeys(flags)))
        assert value is not None
        self._timestamps[link] = stamp
        meta = sample.metadata or {}
        health = _link_health(meta)
        quality = health if health is not None else 1.0
        if quality < 0.5:
            flags.extend(("high_link_error_rate", "low_data_quality"))
            return LinkState(link, len(self._history.get(link, ())), None, None, value,
                             None, quality, None, stamp, tuple(dict.fromkeys(flags)))
        baseline, history = self._baseline[link], self._history[link]
        unit = "rssi" if rssi is not None else "lqi"
        if self._units.get(link) not in (unit, None):
            baseline.clear()
            history.clear()
            flags.append("signal_unit_changed")
        self._units[link] = unit
        center, spread = robust_mad(baseline)
        deviation = None
        if center is not None and len(baseline) >= self.minimum_samples:
            deviation = (value - center) / max(MAD_SCALE * (spread or 0), NOISE_FLOOR_DB)
        else:
            flags.append("baseline_learning")
        history.append(value)
        _, short_mad = robust_mad(history) if len(history) >= 2 else (None, None)
        features = []
        if short_mad is not None:
            noise = CHANGE_NOISE_MULT * max((spread or 0) if deviation is not None else 0, NOISE_FLOOR_DB)
            features.append(min(1.0, max(0.0, short_mad - noise) / CHANGE_FEATURE_SCALE))
        if deviation is not None:
            features.append(min(1.0, max(0.0, abs(deviation) - DEVIATION_FEATURE_FLOOR)
                                                  / (DEVIATION_FEATURE_SCALE - DEVIATION_FEATURE_FLOOR)))
        last, average = _finite(meta.get("last_rssi_dbm")), _finite(meta.get("average_rssi_dbm"))
        if unit == "rssi" and last is not None and average is not None and -150 <= last <= 20 and -150 <= average <= 20:
            features.append(min(1.0, abs(last - average) / DIVERGENCE_FEATURE_SCALE_DB))
        if deviation is None or abs(deviation) <= BASELINE_ADMISSION_DEVIATION:
            baseline.append(value)
        return LinkState(link, len(history), center, spread, value, deviation, quality,
                         max(features) if features else None, stamp, tuple(dict.fromkeys(flags)))


def _weight(x: object) -> float:
    try:
        value = float(x) if isinstance(x, (int, float, str)) and not isinstance(x, bool) else 1.0
    except (ValueError, OverflowError):
        return 1.0
    return min(1.0, max(0.0, value)) if isfinite(value) else 1.0


def aggregate_links(states: Iterable[LinkState], link_rooms: dict[str, str],
                    *, occupied_threshold: float = 0.55, link_weights: dict | None = None,
                    link_extra_rooms: dict[str, tuple[str, ...]] | None = None) -> dict[str, RoomState]:
    grouped: dict[str, list[LinkState]] = defaultdict(list)
    extras, weights = link_extra_rooms or {}, link_weights or {}
    for link in states:
        for room in dict.fromkeys((link_rooms.get(link.link_id), *extras.get(link.link_id, ()))):
            if room:
                grouped[room].append(link)
    return {room: infer_shadow_occupancy(room, links, occupied_threshold=occupied_threshold,
                link_weights={s.link_id: _weight(weights.get((room, s.link_id), weights.get(s.link_id, 1))) for s in links})
            for room, links in grouped.items()}


def infer_shadow_occupancy(room_id: str, links: Iterable[LinkState], *, occupied_threshold: float = 0.55,
                           link_weights: dict[str, float] | None = None) -> RoomState:
    """Top-k mean of observed evidence. Zero is observed; absent is not zero."""
    weights = link_weights or {}
    newest: dict[str, LinkState] = {}
    for state in links:
        stamp = state.updated_at
        if stamp is None or stamp.utcoffset() is None:
            continue
        old = newest.get(state.link_id)
        if old is None or old.updated_at is None or stamp > old.updated_at:
            newest[state.link_id] = state
    usable: list[tuple[LinkState, float, float, float, float]] = []
    for state in newest.values():
        feature, quality = _finite(state.feature), _finite(state.quality)
        weight = _weight(weights.get(state.link_id, 1))
        if feature is None or quality is None or not 0 <= feature <= 1 or not 0 < quality <= 1 or weight == 0:
            continue
        raw = min(0.95, feature * quality)
        usable.append((state, quality, raw, raw * weight, weight))
    if not usable:
        return RoomState(room_id, None, "unknown", "unavailable", 0, 0.0, None,
                         ("no_usable_signal_features",))
    ranked = sorted(usable, key=lambda x: (-x[3], x[0].link_id))[:ROOM_TOP_LINKS]
    top_mean = sum(x[3] for x in ranked) / len(ranked)
    total_weight = sum(x[4] for x in usable)
    elevated_weight = sum(x[4] for x in usable if x[2] >= ELEVATED_RAW)
    corroboration = min(1.0, elevated_weight / (CORROBORATION_FULL_FRACTION * total_weight))
    score = top_mean * (1 - BREADTH_DAMPING + BREADTH_DAMPING * corroboration)
    quality = sum(x[1] for x in usable) / len(usable)
    threshold = _finite(occupied_threshold)
    threshold = max(0.05, min(0.95, threshold if threshold is not None else 0.55))
    latest = max(x[0].updated_at for x in usable if x[0].updated_at is not None)
    top = tuple((x[0].link_id, round(x[3], 4)) for x in ranked if x[3] > 0)
    raw_evidence = tuple((x[0].link_id, round(x[2], 4))
                         for x in sorted(usable, key=lambda x: x[0].link_id)[:MAX_LINK_EVIDENCE])
    evidence = ["shadow_occupancy_heuristic"]
    if corroboration < 1.0:
        evidence.append("weak_link_corroboration")
    return RoomState(room_id, round(score, 4), "occupied" if score >= threshold else "clear",
                     "low" if len(usable) < 2 or quality < 0.6 else "heuristic",
                     len(usable), round(quality, 4), latest, tuple(evidence), top, raw_evidence)
