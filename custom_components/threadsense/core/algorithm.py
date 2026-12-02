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
# Noise floors and change scales are expressed in the measured unit, so they
# are per-unit constants, not global ones: a 1 dB floor is meaningless on a
# 0-3 LQI scale (where it would compress every deviation) just as a 3.0
# change scale would saturate it. The values are heuristic — RSSI is
# field-proven, LQI still lacks dedicated measurements.
@dataclass(frozen=True)
class _UnitParams:
    noise_floor: float
    change_scale: float


UNIT_PARAMS = {
    "rssi": _UnitParams(noise_floor=1.0, change_scale=3.0),
    "lqi": _UnitParams(noise_floor=0.15, change_scale=0.6),
}
CHANGE_NOISE_MULT = 1.5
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
# Common-mode rejection: a disturbance that raises evidence on most links at
# once (interference, mesh-wide drift) is not room-local information. The
# network-wide median raw evidence is subtracted before room aggregation, but
# only when enough links make the median meaningful and the common level is
# clearly above noise — otherwise the subtraction would erase real signal.
COMMON_MODE_MIN_LINKS = 8
COMMON_MODE_MIN_CENTER = 0.05
# Per-link persistence: a body leaves a *sustained* deviation, mesh jitter
# does not. The fraction of the recent window spent beyond PERSISTENCE_SIGMA
# robust units is itself a bounded feature, so a small steady shadow that
# never trips the instantaneous deviation feature still accumulates evidence.
PERSISTENCE_WINDOW = 6
PERSISTENCE_MIN_SAMPLES = 4
PERSISTENCE_SIGMA = 2.0
# Topology mask: path_cost/rloc16/is_child identify the route a link measures.
# When any of them changes, the learned baseline describes a different radio
# path and is discarded; the link re-learns instead of scoring the transition.
TOPOLOGY_KEYS = ("path_cost", "rloc16", "is_child")
INVALID_FLAGS = frozenset({"stale", "malformed", "discontinuous", "missing", "duplicate_or_old"})


def _finite(x: object) -> float | None:
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return None
    try:
        value = float(x)
    except OverflowError:
        return None
    return value if isfinite(value) else None


def _topology_signature(meta: dict) -> tuple | None:
    """Route identity of a link, or ``None`` when the source does not report it.

    All three fields must be present: a partially reported signature would
    flap on missing data and reset baselines spuriously.
    """
    values = [meta.get(key) for key in TOPOLOGY_KEYS]
    if any(value is None for value in values):
        return None
    return tuple(values)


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
        self._topology: dict[str, tuple] = {}
        self._timestamps = {}

    def forget(self, link_id: str) -> None:
        self._baseline.pop(link_id, None)
        self._history.pop(link_id, None)
        self._units.pop(link_id, None)
        self._topology.pop(link_id, None)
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
        signature = _topology_signature(meta)
        if signature is not None:
            previous_signature = self._topology.get(link)
            if previous_signature is not None and signature != previous_signature:
                baseline.clear()
                history.clear()
                flags.append("topology_changed")
                self._topology[link] = signature
                # The measured radio path just changed, so no feature from
                # this sample is meaningful; the link re-learns its baseline.
                return LinkState(link, 0, None, None, value, None, quality,
                                 None, stamp, tuple(dict.fromkeys(flags)))
            self._topology[link] = signature
        center, spread = robust_mad(baseline)
        params = UNIT_PARAMS[unit]
        deviation = None
        if center is not None and len(baseline) >= self.minimum_samples:
            deviation = (value - center) / max(MAD_SCALE * (spread or 0), params.noise_floor)
        else:
            flags.append("baseline_learning")
        history.append(value)
        _, short_mad = robust_mad(history) if len(history) >= 2 else (None, None)
        features: list[tuple[str, float]] = []
        if short_mad is not None:
            noise = CHANGE_NOISE_MULT * max((spread or 0) if deviation is not None else 0,
                                            params.noise_floor)
            features.append(("spread", min(1.0, max(0.0, short_mad - noise) / params.change_scale)))
        if deviation is not None:
            features.append(("deviation", min(1.0, max(0.0, abs(deviation) - DEVIATION_FEATURE_FLOOR)
                                                           / (DEVIATION_FEATURE_SCALE - DEVIATION_FEATURE_FLOOR))))
        if (center is not None and len(baseline) >= self.minimum_samples
                and len(history) >= PERSISTENCE_MIN_SAMPLES):
            denom = max(MAD_SCALE * (spread or 0), params.noise_floor)
            recent = list(history)[-PERSISTENCE_WINDOW:]
            hits = sum(1 for v in recent
                       if abs(v - center) > PERSISTENCE_SIGMA * denom)
            features.append(("persistence", hits / len(recent)))
        last, average = _finite(meta.get("last_rssi_dbm")), _finite(meta.get("average_rssi_dbm"))
        if unit == "rssi" and last is not None and average is not None and -150 <= last <= 20 and -150 <= average <= 20:
            features.append(("divergence", min(1.0, abs(last - average) / DIVERGENCE_FEATURE_SCALE_DB)))
        if deviation is None or abs(deviation) <= BASELINE_ADMISSION_DEVIATION:
            baseline.append(value)
        # Provenance: which channel produced the strongest evidence, so a
        # score spike can be traced back without re-running the math.
        feature_name, feature_value = (max(features, key=lambda item: item[1])
                                       if features else (None, None))
        if feature_name is not None and feature_value > 0:
            flags.append(f"feature_{feature_name}")
        return LinkState(link, len(history), center, spread, value, deviation, quality,
                         feature_value, stamp, tuple(dict.fromkeys(flags)))


