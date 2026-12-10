"""Bounded RF link features and shadow-room aggregation.

Data-level rules implemented here (see docs/signal_model.md):

- Only *new* frames produce features: the link/mle frame counter is the
  primary freshness signal, ``age_seconds`` the fallback. Repeated polls
  that report the same counter yield ``no_new_frame`` and contribute
  nothing new to history, baseline or features — but the link's last
  computed feature is carried forward (flagged ``carried_evidence``,
  tagged with the frame timestamp it describes) so one advancing counter
  per poll no longer makes evidence flicker in and out. Aggregation
  weights carried evidence down as the frame ages and drops it past
  ``EVIDENCE_MAX_AGE_SECONDS``.
- Two separate measurement channels exist — ``rssi_last`` (last received
  frame, fast) and ``rssi_avg`` (averaged). A link uses one channel at a
  time; switching clears learned state (``signal_unit_changed``). LQI is
  a coarse 0..3 link-quality hint and never a deviation channel; links
  without RSSI emit ``no_rssi`` and no feature.
- The baseline tracks the *level* (median of admitted samples); the
  *noise* is estimated from diffs of consecutive new values, which is
  robust against permanent level shifts. A sustained quiet level shift
  is accepted via ``baseline_shift_accepted`` (heuristic — see comment).
- Features are attenuation (one-sided shadowing), motion (short-window
  spread), enhancement (ambiguous positive deviation, weak), divergence
  (last-vs-average RSSI gap, per-link normalized), persistence
  (one-sided) and traffic (frame-counter arrival rate — mesh traffic
  bursts plausibly correlate with nearby motion). Each is calibrated
  against the link's own empty distribution before combination
  (Fisher-style product of p-values).
"""
from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from math import erfc, isfinite, log, sqrt
from statistics import median
from typing import Any

from .samples import LinkState, RoomState, SignalSample

MAD_SCALE = 1.4826
MIN_BASELINE_SAMPLES = 5
DEVIATION_FEATURE_FLOOR = 3.0
DEVIATION_FEATURE_SCALE = 6.0
ENHANCEMENT_FEATURE_FLOOR = 4.0
ENHANCEMENT_FEATURE_SCALE = 8.0
BASELINE_ADMISSION_DEVIATION = 2.0
# Noise floors are expressed in the measured unit, so they are per-unit
# constants: a 1 dB floor is meaningless on a coarser scale. RSSI last and
# average share the dBm floor; their dynamics differ but the noise model
# is estimated per link from diffs anyway.
@dataclass(frozen=True)
class _UnitParams:
    noise_floor: float


UNIT_PARAMS = {
    "rssi_last": _UnitParams(noise_floor=1.0),
    "rssi_avg": _UnitParams(noise_floor=1.0),
}
NOISE_DIFF_WINDOW = 60
MIN_NOISE_DIFFS = 3
# A permanent level shift (moved furniture, new door state) must not pin a
# link at maximum deviation forever, but a *person* also produces a level
# shift — the difference is variance: a body keeps perturbing the link, a
# static environment does not. Shift acceptance therefore requires the
# out-of-band run to persist for LINK_SHIFT_MIN_SECONDS while the recent
# values stay tightly clustered (low spread). This is a heuristic, not a
# proof of emptiness; it is flagged so captures can override it.
LINK_SHIFT_MIN_SECONDS = 1800.0
LINK_SHIFT_WINDOW = 8
LINK_SHIFT_MAX_SPREAD_SIGMA = 1.5
# Per-link empty-feature distributions: mapped feature values observed on
# admitted (in-band) samples. Calibration needs a minimum count before the
# empirical rank is trusted; below it the raw mapped value is used.
EMPTY_FEATURE_WINDOW = 60
MIN_EMPTY_FEATURE_SAMPLES = 8
MOTION_WINDOW = 8
MOTION_SCALE = 2.0
# Topology mask: rloc16/is_child identify the route a link measures, plus
# optional observer-level fields when the source reports them (a router<->
# child role change alters the observer's own radio paths). path_cost is
# deliberately absent: it lives in RouteTable, fluctuates with link quality
# — i.e. with presence itself — and would reset baselines spuriously.
TOPOLOGY_KEYS = ("rloc16", "is_child")
OBSERVER_TOPOLOGY_KEYS = ("observer_rloc16", "observer_role")
# Bounded per-link state: links that stop reporting are dropped after
# LINK_EXPIRY_SECONDS; at most MAX_TRACKED_LINKS are kept (LRU by last
# seen poll) so churned link ids cannot grow memory without bound.
LINK_EXPIRY_SECONDS = 3600.0
MAX_TRACKED_LINKS = 512
_PURGE_INTERVAL_SECONDS = 60.0
# Common-mode rejection: a disturbance that raises evidence on most links at
# once (interference, mesh-wide drift) is not room-local information. The
# network-wide median raw evidence is subtracted before room aggregation, but
# only when enough links make the median meaningful and the common level is
# clearly above noise — otherwise the subtraction would erase real signal.
COMMON_MODE_MIN_LINKS = 8
COMMON_MODE_MIN_CENTER = 0.05
# Breadth requirement: a room supported by fewer than MIN_ROOM_PATHS
# physical paths cannot corroborate itself — one noisy link must not
# produce a full score. The aggregate is damped by BREADTH_DAMPING and the
# confidence drops to "low", independent of the corroboration factor.
MIN_ROOM_PATHS = 2
BREADTH_DAMPING = 0.5
# Per-link persistence: a body leaves a *sustained* one-sided deviation,
# mesh jitter does not. The fraction of the recent window spent below
# PERSISTENCE_SIGMA robust units on the attenuation side is itself a
# bounded feature.
PERSISTENCE_WINDOW = 6
PERSISTENCE_MIN_SAMPLES = 4
PERSISTENCE_SIGMA = 2.0
# Divergence (last minus average RSSI) is normalized per link against its
# own median/MAD — a fixed dB scale cannot work across links with different
# averaging depths. Needs a minimum history before it means anything.
DIVERGENCE_MIN_SAMPLES = 5
DIVERGENCE_SCALE_MAD = 4.0
DIVERGENCE_FLOOR_DB = 1.0
# Traffic feature: the neighbor row's frame counters advance once per
# received frame, so delta_counter/delta_seconds between successive
# *new*-frame observations is a received-frame arrival rate. Thread mesh
# traffic plausibly bursts when bodies move near the link. Rates are
# robustly normalized (median/MAD) against the link's own rate history —
# steady cadence is the empty baseline, bursts are positive deviations —
# and share the attenuation deviation floor/scale for the raw mapping.
# 'same'-counter polls are not stored: they would inject one ~0 rate per
# poll interval and drown the received-frame cadence being measured; a
# quiet gap instead surfaces as one low rate on the next advancing frame.
TRAFFIC_RATE_WINDOW = 60
TRAFFIC_MIN_SAMPLES = 8
# The robust scale never drops below this fraction of the larger of the
# median/latest rate, so a perfectly periodic counter (MAD = 0) cannot
# turn quantisation-level jitter into a saturated feature.
TRAFFIC_SCALE_FRACTION = 0.1
# Room aggregation (infer_shadow_occupancy): the score is the mean of the
# top-AGGREGATION_TOP_K weighted raw evidences, scaled by a corroboration
# factor that rewards agreement across links (fraction of total weight
# carrying elevated evidence) and penalizes disagreement.
AGGREGATION_TOP_K = 5
ELEVATED_RAW = 0.3
CORROBORATION_WEIGHT = 0.25
CORROBORATION_BOOST = 0.35
# Evidence freshness: a feature describes the frame that produced it, so
# once carried forward its weight is 1.0 until EVIDENCE_FRESH_SECONDS,
# decays linearly to 0 at EVIDENCE_MAX_AGE_SECONDS, and the link is then
# omitted from the evidence pool entirely (an expired link is not
# coverage). Both are AggregateTuning fields for validation sweeps.
EVIDENCE_FRESH_SECONDS = 90.0
EVIDENCE_MAX_AGE_SECONDS = 600.0
INVALID_FLAGS = frozenset({"stale", "malformed", "discontinuous", "missing",
                           "duplicate_or_old", "no_new_frame", "counter_reset",
                           "baseline_shift_accepted", "no_rssi",
                           "signal_unit_changed", "topology_changed",
                           "baseline_learning", "high_link_error_rate",
                           "low_data_quality"})


