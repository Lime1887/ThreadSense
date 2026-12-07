"""Bounded RF link features and shadow-room aggregation.

Data-level rules implemented here (see docs/signal_model.md):

- Only *new* frames produce features: the link/mle frame counter is the
  primary freshness signal, ``age_seconds`` the fallback. Repeated polls
  that report the same counter yield ``no_new_frame`` and contribute
  nothing to history, baseline or features.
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
  (last-vs-average RSSI gap, per-link normalized) and persistence
  (one-sided). Each is calibrated against the link's own empty
  distribution before combination (Fisher-style product of p-values).
"""
from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime
from math import erfc, isfinite, log, sqrt
from statistics import median
from typing import Any, Iterable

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


def _frame_counter(meta: dict[str, Any]) -> tuple[str | None, int | None]:
    """Preferred freshness counter: link frame counter, else MLE counter."""
    for key in ("link_frame_counter", "mle_frame_counter"):
        raw = meta.get(key)
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            continue
        if isfinite(raw) and float(raw).is_integer() and 0 <= raw <= 0xFFFFFFFF:
            return key, int(raw)
    return None, None


@dataclass
class LinkProcessor:
    baseline_window: int = 60
    history_window: int = 12
    minimum_samples: int = MIN_BASELINE_SAMPLES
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
    _shift_since: dict[str, datetime] = field(init=False, repr=False, compare=False)
    _last_purge: datetime | None = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not 1 <= self.minimum_samples <= self.baseline_window or self.history_window < 2:
            raise ValueError("requires 1 <= minimum_samples <= baseline_window and history_window >= 2")
        self._baseline = defaultdict(lambda: deque(maxlen=self.baseline_window))
        self._history = defaultdict(lambda: deque(maxlen=self.history_window))
        self._diffs = defaultdict(lambda: deque(maxlen=NOISE_DIFF_WINDOW))
        self._units = {}
        self._topology = {}
        self._timestamps = {}
        self._last_seen = {}
        self._counters = {}
        self._empty_features = {}
        self._divergence_samples = defaultdict(lambda: deque(maxlen=EMPTY_FEATURE_WINDOW))
        self._shift_since = {}
        self._last_purge = None

    def forget(self, link_id: str) -> None:
        for store in (self._baseline, self._history, self._diffs, self._empty_features,
                      self._divergence_samples, self._counters, self._shift_since,
                      self._units, self._topology):
            store.pop(link_id, None)
        self._timestamps.pop(link_id, None)
        self._last_seen.pop(link_id, None)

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
        expired = [link for link, seen in self._last_seen.items()
                   if now is not None and (now - seen).total_seconds() > LINK_EXPIRY_SECONDS]
        for link in expired:
            self.forget(link)
        while len(self._timestamps) > MAX_TRACKED_LINKS:
            oldest = min(self._timestamps, key=lambda k: self._last_seen.get(k, self._timestamps[k]))
            self.forget(oldest)

    def _counter_freshness(self, link: str, meta: dict[str, Any], stamp: datetime) -> str:
        """'new' | 'same' | 'reset' for this sample's frame counters/age."""
        kind, counter = _frame_counter(meta)
        seen_counters = self._counters.setdefault(link, {})
        previous = seen_counters.get(kind) if kind else None
        if kind is not None and counter is not None:
            if previous is None:
                seen_counters[kind] = counter
                return "new"
            if counter == previous:
                return "same"
            if counter < previous:
                seen_counters[kind] = counter
                return "reset"
            seen_counters[kind] = counter
            return "new"
        # No usable counter on this sample: fall back to age vs. poll gap.
        age = _finite(meta.get("age_seconds"))
        previous_seen = self._last_seen.get(link)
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

    def _sigma_noise(self, link: str, params: _UnitParams) -> float:
        diffs = list(self._diffs.get(link, ()))
        if len(diffs) < MIN_NOISE_DIFFS:
            return params.noise_floor
        center = median(diffs)
        mad = median(abs(d - center) for d in diffs)
        return max(MAD_SCALE * mad / (2 ** 0.5), params.noise_floor)

    def _raw_features(self, link: str, value: float, center: float,
                      sigma: float, meta: dict[str, Any]) -> dict[str, float]:
        """Uncalibrated per-link features in [0, 1], before empty-ranking."""
        raws: dict[str, float] = {}
        deviation = (value - center) / sigma
        attenuation = max(0.0, -deviation)
        raws["attenuation"] = _clip01((attenuation - DEVIATION_FEATURE_FLOOR)
                                      / (DEVIATION_FEATURE_SCALE - DEVIATION_FEATURE_FLOOR))
        enhancement = max(0.0, deviation)
        raws["enhancement"] = _clip01((enhancement - ENHANCEMENT_FEATURE_FLOOR)
                                      / (ENHANCEMENT_FEATURE_SCALE - ENHANCEMENT_FEATURE_FLOOR))
        history = list(self._history.get(link, ()))
        recent = history[-MOTION_WINDOW:]
        if len(recent) >= 2:
            spread = MAD_SCALE * (median(abs(v - median(recent)) for v in recent) or 0.0)
            # Ratio minus one, scaled: quantisation jitter keeps the ratio
            # near 1, so only a clear excess over the link's noise scale
            # produces evidence. MOTION_SCALE widens the dead zone so a
            # single unlucky window cannot saturate the feature.
            raws["motion"] = _clip01((spread / sigma - 1.0) / MOTION_SCALE)
        if (center is not None and len(self._history.get(link, ())) >= PERSISTENCE_MIN_SAMPLES):
            window = history[-PERSISTENCE_WINDOW:]
            hits = sum(1 for v in window if v < center - PERSISTENCE_SIGMA * sigma)
            raws["persistence"] = hits / len(window)
        last = _finite(meta.get("last_rssi_dbm"))
        average = _finite(meta.get("average_rssi_dbm"))
        if last is not None and average is not None and -150 <= last <= 20 and -150 <= average <= 20:
            gap = abs(last - average)
            samples = list(self._divergence_samples.get(link, ()))
            if len(samples) >= DIVERGENCE_MIN_SAMPLES:
                med = median(samples)
                mad = MAD_SCALE * (median(abs(s - med) for s in samples) or 0.0)
                denom = max(DIVERGENCE_SCALE_MAD * mad, DIVERGENCE_FLOOR_DB)
                raws["divergence"] = _clip01((gap - med) / denom)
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
            if dist is not None and len(dist) >= MIN_EMPTY_FEATURE_SAMPLES:
                exceed = sum(1 for e in dist if e >= raw)
                p = (exceed + 1) / (len(dist) + 2)
                calibrated[name] = 1.0 - p
            else:
                calibrated[name] = raw
        return calibrated

    def _record_empty_features(self, link: str, raws: dict[str, float]) -> None:
        store = self._empty_features.setdefault(link, {})
        for name, raw in raws.items():
            store.setdefault(name, deque(maxlen=EMPTY_FEATURE_WINDOW)).append(raw)

    def _maybe_accept_shift(self, link: str, value: float, center: float,
                            sigma: float, stamp, in_band: bool) -> bool:
        """Heuristic permanent-shift acceptance (see LINK_SHIFT_* comment)."""
        since = self._shift_since.get(link)
        if in_band:
            self._shift_since.pop(link, None)
            return False
        if since is None:
            self._shift_since[link] = stamp
            return False
        if (stamp - since).total_seconds() < LINK_SHIFT_MIN_SECONDS:
            return False
        history = list(self._history.get(link, ()))
        recent = history[-LINK_SHIFT_WINDOW:]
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
        if spread > LINK_SHIFT_MAX_SPREAD_SIGMA * sigma:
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
        freshness = self._counter_freshness(link, meta, stamp)
        if freshness == "same":
            flags.append("no_new_frame")
            state = self._state(link)
            return LinkState(link, state.sample_count, state.baseline,
                             state.median_absolute_deviation, state.latest_value,
                             None, 1.0, None, stamp, tuple(dict.fromkeys(flags)))
        if freshness == "reset":
            flags.append("counter_reset")
            self._history[link].clear()
            self._diffs[link].clear()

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

        return LinkState(link, len(history), center, spread, value, deviation, quality,
                         combined, stamp, tuple(dict.fromkeys(flags)),
                         features=tuple(feature_items))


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
                    *, occupied_threshold: float = 0.55, link_weights: dict[Any, float] | None = None,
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
    ranked = sorted(usable, key=lambda x: (-x[3], x[0].link_id))[:5]
    top_mean = sum(x[3] for x in ranked) / len(ranked)
    total_weight = sum(x[4] for x in usable)
    elevated_weight = sum(x[4] for x in usable if x[2] >= 0.3)
    corroboration = min(1.0, elevated_weight / (0.25 * total_weight))
    score = top_mean * (1 - 0.35 + 0.35 * corroboration)
    quality = sum(x[1] for x in usable) / len(usable)
    threshold = _finite(occupied_threshold)
    threshold = max(0.05, min(0.95, threshold if threshold is not None else 0.55))
    latest = max(x[0].updated_at for x in usable if x[0].updated_at is not None)
    top = tuple((x[0].link_id, round(x[3], 4)) for x in ranked if x[3] > 0)
    raw_evidence = tuple((x[0].link_id, round(x[2], 4))
                         for x in sorted(usable, key=lambda x: x[0].link_id)[:128])
    evidence = ["shadow_occupancy_heuristic"]
    if raw_adjustments is not None:
        evidence.append("common_mode_rejected")
    if corroboration < 1.0:
        evidence.append("weak_link_corroboration")
    return RoomState(room_id, round(score, 4), "occupied" if score >= threshold else "clear",
                     "low" if len(usable) < 2 or quality < 0.6 else "heuristic",
                     len(usable), round(quality, 4), latest, tuple(evidence), top, raw_evidence)
