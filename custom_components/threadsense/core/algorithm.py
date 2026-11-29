"""Transparent heuristic RF feature and shadow-occupancy processing."""
from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass
from math import isfinite
from statistics import median
from typing import Iterable

from .samples import LinkState, RoomState, SignalSample

MAD_SCALE = 1.4826
MIN_BASELINE_SAMPLES = 5
# Evidence needs a sustained deviation clearly beyond baseline-admission
# noise: Thread RSSI is integer-dB and drifts several dB in normal mesh
# operation, so deviations of 2-3 robust units are routine, not presence.
# Zero below DEVIATION_FEATURE_FLOOR, saturating at DEVIATION_FEATURE_SCALE.
DEVIATION_FEATURE_FLOOR = 3.0
DEVIATION_FEATURE_SCALE = 6.0
BASELINE_ADMISSION_DEVIATION = 2.0
# RSSI is reported in whole dB, so a 1 dB wobble is quantisation, not change.
NOISE_FLOOR_DB = 1.0
# Short-term spread must exceed 1.5x the baseline spread before it counts,
# then saturates 3 dB above that. Chosen by synthetic sweep: 0% empty-room
# false positives at 3-10 links with ±1-2 dB jitter, while a ±6 dB moving
# perturbation on one link is still caught most of the time.
CHANGE_NOISE_MULT = 1.5
CHANGE_FEATURE_SCALE = 3.0
# A room's shadow score is the mean evidence of its strongest links, not a
# noisy-OR: with dozens of mesh links per room a noisy-OR saturates near 1.0
# even when every link is quiet, leaving no headroom for motion. Only the
# top links can carry presence evidence; the long tail is mesh noise.
ROOM_TOP_LINKS = 5


def robust_mad(values: Iterable[float]) -> tuple[float | None, float | None]:
    data = [float(x) for x in values if isfinite(float(x))]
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
        if self.baseline_window < self.minimum_samples or self.history_window < 2:
            raise ValueError("baseline_window must cover minimum_samples and history_window >= 2")
        self._baseline: dict[str, deque[float]] = defaultdict(lambda: deque(maxlen=self.baseline_window))
        self._history: dict[str, deque[SignalSample]] = defaultdict(lambda: deque(maxlen=self.history_window))
        # link_id -> "rssi" | "lqi": the two scales (dBm vs. 0-255) overlap,
        # so a link that switches between them must restart, not blend.
        self._units: dict[str, str] = {}

    def forget(self, link_id: str) -> None:
        """Drop all state for a link that is no longer observed."""
        self._baseline.pop(link_id, None)
        self._history.pop(link_id, None)
        self._units.pop(link_id, None)

    @property
    def tracked_links(self) -> int:
        return len(self._history)

    def add(self, sample: SignalSample) -> LinkState:
        value = sample.rssi_dbm if sample.rssi_dbm is not None else float(sample.lqi)
        history = self._history[sample.link_id]
        baseline_values = self._baseline[sample.link_id]
        unit = "rssi" if sample.rssi_dbm is not None else "lqi"
        unit_changed = self._units.get(sample.link_id) not in (None, unit)
        if unit_changed:
            # RSSI (dBm) and LQI (0-255) are different scales that overlap;
            # mixing them in one baseline fabricates deviations. Restart this
            # link's statistics honestly instead of blending units.
            baseline_values.clear()
            history.clear()
        self._units[sample.link_id] = unit
        center, raw_mad = robust_mad(baseline_values)
        # Robust standardized residual; an epsilon prevents division by zero.
        deviation = None if center is None or len(baseline_values) < self.minimum_samples else (value - center) / max(MAD_SCALE * (raw_mad or 0.0), 1.0)
        # A sample is admitted to baseline only when it is not a strong outlier.
        if deviation is None or abs(deviation) <= BASELINE_ADMISSION_DEVIATION:
            baseline_values.append(value)
        history.append(sample)
        baseline_mad = raw_mad if deviation is not None else None
        features = self._features(history, deviation, baseline_mad)
        quality = self._sample_quality(history)
        b, mad = robust_mad(baseline_values)
        flags = list(sample.quality_flags)
        if unit_changed:
            flags.append("signal_unit_changed")
        if len(baseline_values) < self.minimum_samples:
            flags.append("baseline_learning")
        if quality < 0.5:
            flags.append("low_data_quality")
        return LinkState(sample.link_id, len(history), b, mad, value, deviation, quality,
                         features, sample.timestamp, tuple(dict.fromkeys(flags)))

    @staticmethod
    def _features(history: deque[SignalSample], deviation: float | None = None,
                  baseline_mad: float | None = None) -> float | None:
        """Bounded 0..1 change feature; heuristic only.

        Variation the link already shows while baselined counts as noise and
        contributes nothing. Otherwise integer-dB jitter on a quiet link
        yields a small but non-zero feature on every poll, and the room
        aggregate turns many such links into a confident ``occupied``.
        """
        values = [x.rssi_dbm if x.rssi_dbm is not None else float(x.lqi) for x in history]
        change = None
        if len(values) >= 2:
            _, mad = robust_mad(values)
            if mad is not None:
                # Short-term spread in excess of the baseline's own spread
                # (floored at the 1 dB RSSI quantisation step).
                noise = CHANGE_NOISE_MULT * max(baseline_mad or 0.0, NOISE_FLOOR_DB)
                change = min(1.0, max(0.0, mad - noise) / CHANGE_FEATURE_SCALE)
        # Deviations small enough to be admitted to the baseline are noise by
        # the processor's own definition; evidence starts beyond them. The
        # feature margin sits above admission noise: a few dB of mesh drift
        # is routine on Thread diagnostics, not presence.
        deviation_feature = 0.0 if deviation is None else min(1.0, max(
            0.0, abs(deviation) - DEVIATION_FEATURE_FLOOR)
            / (DEVIATION_FEATURE_SCALE - DEVIATION_FEATURE_FLOOR))
        if change is None and deviation is None:
            return None
        return min(1.0, max(change or 0.0, deviation_feature))

    @staticmethod
    def _sample_quality(history: deque[SignalSample]) -> float:
        if not history:
            return 0.0
        # Simulator provenance is not a data-quality fault; other flags such as
        # stale, malformed or discontinuous are. Real-source collectors may set
        # no flags for clean data.
        invalid_flags = {"stale", "malformed", "discontinuous", "missing"}
        valid = sum(not any(flag in invalid_flags for flag in s.quality_flags) for s in history)
        return valid / len(history)