def _finite(x: object) -> float | None:
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return None
    try:
        value = float(x)
    except OverflowError:
        return None
    return value if isfinite(value) else None


def _topology_signature(meta: dict[str, Any]) -> tuple[Any, ...] | None:
    """Route identity of a link, or ``None`` when the source does not report it.

    All TOPOLOGY_KEYS fields must be present: a partially reported signature
    would flap on missing data and reset baselines spuriously. Observer-level
    fields are appended only when reported, so their late arrival causes at
    most one honest reset.
    """
    values = [meta.get(key) for key in TOPOLOGY_KEYS]
    if any(value is None for value in values):
        return None
    signature = tuple(values)
    observer = tuple(meta.get(key) for key in OBSERVER_TOPOLOGY_KEYS)
    if any(value is not None for value in observer):
        signature += observer
    return signature


def _link_health(metadata: dict[str, Any]) -> float | None:
    """Link quality factor from Thread error rates.

    ``frame_error_rate``/``message_error_rate`` are percentages of *sent*
    frames/messages that errored, averaged over roughly 128 frames
    (OpenThread ``OPENTHREAD_CONFIG_FRAME_TX_ERR_RATE_AVERAGING_WINDOW``).
    They react slowly and measure the observer->neighbor direction only, so
    they are usable as a coarse quality gate but never as a presence feature.
    """
    rates = [rate for key in ("frame_error_rate", "message_error_rate")
             if (rate := _finite(metadata.get(key))) is not None and 0 <= rate <= 100]
    return 1 - max(rates) / 100 if rates else None


def _mad_scale(values: Iterable[float]) -> float | None:
    """1.4826 * MAD, the robust standard-deviation estimate."""
    data = [v for x in values if (v := _finite(x)) is not None]
    if len(data) < 2:
        return None
    center = median(data)
    return MAD_SCALE * median(abs(x - center) for x in data)


def robust_mad(values: Iterable[float]) -> tuple[float | None, float | None]:
    data = [v for x in values if (v := _finite(x)) is not None]
    if not data:
        return None, None
    center = median(data)
    return center, median(abs(x - center) for x in data)


def _clip01(value: float) -> float:
    return min(1.0, max(0.0, value))


def _fisher_feature(p_values: list[float]) -> float | None:
    """Fisher's combined-probability feature in [0, 1].

    ``p_values`` are upper-tail probabilities (small = unusual). Returns
    ``1 - P(chi2_{2k} >= T)`` via the Wilson-Hilferty approximation, so a
    single mildly unusual feature stays weak while several agreeing
    features — or one extreme one — saturate the score.
    """
    if not p_values:
        return None
    k = len(p_values)
    stat = -2.0 * sum(log(max(p, 1e-12)) for p in p_values)
    df = 2.0 * k
    # Wilson-Hilferty: ((T/df)^(1/3) - (1 - 2/(9df))) / sqrt(2/(9df)) ~ N(0,1)
    z = ((stat / df) ** (1.0 / 3.0) - (1.0 - 2.0 / (9.0 * df))) / sqrt(2.0 / (9.0 * df))
    survival = 0.5 * erfc(z / sqrt(2.0))
    return _clip01(1.0 - survival)


