"""Per-room presence model: adaptive baselines + robust deviation scoring.

Heuristic, versioned and Home-Assistant-free. The model learns robust
baseline distributions (median + MAD) of the room aggregate score:

- an *empty* baseline, collected only during explicit user-declared capture;
  a ready baseline may then be adapted by conservative drift tracking,
- an optional *occupied* reference, collected only through an explicit
  user-declared capture while the room is occupied.

Scoring compares the current value against whichever references exist.
It never learns from its own label and never fabricates data: without
enough baseline it reports ``learning``/``unknown``.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import math

# v5: empirical CDF scoring on stored reference samples, label hysteresis and
# capture-learned per-link evidence weights — stored v4 baselines are reset
# on load because the score distribution changed.
# v4: link-scope-weighted room aggregation and top-links mean scoring —
# stored v3 baselines are reset on load because the aggregate score
# distribution changed.
# v3: symmetric drift-tracking band.
MODEL_VERSION = "room-presence-v5"
DEFAULT_BASELINE_WINDOW = 120
DEFAULT_MIN_BASELINE = 30
DEFAULT_QUALITY_GATE = 0.5
DEFAULT_STALE_AFTER = 10
DEFAULT_HYSTERESIS_POLLS = 3
# Empirical scoring maps the baseline CDF through a logit and keeps the
# same -1 offset the robust-SD scoring used, so a value at the empty
# baseline median still scores ~0.27. The logit is divided by the logistic
# distribution's scale (pi/sqrt(3) ~ 1.81): under the empirical null the
# percentile is uniform, so this puts the score in roughly the same
# operating range the robust-SD distance had.
_SCORE_OFFSET = 1.0
_LOGIT_SCALE = 1.8138
# Per-link learned weights: a link earns weight in proportion to how far its
# occupied-capture evidence sits from its empty-capture evidence, in robust
# SD units. Below LINK_SEP_FLOOR the link is treated as non-discriminative;
# LINK_SEP_CEIL saturates at full weight.
LINK_WEIGHT_MIN = 0.2
LINK_SEP_FLOOR = 1.0
LINK_SEP_CEIL = 4.0
_LINK_EPS = 0.02
MAX_LEARNED_LINKS = 128
# A learned-weight update only forces recalibration when some link's weight
# moves by more than this; tiny drifts are absorbed by the rolling window.
_LINK_WEIGHT_RESET_DELTA = 0.2
_EPS = 0.2
# Scoring distances use a much smaller floor than drift tracking: the room
# aggregate's typical spread is ~0.02-0.05, so the drift floor (0.2, sized
# for the old noisy-OR aggregate) would compress every distance ~5x and make
# even a value sitting exactly on the occupied reference score ~0.53.
_SCORE_EPS = 0.05
# Drift tracking admits a sample only within this many robust SDs of the
# baseline median, on either side.
DRIFT_ADMISSION_Z = 0.5


def _median(values) -> float | None:
    data = sorted(values)
    if not data:
        return None
    n = len(data)
    mid = n // 2
    if n % 2:
        return data[mid]
    return (data[mid - 1] + data[mid]) / 2.0


def _robust_stats(values) -> tuple[float | None, float | None]:
    med = _median(values)
    if med is None:
        return None, None
    return med, _median([abs(v - med) for v in values])


def _empirical_cdf(values, x: float) -> float:
    """Mid-rank empirical CDF with add-half smoothing, always strictly in (0, 1).

    Uses every stored reference sample instead of assuming a gaussian shape;
    at ~30-120 samples the resolution is a few percent, which is exactly the
    honesty level the score should have at cluster edges.
    """
    below = equal = 0
    for v in values:
        if v < x:
            below += 1
        elif v == x:
            equal += 1
    return (below + 0.5 * equal + 0.5) / (len(values) + 1.0)


def _logit(p: float) -> float:
    return math.log(p / (1.0 - p))


def _finite_number(value) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        # math.isfinite raises OverflowError on ints too large for float().
        return math.isfinite(value)
    except OverflowError:
        return False


def _dist(value: float, med: float, mad: float | None) -> float:
    return abs(value - med) / max(1.4826 * (mad or 0.0), _SCORE_EPS)


@dataclass
class RoomPresenceModel:
    """One adaptive baseline pair per room.

    ``state`` lifecycle: ``learning`` → ``capturing`` → ``ready`` → ``stale``
    (recovers on the next eligible sample). ``capture_kind`` selects which
    reference a running capture fills (``empty`` or ``occupied``).
    """

    room_id: str
    baseline_window: int = DEFAULT_BASELINE_WINDOW
    min_baseline: int = DEFAULT_MIN_BASELINE
    quality_gate: float = DEFAULT_QUALITY_GATE
    threshold: float = 0.55
    stale_after: int = DEFAULT_STALE_AFTER
    hysteresis_polls: int = DEFAULT_HYSTERESIS_POLLS
    state: str = "learning"
    capture_kind: str = "empty"
    last_reason: str = "init"
    _baseline: deque = field(default_factory=deque, repr=False)
    _occupied: deque = field(default_factory=deque, repr=False)
    _capture_remaining: int = 0
    _ineligible_streak: int = 0
    # Samples collected during the current measurement session. They are
    # committed into the reference deque only when the session completes
    # (duration + link coverage), so an aborted press never destroys or
    # contaminates an existing calibration.
    _capture_buffer: deque = field(default_factory=deque, repr=False)
    # Per-link raw evidence collected during the current capture session
    # (link_id -> deque of evidence values). Committed into the matching
    # per-link reference on completion; discarded on abort like the score
    # buffer. Only ever filled from explicit captures, never from predictions.
    _capture_links: dict = field(default_factory=dict, repr=False)
    # Learned per-link evidence weights (link_id -> 0..1) plus the per-link
    # evidence references they were computed from. Aggregate parameters
    # only — bounded by MAX_LEARNED_LINKS and the baseline window.
    _link_weights: dict = field(default_factory=dict, repr=False)
    _link_empty: dict = field(default_factory=dict, repr=False)
    _link_occupied: dict = field(default_factory=dict, repr=False)
    # Label hysteresis: the emitted label only flips after this many
    # consecutive polls agree on the opposite side of the threshold.
    _stable_label: str | None = None
    _hysteresis_count: int = 0
    # Diagnostics of the most recent successful score evaluation; transient,
    # deliberately not persisted. ``None`` while no score was produced.
    last_eval: dict | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        for attr in ("baseline_window", "min_baseline", "stale_after"):
            try:
                value = int(getattr(self, attr))
            except (TypeError, ValueError, OverflowError):
                raise ValueError(f"{attr} must be an integer") from None
            if value < 1:
                raise ValueError(f"{attr} must be positive")
            setattr(self, attr, value)
        try:
            self.hysteresis_polls = max(0, int(self.hysteresis_polls))
        except (TypeError, ValueError, OverflowError):
            raise ValueError("hysteresis_polls must be an integer") from None
        for attr in ("quality_gate", "threshold"):
            try:
                value = float(getattr(self, attr))
            except (TypeError, ValueError, OverflowError):
                raise ValueError(f"{attr} must be numeric") from None
            if not math.isfinite(value):
                raise ValueError(f"{attr} must be finite")
            setattr(self, attr, min(1.0, max(0.0, value)))
        if self.state not in ("learning", "capturing", "ready", "stale"):
            self.state = "learning"
        if self.capture_kind not in ("empty", "occupied"):
            self.capture_kind = "empty"
        for attr in ("_baseline", "_occupied"):
            dq = getattr(self, attr)
            if dq.maxlen != self.baseline_window:
                setattr(self, attr, deque(dq, maxlen=self.baseline_window))

    # -- calibration control ---------------------------------------------------

    def request_capture(self, kind: str = "empty") -> None:
        """Start a user-declared measurement session.

        ``kind="empty"``: room must be empty. ``kind="occupied"``: someone must
        be present. Both are explicit user declarations, never automatic.

        The existing reference is kept until the session completes: samples
        accumulate in ``_capture_buffer`` and are committed by
        ``complete_capture``. Aborting or restarting simply discards the
        buffer — calibration is never destroyed by a stray press.
        """
        if kind not in ("empty", "occupied"):
            kind = "empty"
        self.state = "capturing"
        self.capture_kind = kind
        self._capture_buffer.clear()
        self._capture_links.clear()
        self._capture_remaining = self.min_baseline
        self.last_reason = f"{kind}_capture_requested"

    def complete_capture(self) -> None:
        """Commit the session buffer into the reference deque."""
        if self.state != "capturing" or not self._capture_buffer:
            return
        self._commit_link_evidence()
        # Link weights are learned once, from the first capture pair that
        # supplies enough per-link evidence on both sides, then frozen. The
        # stored score references are only valid for the weight set they were
        # captured under, so re-deriving weights from the still-growing
        # per-link stats on every capture could move them again and again —
        # each move wipes the references and forces another recalibration,
        # trapping the room in a reset loop. ``reset()`` clears the weights
        # so they can be relearned from scratch.
        if not self._link_weights and self._update_link_weights():
            # The buffered scores were computed under the previous link
            # weights, so they sit on a different scale than anything scored
            # from now on. Dropping them keeps the references honest; the
            # per-link evidence stats (weight-independent) are kept, so the
            # next captures relearn under stable weights.
            self._baseline.clear()
            self._occupied.clear()
            self._capture_buffer.clear()
            self.state = "learning"
            self.capture_kind = "empty"
            self._capture_remaining = 0
            self.last_reason = "link_weights_updated_recalibrate"
            return
        target = self._occupied if self.capture_kind == "occupied" else self._baseline
        target.extend(self._capture_buffer)
        self._capture_buffer.clear()
        enough_empty = len(self._baseline) >= self.min_baseline
        self.state = "ready" if (self.capture_kind == "empty" or enough_empty) else "learning"
        self.last_reason = f"{self.capture_kind}_capture_complete"
        self.capture_kind = "empty"
        self._capture_remaining = 0

    def abort_capture(self) -> None:
        """Discard the session buffer and return to the previous state."""
        if self.state != "capturing":
            return
        self._capture_buffer.clear()
        self._capture_links.clear()
        self._capture_remaining = 0
        self.state = "ready" if self.baseline_ready else "learning"
        self.capture_kind = "empty"
        self.last_reason = "capture_aborted"

    def reset(self) -> None:
        self._baseline.clear()
        self._occupied.clear()
        self._capture_buffer.clear()
        self._capture_links.clear()
        self._link_weights.clear()
        self._link_empty.clear()
        self._link_occupied.clear()
        self._stable_label = None
        self._hysteresis_count = 0
        self._capture_remaining = 0
        self._ineligible_streak = 0
        self.state = "learning"
        self.capture_kind = "empty"
        self.last_reason = "reset"

    # -- scoring -----------------------------------------------------------------

    def update(self, value: float | None, *, eligible: bool,
               link_evidence=None) -> dict:
        """Fold one room score sample in and return the model output.

        ``link_evidence`` is the room's per-link raw evidence for this poll
        (``(link_id, value)`` pairs); it is only recorded while a capture
        session is running and never influences scoring directly.
        """
        self.last_eval = None
        if (value is None or not eligible or not _finite_number(value)
                or not 0.0 <= value <= 1.0):
            self._ineligible_streak += 1
            if self.state == "ready" and self._ineligible_streak >= self.stale_after:
                self.state = "stale"
                self.last_reason = "stale_no_eligible_samples"
            return self._result(None, "unknown", "unavailable",
                                self._public_state(), ("no_eligible_sample",))

        self._ineligible_streak = 0
        if self.state == "stale":
            self.state = "ready"
            self.last_reason = "recovered_eligible_samples"

        if self.state == "capturing":
            self._capture_sample(value)
            self._capture_link_sample(link_evidence)
        elif self.state == "ready":
            self._drift_track(value)

        if self.state in ("learning", "capturing") or len(self._baseline) < self.min_baseline:
            return self._result(None, "unknown", "unavailable",
                                self._public_state(), ("baseline_incomplete",))
        if self.state == "stale":
            return self._result(None, "unknown", "unavailable", "stale",
                                ("stale_no_eligible_samples",))
        return self._score(value)

    def _capture_sample(self, value: float) -> None:
        self._capture_buffer.append(value)
        self._capture_remaining = max(
            0, self.min_baseline - len(self._capture_buffer))

    def _capture_link_sample(self, link_evidence) -> None:
        """Buffer this poll's per-link evidence for weight learning."""
        if not link_evidence:
            return
        for link_id, evidence in link_evidence:
            if not isinstance(link_id, str) or not link_id or not _finite_number(evidence):
                continue
            if link_id not in self._capture_links:
                if len(self._capture_links) >= MAX_LEARNED_LINKS:
                    continue
                self._capture_links[link_id] = deque(maxlen=self.baseline_window)
            self._capture_links[link_id].append(min(1.0, max(0.0, float(evidence))))

    def _commit_link_evidence(self) -> None:
        """Move the session's per-link buffer into the matching reference."""
        target = self._link_occupied if self.capture_kind == "occupied" else self._link_empty
        for link_id, values in self._capture_links.items():
            if link_id not in target:
                if len(target) >= MAX_LEARNED_LINKS:
                    continue
                target[link_id] = deque(maxlen=self.baseline_window)
            target[link_id].extend(values)
        self._capture_links.clear()

    @property
    def _link_min_samples(self) -> int:
        # A link needs this many evidence samples on *both* capture sides
        # before it earns a learned weight; derived from min_baseline so
        # small test models still learn.
        return max(4, self.min_baseline // 2)

    def _update_link_weights(self) -> bool:
        """Recompute learned per-link weights; True when they moved materially.

        A link's weight reflects how far its occupied-capture evidence sits
        from its empty-capture evidence in robust-SD units: links that moved
        during the occupied capture earn weight, links dead in both captures
        (or noisy in both) are damped. Links without enough samples on both
        sides keep no learned weight (neutral 1.0 downstream).
        """
        min_samples = self._link_min_samples
        new_weights: dict[str, float] = {}
        for link_id in set(self._link_empty) | set(self._link_occupied):
            empty = self._link_empty.get(link_id)
            occupied = self._link_occupied.get(link_id)
            if (empty is None or occupied is None
                    or len(empty) < min_samples or len(occupied) < min_samples):
                continue
            med_e, mad_e = _robust_stats(empty)
            med_o, mad_o = _robust_stats(occupied)
            if med_e is None or med_o is None:
                continue
            separation = abs(med_o - med_e) / max(
                1.4826 * max(mad_e or 0.0, mad_o or 0.0), _LINK_EPS)
            weight = ((separation - LINK_SEP_FLOOR)
                      / (LINK_SEP_CEIL - LINK_SEP_FLOOR))
            new_weights[link_id] = round(
                min(1.0, max(LINK_WEIGHT_MIN, weight)), 4)
        if len(new_weights) > MAX_LEARNED_LINKS:
            new_weights = dict(sorted(
                new_weights.items(), key=lambda item: -item[1])[:MAX_LEARNED_LINKS])
        old = self._link_weights
        changed = any(
            abs(new_weights.get(link, 1.0) - old.get(link, 1.0))
            > _LINK_WEIGHT_RESET_DELTA
            for link in set(new_weights) | set(old))
        self._link_weights = new_weights
        return changed

    def _drift_track(self, value: float) -> None:
        """Only samples close to the baseline median may update a ready baseline.

        The admission band is symmetric. A one-sided band (only values at or
        below the median) admits only the lower half of the empty-room
        distribution, so the rolling median ratchets downward and empty-room
        noise starts scoring as occupied. Anything beyond the band, including
        occupied-like rises, is still never learned.
        """
        med, mad = _robust_stats(self._baseline)
        if med is None:
            return
        z = (value - med) / max(1.4826 * (mad or 0.0), _EPS)
        if abs(z) > DRIFT_ADMISSION_Z:
            return
        # Never let the empty baseline absorb values that look more like the
        # occupied reference: the admission band's absolute width (~±0.1 via
        # the EPS floor) exceeds the typical empty/occupied gap, so occupied-
        # level scores would otherwise ratchet the baseline upward until the
        # two references collapse and the score pins at ~0.5.
        if len(self._occupied) >= self.min_baseline:
            med_o, mad_o = _robust_stats(self._occupied)
            if med_o is not None and _dist(value, med_o, mad_o) < _dist(value, med, mad):
                return
        self._baseline.append(value)

    def _score(self, value: float) -> dict:
        med_e, mad_e = _robust_stats(self._baseline)
        if med_e is None:
            return self._result(None, "unknown", "unavailable", self._public_state(),
                                ("baseline_empty",))
        evidence = ["room_presence_model", MODEL_VERSION]
        # Empirical scoring: the value's percentile inside each stored
        # reference replaces the median+MAD gaussian assumption. The logit of
        # the empty-baseline CDF measures how far into the upper tail the
        # value sits; with an occupied reference, distance from that
        # reference's CDF centre (logit 0 at its median) discounts values
        # that are merely extreme rather than occupied-typical.
        u_empty = _empirical_cdf(self._baseline, value)
        logit_empty = _logit(u_empty)
        occupied_median = None
        separation = None
        u_occupied = None
        if len(self._occupied) >= self.min_baseline:
            med_o, mad_o = _robust_stats(self._occupied)
            u_occupied = _empirical_cdf(self._occupied, value)
            logit_occupied = _logit(u_occupied)
            z = (logit_empty - abs(logit_occupied)) / _LOGIT_SCALE - _SCORE_OFFSET
            occupied_median = med_o
            # How far apart the two references sit in robust-SD units. A
            # capture recorded under the wrong room state (e.g. "occupied"
            # while actually empty) produces overlapping references; the
            # score then hovers near the midpoint and silently looks fine.
            # Flag that instead of hiding it.
            separation = abs(med_o - med_e) / max(
                1.4826 * max(mad_e or 0.0, mad_o or 0.0), _SCORE_EPS)
            evidence.append("occupied_reference")
            if separation < 1.0:
                evidence.append("weak_reference_separation")
        else:
            z = logit_empty / _LOGIT_SCALE - _SCORE_OFFSET
        probability = 1.0 / (1.0 + math.exp(-z))
        probability = round(min(0.99, max(0.01, probability)), 4)
        candidate = "occupied" if probability >= self.threshold else "clear"
        label = self._apply_label_hysteresis(candidate)
        # Expose the evaluation so users can see *why* a score is what it is:
        # where the value sits inside each reference, in percentiles.
        self.last_eval = {
            "value": round(value, 4),
            "baseline_median": round(med_e, 4),
            "baseline_spread": round(mad_e or 0.0, 4),
            "baseline_percentile": round(u_empty * 100.0, 1),
            "occupied_median": (round(occupied_median, 4)
                                if occupied_median is not None else None),
            "occupied_percentile": (round(u_occupied * 100.0, 1)
                                    if u_occupied is not None else None),
            "reference_separation": (round(separation, 3)
                                     if separation is not None else None),
            "score_logit": round(z, 3),
            "candidate_label": candidate,
        }
        return self._result(probability, label, "model_v2_heuristic", "ready", tuple(evidence))

    def _apply_label_hysteresis(self, candidate: str) -> str:
        """Gate label flips on consecutive agreeing polls.

        Thread diagnostics arrive every ~20-40 s, so requiring a few polls
        on the same side of the threshold removes single-poll flicker at a
        cost of one interval of latency. The raw probability is still
        reported every poll; only the emitted label is stabilized. Gaps and
        ineligible polls leave the streak untouched.
        """
        if self._stable_label is None:
            self._stable_label = candidate
            self._hysteresis_count = 0
            return candidate
        if candidate == self._stable_label:
            self._hysteresis_count = 0
            return self._stable_label
        self._hysteresis_count += 1
        if self._hysteresis_count >= max(1, int(self.hysteresis_polls)):
            self._stable_label = candidate
            self._hysteresis_count = 0
        return self._stable_label

    def _public_state(self) -> str:
        return self.state

    @staticmethod
    def _result(probability, label, confidence, model_state, evidence) -> dict:
        return {"probability": probability, "label": label, "confidence": confidence,
                "model_state": model_state, "model_version": MODEL_VERSION,
                "evidence": evidence}

    # -- properties --------------------------------------------------------------

    @property
    def occupied_reference_ready(self) -> bool:
        return len(self._occupied) >= self.min_baseline

    @property
    def baseline_ready(self) -> bool:
        return len(self._baseline) >= self.min_baseline

    @property
    def link_weights(self) -> dict:
        """Learned per-link evidence weights (link_id -> 0..1).

        Empty until both capture kinds have supplied enough per-link
        evidence; the coordinator multiplies them into the aggregation
        weights. Read-only copy so callers cannot mutate the model.
        """
        return dict(self._link_weights)

    # -- persistence ----------------------------------------------------------------

    def to_dict(self) -> dict:
        return {"version": MODEL_VERSION, "room_id": self.room_id, "state": self.state,
                "capture_kind": self.capture_kind, "baseline": list(self._baseline),
                "occupied": list(self._occupied), "capture_remaining": self._capture_remaining,
                "capture_buffer": list(self._capture_buffer),
                "baseline_window": self.baseline_window, "min_baseline": self.min_baseline,
                "quality_gate": self.quality_gate, "threshold": self.threshold,
                "stale_after": self.stale_after, "last_reason": self.last_reason,
                "hysteresis_polls": self.hysteresis_polls,
                "stable_label": self._stable_label,
                "hysteresis_count": self._hysteresis_count,
                "link_weights": dict(self._link_weights),
                "link_empty": {k: list(v) for k, v in self._link_empty.items()},
                "link_occupied": {k: list(v) for k, v in self._link_occupied.items()}}

    @classmethod
    def from_dict(cls, data: dict) -> "RoomPresenceModel":
        def _int(key, default):
            # Corrupt stored scalars fall back to defaults rather than
            # discarding the whole calibrated model.
            try:
                return int(data.get(key, default))
            except (TypeError, ValueError, OverflowError):
                return default

        def _float(key, default):
            try:
                value = float(data.get(key, default))
            except (TypeError, ValueError, OverflowError):
                return default
            return value if math.isfinite(value) else default

        def _vals(key):
            raw = data.get(key)
            if not isinstance(raw, (list, tuple)):
                return []
            return [min(1.0, max(0.0, float(v)))
                    for v in raw if _finite_number(v)]

        def _link_stats(key, window):
            raw = data.get(key)
            if not isinstance(raw, dict):
                return {}
            out = {}
            for link_id, values in list(raw.items())[:MAX_LEARNED_LINKS]:
                if not isinstance(values, (list, tuple)):
                    continue
                vals = [min(1.0, max(0.0, float(v)))
                        for v in values if _finite_number(v)]
                link_key = str(link_id)[:256]
                if vals and link_key:
                    out[link_key] = deque(vals[-window:], maxlen=window)
            return out

        baseline_window = max(1, _int("baseline_window", DEFAULT_BASELINE_WINDOW))
        model = cls(
            room_id=str(data.get("room_id", "room")),
            baseline_window=baseline_window,
            # A capture can never collect more samples than the buffer holds.
            min_baseline=min(max(1, _int("min_baseline", DEFAULT_MIN_BASELINE)),
                             baseline_window),
            quality_gate=_float("quality_gate", DEFAULT_QUALITY_GATE),
            threshold=_float("threshold", 0.55),
            stale_after=max(1, _int("stale_after", DEFAULT_STALE_AFTER)),
            hysteresis_polls=max(0, _int("hysteresis_polls", DEFAULT_HYSTERESIS_POLLS)),
            state=str(data.get("state", "learning")),
            capture_kind=str(data.get("capture_kind", "empty")),
        )
        model._baseline = deque(_vals("baseline")[-model.baseline_window:],
                                maxlen=model.baseline_window)
        model._occupied = deque(_vals("occupied")[-model.baseline_window:],
                                maxlen=model.baseline_window)
        model._capture_remaining = min(
            model.min_baseline, max(0, _int("capture_remaining", 0)))
        model._capture_buffer = deque(
            _vals("capture_buffer")[-model.baseline_window:],
            maxlen=model.baseline_window)
        model.last_reason = str(data.get("last_reason", "restored"))[:200]
        stable = data.get("stable_label")
        model._stable_label = stable if stable in ("occupied", "clear") else None
        model._hysteresis_count = max(0, _int("hysteresis_count", 0))
        weights = data.get("link_weights")
        if isinstance(weights, dict):
            model._link_weights = {
                str(link)[:256]: min(1.0, max(0.0, float(w)))
                for link, w in list(weights.items())[:MAX_LEARNED_LINKS]
                if _finite_number(w)}
        model._link_empty = _link_stats("link_empty", model.baseline_window)
        model._link_occupied = _link_stats("link_occupied", model.baseline_window)
        return model


def capture_status(model_state: dict) -> dict:
    """Human-readable calibration status for one room.

    ``model_state`` is the per-room dict from ``room_model_states()``. The
    returned ``status`` is a short state string, ``instruction`` tells the
    user in one sentence what to do right now, ``detail`` carries live
    progress, and ``last_capture_result`` reports the outcome of the most
    recent session (finished / partial / aborted / started).
    """
    state = model_state.get("state", "learning")
    kind = model_state.get("capture_kind") or "empty"
    reason = str(model_state.get("last_reason") or "")

    if "recalibrate" in reason:
        last_result = "recalibration_required"
    elif "partial_coverage" in reason:
        last_result = "capture_finished_partial_coverage"
    elif reason.endswith("capture_complete"):
        last_result = "capture_finished"
    elif reason == "capture_aborted":
        last_result = "capture_aborted"
    elif reason.endswith("capture_requested"):
        last_result = "capture_started"
    elif reason == "reset":
        last_result = "model_reset"
    else:
        last_result = None

    base = {"last_capture_result": last_result}

    if state == "capturing":
        elapsed = model_state.get("capture_elapsed_seconds") or 0.0
        minimum = model_state.get("capture_min_seconds") or 0.0
        covered = model_state.get("capture_links_covered")
        total = model_state.get("capture_links_total")
        samples = model_state.get("capture_samples")
        if kind == "occupied":
            status = "Capturing occupied baseline"
            instruction = ("Keep someone in the room and move between "
                           "different spots. Do not leave until the capture "
                           "completes on its own.")
        else:
            status = "Capturing empty baseline"
            instruction = ("Keep the room completely empty — nobody may "
                           "enter until the capture completes on its own.")
        parts = [f"{int(elapsed // 60)}:{int(elapsed % 60):02d} elapsed"]
        if covered is not None and total:
            parts.append(f"links heard {covered}/{total}")
        if samples is not None:
            parts.append(f"samples {samples}")
        parts.append(f"min. {int(minimum // 60)} min")
        return {**base, "status": status, "instruction": instruction,
                "detail": " · ".join(parts)}

    if state == "ready":
        baseline = model_state.get("baseline_samples", 0)
        occupied = model_state.get("occupied_samples", 0)
        detail = f"baseline {baseline} samples"
        if model_state.get("occupied_reference"):
            detail += f" · occupied reference {occupied} samples"
        return {**base, "status": "Calibrated", "instruction": "",
                "detail": detail}

    if state == "stale":
        return {**base, "status": "Stale — insufficient fresh data",
                "instruction": ("Check that the room's Thread devices are "
                                "reachable; sensing resumes automatically "
                                "when fresh diagnostics return."),
                "detail": ""}

    # learning / anything else
    if "recalibrate" in reason:
        return {**base, "status": "Recalibration needed",
                "instruction": ("The score model was reset because its "
                                "scale changed. Repeat “Capture empty "
                                "baseline” with the room empty, then "
                                "“Capture occupied baseline” with someone "
                                "moving inside it — this happens only once."),
                "detail": ""}
    if model_state.get("next_step") == "empty_capture_required":
        return {**base, "status": "Calibration incomplete",
                "instruction": ("Press “Capture empty baseline” and keep the "
                                "room empty for the whole session."),
                "detail": "occupied reference exists, empty baseline missing"}
    return {**base, "status": "Needs calibration",
            "instruction": ("Press “Capture empty baseline” with the room "
                            "empty, then “Capture occupied baseline” with "
                            "someone moving inside it. Each session takes "
                            "at least 10 minutes."),
            "detail": ""}