def _weight(x: object) -> float:
    try:
        value = float(x) if isinstance(x, (int, float, str)) and not isinstance(x, bool) else 1.0
    except (ValueError, OverflowError):
        return 1.0
    return min(1.0, max(0.0, value)) if isfinite(value) else 1.0


def _common_mode_adjustments(states: Iterable[LinkState]) -> dict[str, float] | None:
    """Per-link raw evidence minus the network-wide common level.

    Returns ``None`` when the link set is too small or the common level is
    noise-like, meaning no rejection should happen at all.
    """
    newest: dict[str, LinkState] = {}
    for state in states:
        stamp = state.updated_at
        if stamp is None or stamp.utcoffset() is None:
            continue
        old = newest.get(state.link_id)
        if old is None or old.updated_at is None or stamp > old.updated_at:
            newest[state.link_id] = state
    raws: dict[str, float] = {}
    for state in newest.values():
        feature, quality = _finite(state.feature), _finite(state.quality)
        if (feature is None or quality is None
                or not 0 <= feature <= 1 or not 0 < quality <= 1):
            continue
        raws[state.link_id] = min(0.95, feature * quality)
    if len(raws) < COMMON_MODE_MIN_LINKS:
        return None
    center = median(raws.values())
    if center is None or center < COMMON_MODE_MIN_CENTER:
        return None
    return {link: max(0.0, raw - center) for link, raw in raws.items()}


def aggregate_links(states: Iterable[LinkState], link_rooms: dict[str, str],
                    *, occupied_threshold: float = 0.55, link_weights: dict | None = None,
                    link_extra_rooms: dict[str, tuple[str, ...]] | None = None) -> dict[str, RoomState]:
    states = list(states)
    grouped: dict[str, list[LinkState]] = defaultdict(list)
    extras, weights = link_extra_rooms or {}, link_weights or {}
    adjustments = _common_mode_adjustments(states)
    for link in states:
        for room in dict.fromkeys((link_rooms.get(link.link_id), *extras.get(link.link_id, ()))):
            if room:
                grouped[room].append(link)
    return {room: infer_shadow_occupancy(room, links, occupied_threshold=occupied_threshold,
                link_weights={s.link_id: _weight(weights.get((room, s.link_id), weights.get(s.link_id, 1))) for s in links},
                raw_adjustments=adjustments)
            for room, links in grouped.items()}


def infer_shadow_occupancy(room_id: str, links: Iterable[LinkState], *, occupied_threshold: float = 0.55,
                           link_weights: dict[str, float] | None = None,
                           raw_adjustments: dict[str, float] | None = None) -> RoomState:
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
        if raw_adjustments is not None:
            adjusted = _finite(raw_adjustments.get(state.link_id))
            if adjusted is not None:
                raw = min(0.95, max(0.0, adjusted))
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
    if raw_adjustments is not None:
        evidence.append("common_mode_rejected")
    if corroboration < 1.0:
        evidence.append("weak_link_corroboration")
    return RoomState(room_id, round(score, 4), "occupied" if score >= threshold else "clear",
                     "low" if len(usable) < 2 or quality < 0.6 else "heuristic",
                     len(usable), round(quality, 4), latest, tuple(evidence), top, raw_evidence)