def _frame_counter_value(raw: Any) -> int | None:
    """One frame counter as int, or ``None`` when absent/out of range."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    if isfinite(raw) and float(raw).is_integer() and 0 <= raw <= 0xFFFFFFFF:
        return int(raw)
    return None


@dataclass(frozen=True)
class LinkTuning:
    """Every tunable constant of the link-level pipeline.

    ``LinkProcessor(tuning=...)`` overrides the module defaults so
    validation scripts can sweep floors, windows and scales, and can
    ablate individual features via ``disabled_features`` (names match the
    keys of ``LinkState.features``: attenuation, motion, persistence,
    enhancement, divergence, traffic).
    """
    baseline_window: int = 60
    history_window: int = 12
    minimum_samples: int = MIN_BASELINE_SAMPLES
    deviation_floor: float = DEVIATION_FEATURE_FLOOR
    deviation_scale: float = DEVIATION_FEATURE_SCALE
    enhancement_floor: float = ENHANCEMENT_FEATURE_FLOOR
    enhancement_scale: float = ENHANCEMENT_FEATURE_SCALE
    unit_noise_floor: float | None = None
    noise_diff_window: int = NOISE_DIFF_WINDOW
    min_noise_diffs: int = MIN_NOISE_DIFFS
    link_shift_min_seconds: float = LINK_SHIFT_MIN_SECONDS
    link_shift_window: int = LINK_SHIFT_WINDOW
    link_shift_max_spread_sigma: float = LINK_SHIFT_MAX_SPREAD_SIGMA
    empty_feature_window: int = EMPTY_FEATURE_WINDOW
    min_empty_feature_samples: int = MIN_EMPTY_FEATURE_SAMPLES
    motion_window: int = MOTION_WINDOW
    motion_scale: float = MOTION_SCALE
    link_expiry_seconds: float = LINK_EXPIRY_SECONDS
    max_tracked_links: int = MAX_TRACKED_LINKS
    persistence_window: int = PERSISTENCE_WINDOW
    persistence_min_samples: int = PERSISTENCE_MIN_SAMPLES
    persistence_sigma: float = PERSISTENCE_SIGMA
    divergence_min_samples: int = DIVERGENCE_MIN_SAMPLES
    divergence_scale_mad: float = DIVERGENCE_SCALE_MAD
    divergence_floor_db: float = DIVERGENCE_FLOOR_DB
    traffic_rate_window: int = TRAFFIC_RATE_WINDOW
    traffic_min_samples: int = TRAFFIC_MIN_SAMPLES
    disabled_features: frozenset[str] = frozenset()


@dataclass(frozen=True)
class AggregateTuning:
    """Tunables of the path/room aggregation layer.

    ``common_mode=False`` disables leave-room-out common-mode rejection
    (used by ablation runs); ``disabled_features`` on ``LinkTuning``
    covers the per-link features.
    """
    top_k: int = AGGREGATION_TOP_K
    elevated_raw: float = ELEVATED_RAW
    corroboration_weight: float = CORROBORATION_WEIGHT
    corroboration_boost: float = CORROBORATION_BOOST
    common_mode_min_links: int = COMMON_MODE_MIN_LINKS
    common_mode_min_center: float = COMMON_MODE_MIN_CENTER
    min_room_paths: int = MIN_ROOM_PATHS
    breadth_damping: float = BREADTH_DAMPING
    common_mode: bool = True
    evidence_fresh_seconds: float = EVIDENCE_FRESH_SECONDS
    evidence_max_age_seconds: float = EVIDENCE_MAX_AGE_SECONDS


@dataclass
class LinkProcessor:
    baseline_window: int = 60
    history_window: int = 12
    minimum_samples: int = MIN_BASELINE_SAMPLES
    tuning: LinkTuning | None = None
    _baseline: dict[str, deque[float]] = field(init=False, repr=False, compare=False)
    _history: dict[str, deque[float]] = field(init=False, repr=False, compare=False)
    _diffs: dict[str, deque[float]] = field(init=False, repr=False, compare=False)
    _units: dict[str, str] = field(init=False, repr=False, compare=False)
    _topology: dict[str, tuple[Any, ...]] = field(init=False, repr=False, compare=False)
    _timestamps: dict[str, datetime] = field(init=False, repr=False, compare=False)
    _last_seen: dict[str, datetime] = field(init=False, repr=False, compare=False)
    _counters: dict[str, dict[str, int]] = field(init=False, repr=False, compare=False)
    _empty_features: dict[str, dict[str, deque[float]]] = field(init=False, repr=False, compare=False)
    _divergence_samples: dict[str, deque[float]] = field(init=False, repr=False, compare=False)
    _counter_samples: dict[str, deque] = field(init=False, repr=False, compare=False)
    _traffic_rates: dict[str, deque[float]] = field(init=False, repr=False, compare=False)
    _counter_channels: dict[str, str] = field(init=False, repr=False, compare=False)
    _shift_since: dict[str, datetime] = field(init=False, repr=False, compare=False)
    _last_purge: datetime | None = field(init=False, repr=False, compare=False)
    _tuning: LinkTuning = field(init=False, repr=False, compare=False)
    # link_id -> (combined feature, features tuple, frame stamp): the last
    # computed evidence, carried forward across ``no_new_frame`` polls.
    _evidence: dict[str, tuple[float, tuple[tuple[str, float], ...], datetime]] = field(
        init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        t = self.tuning or LinkTuning(
            baseline_window=self.baseline_window,
            history_window=self.history_window,
            minimum_samples=self.minimum_samples)
        self._tuning = t
        self.baseline_window = t.baseline_window
        self.history_window = t.history_window
        self.minimum_samples = t.minimum_samples
        if not 1 <= t.minimum_samples <= t.baseline_window or t.history_window < 2:
            raise ValueError("requires 1 <= minimum_samples <= baseline_window and history_window >= 2")
        self._baseline = defaultdict(lambda: deque(maxlen=t.baseline_window))
        self._history = defaultdict(lambda: deque(maxlen=t.history_window))
        self._diffs = defaultdict(lambda: deque(maxlen=t.noise_diff_window))
        self._units = {}
        self._topology = {}
        self._timestamps = {}
        self._last_seen = {}
        self._counters = {}
        self._empty_features = {}
        self._divergence_samples = defaultdict(lambda: deque(maxlen=t.empty_feature_window))
        # (stamp, counter) observations for the traffic rate; only the
        # previous observation is needed, so a depth of 2 suffices.
        self._counter_samples = defaultdict(lambda: deque(maxlen=2))
        self._traffic_rates = defaultdict(lambda: deque(maxlen=t.traffic_rate_window))
        self._counter_channels = {}
        self._shift_since = {}
        self._last_purge = None
        self._evidence = {}

    def forget(self, link_id: str) -> None:
        for store in (self._baseline, self._history, self._diffs, self._empty_features,
                      self._divergence_samples, self._counters, self._shift_since,
                      self._units, self._topology, self._counter_samples,
                      self._traffic_rates, self._counter_channels):
            store.pop(link_id, None)
        self._timestamps.pop(link_id, None)
        self._last_seen.pop(link_id, None)
        self._evidence.pop(link_id, None)

    @property
    def tracked_links(self) -> int:
        return len(self._timestamps)

    def _state(self, link: str) -> LinkState:
        history = self._history.get(link, ())
        center, spread = robust_mad(self._baseline.get(link, ()))
        latest = history[-1] if history else None
        return LinkState(link, len(history), center, spread, latest,
                         None, 1.0, None, None, ())

    def _purge(self, now) -> None:
        """Drop expired links and enforce the LRU cap (throttled)."""
        last = self._last_purge
        if last is not None and now is not None and (now - last).total_seconds() < _PURGE_INTERVAL_SECONDS:
            return
        self._last_purge = now
        t = self._tuning
        expired = [link for link, seen in self._last_seen.items()
                   if now is not None and (now - seen).total_seconds() > t.link_expiry_seconds]
        for link in expired:
            self.forget(link)
        while len(self._timestamps) > t.max_tracked_links:
            oldest = min(self._timestamps, key=lambda k: self._last_seen.get(k, self._timestamps[k]))
            self.forget(oldest)

    def _counter_freshness(self, link: str, meta: dict[str, Any],
                           stamp: datetime,
                           previous_seen: datetime | None) -> str:
        """'new' | 'same' | 'reset' for this sample's frame counters/age."""
        # Every reported counter is evaluated independently: firmware that
        # leaves one field static must not veto the other. Any advancing
        # counter proves a new frame; any reset wins over 'new' because the
        # link's history can no longer be trusted.
        seen_counters = self._counters.setdefault(link, {})
        verdicts = []
        for kind in ("link_frame_counter", "mle_frame_counter"):
            counter = _frame_counter_value(meta.get(kind))
            if counter is None:
                continue
            previous = seen_counters.get(kind)
            if previous is None or counter > previous:
                verdicts.append("new")
            elif counter == previous:
                verdicts.append("same")
            else:
                verdicts.append("reset")
            seen_counters[kind] = counter
        if "reset" in verdicts:
            return "reset"
        if "new" in verdicts:
            return "new"
        # Counters unanimously claim 'same'. A *fresh* age can still prove a
        # new frame — firmware that leaves a counter field static must not
        # veto freshness forever — but a missing age must not fabricate one.
        age = _finite(meta.get("age_seconds"))
        age_says_new = (age is not None and previous_seen is not None
                        and stamp > previous_seen
                        and age < (stamp - previous_seen).total_seconds())
        if verdicts:
            return "new" if age_says_new else "same"
        # No counters reported at all: fall back to age versus the poll gap.
        # ``previous_seen`` must be the timestamp from *before* this sample,
        # not the stamp that was just stored — otherwise the comparison can
        # never hold and every poll would look fresh.
        if (age is not None and previous_seen is not None and stamp > previous_seen
                and age >= (stamp - previous_seen).total_seconds()):
            return "same"
        return "new"

    def _unit_and_value(self, sample: SignalSample, meta: dict[str, Any]) -> tuple[str | None, float | None]:
        """Pick the link's measurement channel and value.

        ``rssi_last`` (last-frame RSSI) is preferred for its speed;
        ``rssi_avg`` is used only when the link never reports last. LQI is
        deliberately not a channel (0..3 quantization, see module docs).
        """
        last = _finite(meta.get("last_rssi_dbm"))
        avg = _finite(meta.get("average_rssi_dbm"))
        if last is not None:
            return "rssi_last", last
        if avg is not None:
            return "rssi_avg", avg
        rssi = _finite(sample.rssi_dbm)
        if rssi is not None:
            # Direct samples without metadata are treated as last-frame —
            # the fast channel — and stay consistent across polls.
            return "rssi_last", rssi
        return None, None

    def _traffic_counter(self, link: str, meta: dict[str, Any]) -> int | None:
        """Counter value for the traffic feature on the link's chosen channel.

        One channel per link, picked like ``_unit_and_value`` prefers a
        measurement: ``link_frame_counter`` (frames the device received
        from that neighbor) wins over ``mle_frame_counter``. The choice is
        sticky — switching channels would mix two counters' cadences into
        one rate history — so a link that stops reporting its chosen
        channel yields no observation rather than silently switching.
        """
        channel = self._counter_channels.get(link)
        if channel is None:
            for candidate in ("link_frame_counter", "mle_frame_counter"):
                if _frame_counter_value(meta.get(candidate)) is not None:
                    channel = candidate
                    break
            if channel is None:
                return None
            self._counter_channels[link] = channel
        return _frame_counter_value(meta.get(channel))

    def _observe_traffic(self, link: str, meta: dict[str, Any],
                         stamp: datetime, freshness: str) -> None:
        """Store a counter observation and append its arrival rate.

        Only polls that prove a *new* frame (or the first observation after
        a counter reset, where the stores were just cleared) contribute:
        'same'-counter polls would append one ~0 rate per poll interval and
        drown the received-frame cadence this feature measures. The rate
        is ``delta_counter / delta_seconds`` against the previous stored
        observation, so a quiet gap surfaces as one low rate on the next
        advancing frame — the intended baseline — while bursts produce
        high rates. A counter that goes backwards without the freshness
        check flagging a reset restarts the cadence instead of emitting a
        bogus rate.
        """
        if freshness == "same":
            return
        counter = self._traffic_counter(link, meta)
        if counter is None:
            return
        samples = self._counter_samples[link]
        previous = samples[-1] if samples else None
        if previous is not None:
            prev_stamp, prev_counter = previous
            if counter == prev_counter:
                # Freshness was proven by the age fallback, not this
                # channel: no frames were counted here, so neither a rate
                # nor a new cadence anchor is produced.
                return
            dt = (stamp - prev_stamp).total_seconds()
            if counter < prev_counter or dt <= 0:
                samples.clear()
                self._traffic_rates[link].clear()
            else:
                self._traffic_rates[link].append((counter - prev_counter) / dt)
        samples.append((stamp, counter))

    def _sigma_noise(self, link: str, params: _UnitParams) -> float:
        t = self._tuning
        floor = t.unit_noise_floor if t.unit_noise_floor is not None else params.noise_floor
        diffs = list(self._diffs.get(link, ()))
        if len(diffs) < t.min_noise_diffs:
            return floor
        center = median(diffs)
        mad = median(abs(d - center) for d in diffs)
        return max(MAD_SCALE * mad / (2 ** 0.5), floor)

    def _raw_features(self, link: str, value: float, center: float,
                      sigma: float, meta: dict[str, Any]) -> dict[str, float]:
        """Uncalibrated per-link features in [0, 1], before empty-ranking."""
        t = self._tuning
        raws: dict[str, float] = {}
        deviation = (value - center) / sigma
        attenuation = max(0.0, -deviation)
        raws["attenuation"] = _clip01((attenuation - t.deviation_floor)
                                      / (t.deviation_scale - t.deviation_floor))
        enhancement = max(0.0, deviation)
        raws["enhancement"] = _clip01((enhancement - t.enhancement_floor)
                                      / (t.enhancement_scale - t.enhancement_floor))
        history = list(self._history.get(link, ()))
        recent = history[-t.motion_window:]
        if len(recent) >= 2:
            spread = MAD_SCALE * (median(abs(v - median(recent)) for v in recent) or 0.0)
            # Ratio minus one, scaled: quantisation jitter keeps the ratio
            # near 1, so only a clear excess over the link's noise scale
            # produces evidence. motion_scale widens the dead zone so a
            # single unlucky window cannot saturate the feature.
            raws["motion"] = _clip01((spread / sigma - 1.0) / t.motion_scale)
        if (center is not None and len(self._history.get(link, ())) >= t.persistence_min_samples):
            window = history[-t.persistence_window:]
            hits = sum(1 for v in window if v < center - t.persistence_sigma * sigma)
            raws["persistence"] = hits / len(window)
        last = _finite(meta.get("last_rssi_dbm"))
        average = _finite(meta.get("average_rssi_dbm"))
        if last is not None and average is not None and -150 <= last <= 20 and -150 <= average <= 20:
            gap = abs(last - average)
            samples = list(self._divergence_samples.get(link, ()))
            if len(samples) >= t.divergence_min_samples:
                med = median(samples)
                mad = MAD_SCALE * (median(abs(s - med) for s in samples) or 0.0)
                denom = max(t.divergence_scale_mad * mad, t.divergence_floor_db)
                raws["divergence"] = _clip01((gap - med) / denom)
        rates = list(self._traffic_rates.get(link, ()))
        if rates and len(rates) >= t.traffic_min_samples:
            latest_rate = rates[-1]
            center_rate = median(rates)
            mad = median(abs(r - center_rate) for r in rates) or 0.0
            # One-sided positive deviation of the newest interval's rate
            # against the link's own rate distribution, mapped through the
            # shared deviation floor/scale like attenuation. The scale
            # floor (fraction of the rate level itself) keeps a perfectly
            # periodic counter — MAD = 0 — from saturating on jitter.
            denom = max(MAD_SCALE * mad,
                        TRAFFIC_SCALE_FRACTION * max(center_rate, latest_rate),
                        1e-9)
            z = max(0.0, (latest_rate - center_rate) / denom)
            raws["traffic"] = _clip01((z - t.deviation_floor)
                                      / (t.deviation_scale - t.deviation_floor))
        for name in t.disabled_features:
            raws.pop(name, None)
        return raws

    def _calibrated_features(self, link: str, raws: dict[str, float]) -> dict[str, float]:
        """Map each raw feature against the link's own empty distribution.

        Result is an upper-tail exceedance score: ~0 for values typical of
        the empty reference, ->1 for values beyond everything observed
        empty. With too little empty history the raw mapped value is used
        (documented cold-start fallback).
        """
        store = self._empty_features.get(link, {})
        calibrated: dict[str, float] = {}
        for name, raw in raws.items():
            dist = store.get(name)
            if dist is not None and len(dist) >= self._tuning.min_empty_feature_samples:
                exceed = sum(1 for e in dist if e >= raw)
                p = (exceed + 1) / (len(dist) + 2)
                calibrated[name] = 1.0 - p
            else:
                calibrated[name] = raw
        return calibrated

    def _record_empty_features(self, link: str, raws: dict[str, float]) -> None:
        store = self._empty_features.setdefault(link, {})
        for name, raw in raws.items():
            store.setdefault(name, deque(maxlen=self._tuning.empty_feature_window)).append(raw)

    def _maybe_accept_shift(self, link: str, value: float, center: float,
                            sigma: float, stamp, in_band: bool) -> bool:
        """Heuristic permanent-shift acceptance (see LINK_SHIFT_* comment)."""
        t = self._tuning
        since = self._shift_since.get(link)
        if in_band:
            self._shift_since.pop(link, None)
            return False
        if since is None:
            self._shift_since[link] = stamp
            return False
        if (stamp - since).total_seconds() < t.link_shift_min_seconds:
            return False
        history = list(self._history.get(link, ()))
        recent = history[-t.link_shift_window:]
        if len(recent) < 2:
            return False
        # All recent values must sit on the same side of the center and be
        # tightly clustered — the signature of a static environment, not a
        # moving body.
        side = 1 if value > center else -1
        if any((v - center) * side <= 0 for v in recent):
            self._shift_since.pop(link, None)
            return False
        spread = MAD_SCALE * (median(abs(v - median(recent)) for v in recent) or 0.0)
        if spread > t.link_shift_max_spread_sigma * sigma:
            return False
        baseline = self._baseline[link]
        baseline.clear()
        baseline.extend(recent[-self.baseline_window:])
        self._shift_since.pop(link, None)
        return True

    def add(self, sample: SignalSample) -> LinkState:
        link = sample.link_id
        stamp = sample.timestamp
        flags = list(sample.quality_flags)
        meta = sample.metadata or {}
        previous = self._timestamps.get(link)
        previous_seen = self._last_seen.get(link)
        if stamp.utcoffset() is None:
            flags.append("malformed")
        elif previous is not None and stamp <= previous:
            flags.append("duplicate_or_old")
        if INVALID_FLAGS.intersection(flags):
            return LinkState(link, len(self._history.get(link, ())), None, None, None,
                             None, 0.0, None, stamp, tuple(dict.fromkeys(flags)))
        assert stamp.utcoffset() is not None
        self._timestamps[link] = stamp
        self._last_seen[link] = stamp
        self._purge(stamp)

        health = _link_health(meta)
        quality = health if health is not None else 1.0

        # --- freshness: only newly received frames may produce features ---
        freshness = self._counter_freshness(link, meta, stamp, previous_seen)
        if freshness == "reset":
            flags.append("counter_reset")
            self._history[link].clear()
            self._diffs[link].clear()
            self._evidence.pop(link, None)
            self._counter_samples.pop(link, None)
            self._traffic_rates.pop(link, None)
        # Frame-counter cadence feeds the traffic feature; runs before the
        # 'same' early return is irrelevant ('same' polls are skipped
        # inside) but must run after the reset clears above.
        self._observe_traffic(link, meta, stamp, freshness)
        if freshness == "same":
            flags.append("no_new_frame")
            state = self._state(link)
            evidence = self._evidence.get(link)
            if evidence is None:
                return LinkState(link, state.sample_count, state.baseline,
                                 state.median_absolute_deviation, state.latest_value,
                                 None, 1.0, None, stamp, tuple(dict.fromkeys(flags)))
            # Carry the last measured frame's feature forward: it is
            # evidence about that frame, not a new measurement, so it is
            # flagged and keeps the frame's original timestamp for decay.
            feature, features, feature_at = evidence
            return LinkState(link, state.sample_count, state.baseline,
                             state.median_absolute_deviation, state.latest_value,
                             None, quality, feature, stamp,
                             tuple(dict.fromkeys([*flags, "carried_evidence"])),
                             features=features, feature_at=feature_at)

        if quality < 0.5:
            flags.extend(("high_link_error_rate", "low_data_quality"))
            return LinkState(link, len(self._history.get(link, ())), None, None, None,
                             None, quality, None, stamp, tuple(dict.fromkeys(flags)))

        unit, value = self._unit_and_value(sample, meta)
        if unit is None or value is None:
            flags.append("no_rssi")
            return LinkState(link, len(self._history.get(link, ())), None, None, None,
                             None, quality, None, stamp, tuple(dict.fromkeys(flags)))

        baseline, history, diffs = self._baseline[link], self._history[link], self._diffs[link]
        params = UNIT_PARAMS[unit]
        if self._units.get(link) not in (unit, None):
            baseline.clear()
            history.clear()
            diffs.clear()
            self._empty_features.pop(link, None)
            self._divergence_samples.pop(link, None)
            self._counter_samples.pop(link, None)
            self._traffic_rates.pop(link, None)
            self._counter_channels.pop(link, None)
            self._evidence.pop(link, None)
            flags.append("signal_unit_changed")
        self._units[link] = unit
        signature = _topology_signature(meta)
        if signature is not None:
            previous_signature = self._topology.get(link)
            if previous_signature is not None and signature != previous_signature:
                baseline.clear()
                history.clear()
                diffs.clear()
                self._empty_features.pop(link, None)
                self._divergence_samples.pop(link, None)
                self._counter_samples.pop(link, None)
                self._traffic_rates.pop(link, None)
                self._counter_channels.pop(link, None)
                self._evidence.pop(link, None)
                flags.append("topology_changed")
                self._topology[link] = signature
                # The measured radio path just changed, so no feature from
                # this sample is meaningful; the link re-learns its baseline.
                return LinkState(link, 0, None, None, value, None, quality,
                                 None, stamp, tuple(dict.fromkeys(flags)))
            self._topology[link] = signature

        # Noise from diffs of consecutive new values: robust to permanent
        # level shifts because a jump contributes exactly one large diff.
        if history:
            diffs.append(value - history[-1])
        sigma_noise = self._sigma_noise(link, params)

        center, spread = robust_mad(baseline)
        ready = center is not None and len(baseline) >= self.minimum_samples
        if not ready:
            flags.append("baseline_learning")
        history.append(value)

        deviation = None
        raws: dict[str, float] = {}
        admitted = True
        # Noise scale = max(diff-based sigma, spread of the admitted level
        # baseline). The diff estimate alone is bistable on quantised
        # jitter; the baseline spread is stable because only in-band samples
        # enter it and presence-driven outliers cannot inflate it.
        sigma = max(sigma_noise, MAD_SCALE * (spread or 0.0), params.noise_floor)
        if ready:
            assert center is not None
            deviation = (value - center) / sigma
            in_band = abs(value - center) <= BASELINE_ADMISSION_DEVIATION * sigma
            admitted = in_band
            if not in_band:
                shifted = self._maybe_accept_shift(link, value, center, sigma, stamp, in_band=False)
                if shifted:
                    flags.append("baseline_shift_accepted")
                    admitted = True
                    center, spread = robust_mad(baseline)
                    ready = center is not None and len(baseline) >= self.minimum_samples
                    if ready and center is not None:
                        sigma = max(self._sigma_noise(link, params),
                                    MAD_SCALE * (spread or 0.0), params.noise_floor)
                        deviation = (value - center) / sigma
            if ready and center is not None:
                raws = self._raw_features(link, value, center, sigma, meta)

        if raws:
            calibrated = self._calibrated_features(link, raws)
        else:
            calibrated = {}
        if admitted and ready:
            self._record_empty_features(link, raws)
        # Divergence samples accumulate for every new measurement with both
        # RSSI fields — it is a link property, recorded even out-of-band.
        last = _finite(meta.get("last_rssi_dbm"))
        average = _finite(meta.get("average_rssi_dbm"))
        if last is not None and average is not None and -150 <= last <= 20 and -150 <= average <= 20:
            self._divergence_samples[link].append(abs(last - average))

        combined: float | None = None
        feature_items: list[tuple[str, float]] = []
        if ready and calibrated:
            # Fisher combination: T = -2 * sum(ln p_i) is chi-square with
            # 2k degrees of freedom under independence; the feature is the
            # complement of its survival probability, evaluated with the
            # Wilson-Hilferty normal approximation (accurate to ~1% for the
            # df range here). Unlike a product of p-values this does not
            # let one moderately unusual feature dominate.
            tail = [max(1e-9, min(1.0, 1.0 - cal)) for cal in calibrated.values()]
            combined = _fisher_feature(tail)
            feature_items = sorted((name, round(cal, 4)) for name, cal in calibrated.items())
            for name, cal in calibrated.items():
                if cal > 0:
                    flags.append(f"feature_{name}")
        # Baseline admission: in-band samples, every sample while learning,
        # and accepted shifts enter the level baseline. Sustained
        # out-of-band samples (likely presence) never do.
        if admitted:
            baseline.append(value)

        # The feature describes the *frame*, not the poll: when the neighbor
        # row reports how old that frame is, the evidence timestamp is the
        # frame's receipt time so freshness decay measures true measurement
        # age rather than time since we happened to poll.
        frame_age = _finite(meta.get("age_seconds"))
        frame_at = (stamp - timedelta(seconds=frame_age)
                    if frame_age is not None and frame_age >= 0 else stamp)
        if combined is not None:
            self._evidence[link] = (combined, tuple(feature_items), frame_at)
        return LinkState(link, len(history), center, spread, value, deviation, quality,
                         combined, stamp, tuple(dict.fromkeys(flags)),
                         features=tuple(feature_items),
                         feature_at=frame_at if combined is not None else None)