def aggregate_links(states: Iterable[LinkState], link_rooms: dict[str, str],
                    *, occupied_threshold: float = 0.55,
                    link_weights: dict[str, float] | None = None) -> dict[str, RoomState]:
    grouped: dict[str, list[LinkState]] = defaultdict(list)
    for state in states:
        room = link_rooms.get(state.link_id)
        if room:
            grouped[room].append(state)
    result: dict[str, RoomState] = {}
    for room, links in grouped.items():
        weights = ({s.link_id: (link_weights or {}).get(s.link_id, 1.0)
                    for s in links} if link_weights else None)
        result[room] = infer_shadow_occupancy(room, links, occupied_threshold=occupied_threshold,
                                              link_weights=weights)
    return result


def infer_shadow_occupancy(room_id: str, links: Iterable[LinkState],
                           *, occupied_threshold: float = 0.55,
                           link_weights: dict[str, float] | None = None) -> RoomState:
    """Combine link change features as a deliberately simple shadow heuristic.

    The score is the mean evidence of the ``ROOM_TOP_LINKS`` strongest links.
    A noisy-OR over every link saturates near 1.0 in dense meshes (dozens of
    links per room), so motion could never lift the score; averaging the
    strongest links keeps the score bounded by real evidence level and still
    reacts when several links are perturbed together, which is how a body
    shadow actually appears across a mesh.

    ``link_weights`` optionally scales each link's evidence (0..1) before the
    aggregation. The Matter collector uses it to down-weight links whose
    target device could not be resolved to a room: they still sense near
    their observer, but attributing them fully to that room dilutes
    room-specific evidence when many mesh links are unresolved.
    """
    weights = link_weights or {}

    def _weight(state: LinkState) -> float:
        try:
            return min(1.0, max(0.0, float(weights.get(state.link_id, 1.0))))
        except (TypeError, ValueError):
            return 1.0

    usable = [s for s in links if s.feature is not None and s.quality > 0
              and _weight(s) > 0.0]
    if not usable:
        return RoomState(room_id, None, "unknown", "unavailable", 0, 0.0, None,
                         ("no_usable_signal_features",))
    # No per-link evidence floor: a floor of 0.01 still adds up across links
    # (ten quiet links alone gave ~0.1).
    evidence = [min(0.95, max(0.0, (s.feature or 0.0) * s.quality)) * _weight(s)
                for s in usable]
    top = sorted(evidence, reverse=True)[:ROOM_TOP_LINKS]
    probability = sum(top) / len(top)
    quality = sum(s.quality for s in usable) / len(usable)
    threshold = min(0.95, max(0.05, occupied_threshold))
    label = "occupied" if probability >= threshold else "clear"
    confidence = "low" if len(usable) < 2 or quality < 0.6 else "heuristic"
    latest = max((s.updated_at for s in usable if s.updated_at), default=None)
    # Traceability: which links actually pushed the score, strongest first.
    ranked = sorted(zip((s.link_id for s in usable), evidence),
                    key=lambda item: item[1], reverse=True)
    top_links = tuple((link_id, round(weight, 4)) for link_id, weight in ranked[:ROOM_TOP_LINKS]
                      if weight > 0)
    return RoomState(room_id, round(probability, 4), label, confidence, len(usable),
                     round(quality, 4), latest, ("shadow_occupancy_heuristic",),
                     top_links)