def _weight(x: object) -> float:
    try:
        value = float(x) if isinstance(x, (int, float, str)) and not isinstance(x, bool) else 1.0
    except (ValueError, OverflowError):
        return 1.0
    return min(1.0, max(0.0, value)) if isfinite(value) else 1.0


def _evidence_freshness_weight(state: LinkState,
                               tuning: AggregateTuning) -> float:
    """Decay weight for a link's evidence based on its frame age.

    ``1.0`` while the underlying frame is fresh (or ``feature_at`` is
    unknown), linear decay to ``0.0`` at ``evidence_max_age_seconds``.
    """
    fresh = min(tuning.evidence_fresh_seconds, tuning.evidence_max_age_seconds)
    span = tuning.evidence_max_age_seconds - fresh
    if state.feature_at is None or state.updated_at is None:
        return 1.0
    try:
        age = (state.updated_at - state.feature_at).total_seconds()
    except TypeError:
        return 1.0
    if age <= fresh:
        return 1.0
    if span <= 0 or age > tuning.evidence_max_age_seconds:
        return 0.0
    return (tuning.evidence_max_age_seconds - age) / span


def _link_evidence_raws(states: Iterable[LinkState],
                        tuning: AggregateTuning | None = None) -> dict[str, float]:
    """Newest raw evidence (feature * quality) per link, capped at 0.95.

    A feature describes the frame that produced it, so evidence is weighted
    by ``updated_at - feature_at``: full weight until
    ``evidence_fresh_seconds``, linear decay to ``evidence_max_age_seconds``,
    then the link is omitted entirely — an expired link is not coverage.
    ``feature_at=None`` (or an uncomputable age) is treated as fresh.
    """
    t = tuning or AggregateTuning()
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
        raw = min(0.95, feature * quality) * _evidence_freshness_weight(state, t)
        if raw > 0:
            raws[state.link_id] = raw
    return raws


def _common_mode_adjustments(raws: dict[str, float],
                             room_links: set[str],
                             tuning: AggregateTuning | None = None) -> dict[str, float] | None:
    """Leave-room-out common-mode rejection for one room's links.

    The network-wide median is computed *without* the considered room's own
    paths — otherwise a large occupied room would subtract its own evidence.
    ``common_mode_min_links`` therefore refers to the remaining pool. Returns
    ``{link: adjusted}`` for the room's links, or ``None`` when the pool is
    too small or the common level is noise-like.
    """
    t = tuning or AggregateTuning()
    pool = [raw for link, raw in raws.items() if link not in room_links]
    if len(pool) < t.common_mode_min_links:
        return None
    center = median(pool)
    if center is None or center < t.common_mode_min_center:
        return None
    return {link: max(0.0, raw - center)
            for link, raw in raws.items() if link in room_links}


def group_link_paths(
    states: Iterable[LinkState],
    endpoints: Mapping[str, tuple[str, str] | None] | None = None,
) -> tuple[list[LinkState], dict[str, tuple[str, ...]]]:
    """Merge directed links measuring the same physical path into one evidence.

    ``endpoints`` maps link_id -> ``(ext_a, ext_b)`` canonical ExtAddresses in
    any order (observer and neighbor). A link A->B and its reverse B->A share
    the unordered pair, so both directions become a single path whose feature
    is the *mean* of the directions' calibrated features — mean rather than
    max because the directions are strongly correlated measurements of one
    physical path, and max would let a single noisy direction dominate.
    Quality is averaged the same way; ``updated_at`` is the newest member's.

    Links without resolvable endpoints stay singleton paths under their own
    link_id, so room mappings and weights keep working unchanged. Returns
    ``(path_states, members)``: synthetic path LinkStates plus
    ``path link_id -> member link_ids``.
    """
    ends = endpoints or {}
    groups: dict[tuple[str, ...], list[LinkState]] = {}
    order: list[tuple[str, ...]] = []
    for state in states:
        pair = ends.get(state.link_id)
        key = ("path", *sorted(pair)) if pair is not None else ("link", state.link_id)
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(state)
    path_states: list[LinkState] = []
    members: dict[str, tuple[str, ...]] = {}
    for key in order:
        group = groups[key]
        ids = tuple(s.link_id for s in group)
        if key[0] == "link":
            path_states.append(group[0])
            members[group[0].link_id] = ids
            continue
        feats = [s.feature for s in group if s.feature is not None]
        quals = [s.quality for s in group]
        feature = (sum(feats) / len(feats)) if feats else None
        quality = (sum(quals) / len(quals)) if quals else 0.0
        newest = max(group, key=lambda s: s.updated_at or datetime.min.replace(tzinfo=timezone.utc))
        feature_ats = [s.feature_at for s in group if s.feature_at is not None]
        # A path is only as fresh as its stalest direction.
        feature_at = min(feature_ats) if feature_ats else None
        baselines = [s.baseline for s in group if s.baseline is not None]
        mads = [s.median_absolute_deviation for s in group
                if s.median_absolute_deviation is not None]
        path_id = "path-" + sha256("\x00".join(key[1:]).encode()).hexdigest()[:12]
        flags = tuple(dict.fromkeys(flag for s in group for flag in s.flags))
        path_states.append(LinkState(
            path_id, sum(s.sample_count for s in group),
            median(baselines) if baselines else None,
            median(mads) if mads else None,
            newest.latest_value, None, quality, feature, newest.updated_at, flags,
            feature_at=feature_at))
        members[path_id] = ids
    return path_states, members


def aggregate_links(states: Iterable[LinkState], link_rooms: dict[str, str],
                    *, link_weights: dict[Any, float] | None = None,
                    link_extra_rooms: dict[str, tuple[str, ...]] | None = None,
                    link_endpoints: dict[str, tuple[str, str] | None] | None = None,
                    tuning: AggregateTuning | None = None) -> dict[str, RoomState]:
    t = tuning or AggregateTuning()
    states = list(states)
    path_states, members = group_link_paths(states, link_endpoints)
    raws = _link_evidence_raws(path_states, t)
    grouped: dict[str, list[LinkState]] = defaultdict(list)
    extras, weights = link_extra_rooms or {}, link_weights or {}
    for link in path_states:
        member_ids = (link.link_id, *members.get(link.link_id, ()))
        room_ids: list[str] = []
        for member in member_ids:
            for room in (link_rooms.get(member), *extras.get(member, ())):
                if room and room not in room_ids:
                    room_ids.append(room)
        for room in room_ids:
            grouped[room].append(link)
    result = {}
    for room, links in grouped.items():
        room_link_ids = {s.link_id for s in links}
        adjustments = (_common_mode_adjustments(raws, room_link_ids, t)
                       if t.common_mode else None)
        result[room] = infer_shadow_occupancy(room, links,
                    link_weights={s.link_id: _weight(weights.get((room, s.link_id), weights.get(s.link_id, 1))) for s in links},
                    raw_adjustments=adjustments, tuning=t)
    return result


def infer_shadow_occupancy(room_id: str, links: Iterable[LinkState], *,
                           link_weights: dict[str, float] | None = None,
                           raw_adjustments: dict[str, float] | None = None,
                           tuning: AggregateTuning | None = None) -> RoomState:
    """Top-k mean of observed evidence. Zero is observed; absent is not zero.

    This function emits *evidence only*: ``probability`` is the aggregated
    score and ``label`` is always ``"evidence_only"`` — the occupied/clear
    decision belongs solely to ``RoomPresenceModel``, which applies its own
    calibrated threshold, hysteresis and references.
    """
    weights = link_weights or {}
    t = tuning or AggregateTuning()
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
        freshness = _evidence_freshness_weight(state, t)
        if freshness <= 0:
            continue
        raw = min(0.95, feature * quality) * freshness
        if raw_adjustments is not None:
            adjusted = _finite(raw_adjustments.get(state.link_id))
            if adjusted is not None:
                raw = min(0.95, max(0.0, adjusted))
        usable.append((state, quality, raw, raw * weight, weight))
    if not usable:
        return RoomState(room_id, None, "unknown", "unavailable", 0, 0.0, None,
                         ("no_usable_signal_features",))
    ranked = sorted(usable, key=lambda x: (-x[3], x[0].link_id))[:t.top_k]
    top_mean = sum(x[3] for x in ranked) / len(ranked)
    total_weight = sum(x[4] for x in usable)
    elevated_weight = sum(x[4] for x in usable if x[2] >= t.elevated_raw)
    corroboration = min(1.0, elevated_weight / (t.corroboration_weight * total_weight))
    score = top_mean * ((1 - t.corroboration_boost) + t.corroboration_boost * corroboration)
    quality = sum(x[1] for x in usable) / len(usable)
    latest = max(x[0].updated_at for x in usable if x[0].updated_at is not None)
    top = tuple((x[0].link_id, round(x[3], 4)) for x in ranked if x[3] > 0)
    raw_evidence = tuple((x[0].link_id, round(x[2], 4))
                         for x in sorted(usable, key=lambda x: x[0].link_id)[:128])
    evidence = ["shadow_occupancy_heuristic"]
    if raw_adjustments is not None:
        evidence.append("common_mode_rejected")
    if corroboration < 1.0:
        evidence.append("weak_link_corroboration")
    # Breadth gate: fewer than min_room_paths physical paths cannot
    # corroborate the room, so the score is damped and confidence is low
    # regardless of how strong the single path's evidence looks.
    breadth_limited = len(usable) < t.min_room_paths
    if breadth_limited:
        score *= t.breadth_damping
        evidence.append("insufficient_path_breadth")
    return RoomState(room_id, round(score, 4), "evidence_only",
                     "low" if breadth_limited or quality < 0.6 else "heuristic",
                     len(usable), round(quality, 4), latest, tuple(evidence), top, raw_evidence)
