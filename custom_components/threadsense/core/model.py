"""Per-room RF presence heuristic with explicit, transactional calibration.

The score is evidence on a 0..1 scale, not a calibrated probability. The
legacy result key ``probability`` is retained for existing callers. A room
reference remains frozen between captures and is never updated by inference.
"""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from math import erfc, exp, isfinite, log, pi, sqrt
from statistics import median
from typing import Any

MODEL_VERSION = "room-presence-v13"
DEFAULT_BASELINE_WINDOW = 120
# Room decision smoothing (v13): the candidate label, likelihood score,
# baseline percentile and last_eval are computed on the median of the last
# DECISION_WINDOW eligible raw aggregates, not the single latest poll.
# Baseline capture, learn_*/adapt and the calibration buffer keep receiving
# raw per-poll values; the window is cleared on every recalibration path.
DECISION_WINDOW = 5
# Honest-label bars: an occupied claim needs a reference the capture can
# actually support. Without an occupied reference moderate scores are
# suppressed below 0.8; with only a *weak* separation the bar rises to 0.9
# because the reference cannot reliably tell occupied from empty. This is a
# decision-layer rule only — scores and learned references are unchanged,
# so persisted v13 calibrations stay valid.
SUPPRESSED_SCORE_NO_REFERENCE = 0.8
SUPPRESSED_SCORE_WEAK_REFERENCE = 0.9
# Instant teach (``teach``): a user-declared "occupied now" / "empty now"
# commits the room's recent eligible samples straight into the reference,
# like a capture but without the timed session. Fewer than this many
# usable samples is not enough evidence to replace a reference.
TEACH_MIN_SAMPLES = 10
DEFAULT_MIN_BASELINE = 30
DEFAULT_QUALITY_GATE = 0.5
DEFAULT_STALE_AFTER = 10
# Asymmetric hysteresis: presence switches on after ON_POLLS consecutive
# occupied candidates (fast detection), but switching back to clear requires
# the clear candidate to persist for OFF_HOLD_SECONDS of wall-clock time
# (slow release, so brief signal dropouts do not flicker the room).
DEFAULT_ON_POLLS = 2
DEFAULT_OFF_HOLD_SECONDS = 120.0
# Extra decision margin demanded when the occupied reference is inverted
# (occupied capture scored *below* the empty baseline): expressed in robust
# baseline units added to the boundary, not as a multiplicative factor.
INVERTED_REFERENCE_MARGIN_SIGMAS = 1.0
# Two-part empty model (D1): the room aggregate is exactly 0.0 for most
# empty polls, so the reference is a point mass p0 at zero plus a positive
# part modelled as a robust Gaussian. POSITIVE_DENSITY_SCALE_FLOOR keeps the
# density finite when the positive part is (nearly) constant.
POSITIVE_DENSITY_SCALE_FLOOR = 0.02
DENSITY_EPS = 1e-9
MAD_SCALE = 1.4826
MIN_EFFECT = 0.02
# Floor for the logit-scale denominator in _score. The room aggregate can be
# extremely sticky (MAD ~0.005), which turned every modest margin into a
# saturated 0/100 score; 0.08 keeps mid-range evidence graded instead of
# binary while large deviations still saturate.
MIN_SCORE_SCALE = 0.08
EMPTY_MARGIN_SIGMAS = 1.5
MIN_OCCUPIED_SEPARATION = 2.0
MAX_LEARNED_LINKS = 128
LINK_WEIGHT_MIN = 0.2
# Away-mode (declared-empty) learning: samples within this many robust
# units of the baseline median are folded in immediately; a sustained run
# of out-of-band samples longer than AWAY_SHIFT_STREAK is accepted as a
# genuine new empty level so the baseline follows slow environmental
# drift instead of freezing between manual captures.
AWAY_BAND_SIGMAS = 4.0
AWAY_SHIFT_STREAK = 30
# Continuous adaptation (``adaptive_baseline`` option) uses a tighter band
# than declared-empty learning and never promotes sustained out-of-band runs:
# without an explicit "home empty" declaration, only samples already inside
# the robust band may be absorbed, so occupancy cannot silently shift the
# reference the way AWAY_SHIFT_STREAK deliberately allows while away.
ADAPT_BAND_SIGMAS = 2.0
# Link-coverage drift: the room aggregate depends on which links are usable,
# so a baseline learned on N links means little when 2N links report. The
# ratio band below only flags the change in evidence; it never gates scoring.
LINK_COVERAGE_RATIO = (0.5, 2.0)
# Baseline drift bound: declared-empty (away) and adaptive learning may move
# the empty baseline only a bounded distance from the last trusted anchor —
# the median/MAD of the baseline at the last explicit empty capture (or, for
# baselines grown purely by away learning, the stats when the baseline first
# became ready). A sustained larger shift means the "empty" declaration was
# wrong (e.g. people still home); learning stops and the room is flagged for
# recalibration instead of silently absorbing occupancy into the reference.
MAX_BASELINE_DRIFT_ABS = 0.10
BASELINE_DRIFT_SIGMAS = 8.0
# The sigma term alone is not a usable bound: for a noisy anchor (e.g. MAD
# 0.058) ``8 * 1.4826 * MAD`` exceeds 0.6 — larger than the whole unit-scale
# evidence range — so drift detection silently disables itself. The bound is
# therefore capped absolutely and, when a *usable* occupied reference exists,
# additionally by half the demonstrated empty->occupied gap: drifting more
# than half the separation the calibration proved would let the "empty"
# baseline swallow a large fraction of the occupied signature.
BASELINE_DRIFT_ABS_CAP = 0.20
BASELINE_DRIFT_GAP_FRACTION = 0.5
# Occupied-reference composition: quiet (still-occupant) samples may make up
# at most half of the reference. A reference that is mostly quiet phases
# cannot discriminate "someone resting" from "empty", so further quiet
# samples are refused instead of diluting the active signature.
MAX_QUIET_SHARE = 0.5


def _unit(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not 0 <= value <= 1:
        return None
    return float(value)


def _stats(values: Iterable[float]) -> tuple[float, float]:
    data = tuple(values)
    center = median(data)
    return center, median(abs(x - center) for x in data)


def _rank(values: Iterable[float], value: float) -> float:
    below = equal = n = 0
    for x in values:
        below += x < value
        equal += x == value
        n += 1
    return (below + 0.5 * equal + 0.5) / (n + 1)


def _logit(value: float) -> float:
    return log(value / (1 - value))


def _auc(empty: Iterable[float], occupied: Iterable[float]) -> float:
    """Mann-Whitney AUC: P(random occupied sample > random empty sample).

    Ties count as 0.5. Computed in O(n log n) via sorted insertion ranks —
    unlike a MAD-based separation this stays meaningful on the mostly-zero
    aggregates an empty room produces.
    """
    e = sorted(empty)
    o = list(occupied)
    if not e or not o:
        return 0.5
    wins = 0.0
    for value in o:
        lo = bisect_left(e, value)
        hi = bisect_right(e, value)
        wins += lo + 0.5 * (hi - lo)
    return wins / (len(e) * len(o))


def _integer(value: object, key: str, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError(f"{key} must be an integer >= {minimum}")
    try:
        result = int(value)
    except (ValueError, OverflowError):
        raise ValueError(f"{key} must be an integer >= {minimum}") from None
    if result < minimum or isinstance(value, float) and value != result:
        raise ValueError(f"{key} must be an integer >= {minimum}")
    return result


def _number(value: object, key: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError(f"{key} must be finite and in [0, 1]")
    try:
        result = float(value)
    except (ValueError, OverflowError):
        raise ValueError(f"{key} must be finite and in [0, 1]") from None
    if not 0 <= result <= 1:
        raise ValueError(f"{key} must be finite and in [0, 1]")
    return result


@dataclass
class RoomPresenceModel:
    room_id: str
    baseline_window: int = DEFAULT_BASELINE_WINDOW
    min_baseline: int = DEFAULT_MIN_BASELINE
    quality_gate: float = DEFAULT_QUALITY_GATE
    # ``None`` selects the automatic boundary: derived per room from the
    # empty/occupied references inside ``_score`` instead of a fixed value.
    threshold: float | None = 0.55
    stale_after: int = DEFAULT_STALE_AFTER
    on_polls: int = DEFAULT_ON_POLLS
    off_hold_seconds: float = DEFAULT_OFF_HOLD_SECONDS
    state: str = "learning"
    capture_kind: str = "empty"
    last_reason: str = "init"
    _baseline: deque[float] = field(init=False, repr=False)
    _occupied: deque[float] = field(init=False, repr=False)
    # Raw per-poll aggregates feeding the decision path only; never
    # persisted and never an input to baseline/occupied learning.
    _decision_window: deque[float] = field(init=False, repr=False)
    # Parallel to ``_occupied``: "active" | "quiet" per sample. Same maxlen
    # and append points, so maxlen eviction stays in sync automatically.
    _occupied_kinds: deque[str] = field(init=False, repr=False)
    # Committed calibration windows seen per label (self-calibration only;
    # not persisted — quarantine buffers restart empty anyway).
    _committed_empty_windows: int = field(default=0, init=False)
    _committed_occupied_windows: int = field(default=0, init=False)
    _proposal_marks: tuple[int, int] | None = field(default=None, init=False, repr=False)
    _cached_proposal: dict[str, float] | None = field(default=None, init=False, repr=False)
    _capture_remaining: int = field(default=0, init=False)
    _ineligible_streak: int = field(default=0, init=False)
    _capture_buffer: deque[float] = field(init=False, repr=False)
    _capture_links: dict[str, deque[float]] = field(default_factory=dict, init=False, repr=False)
    _link_weights: dict[str, float] = field(default_factory=dict, init=False, repr=False)
    _link_empty: dict[str, deque[float]] = field(default_factory=dict, init=False, repr=False)
    _link_occupied: dict[str, deque[float]] = field(default_factory=dict, init=False, repr=False)
    _stable_label: str | None = field(default=None, init=False)
    _on_streak: int = field(default=0, init=False)
    _clear_since: datetime | None = field(default=None, init=False)
    _away_learning: bool = field(default=False, init=False)
    _away_outlier_streak: int = field(default=0, init=False)
    _baseline_links: int = field(default=0, init=False)
    _baseline_anchor: tuple[float, float] | None = field(default=None, init=False, repr=False)
    _baseline_drift_suspect: bool = field(default=False, init=False)
    _capture_quality_warning: str | None = field(default=None, init=False, repr=False)
    last_eval: dict | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        for key in ("baseline_window", "min_baseline", "stale_after"):
            setattr(self, key, _integer(getattr(self, key), key, 1))
        self.on_polls = _integer(self.on_polls, "on_polls", 0)
        try:
            off_hold = float(self.off_hold_seconds)
        except (TypeError, ValueError):
            raise ValueError("off_hold_seconds must be a finite number >= 0") from None
        if not isfinite(off_hold) or off_hold < 0:
            raise ValueError("off_hold_seconds must be a finite number >= 0")
        self.off_hold_seconds = off_hold
        if self.min_baseline > self.baseline_window:
            raise ValueError("min_baseline cannot exceed baseline_window")
        self.quality_gate = _number(self.quality_gate, "quality_gate")
        if self.threshold is not None:
            self.threshold = _number(self.threshold, "threshold")
            if not 0 < self.threshold < 1:
                raise ValueError("threshold must be strictly between 0 and 1")
        self._baseline = deque(maxlen=self.baseline_window)
        self._occupied = deque(maxlen=self.baseline_window)
        self._decision_window = deque(maxlen=DECISION_WINDOW)
        self._occupied_kinds = deque(maxlen=self.baseline_window)
        self._capture_buffer = deque(maxlen=self.baseline_window)
        self.state = "learning"
        self.capture_kind = "empty"

    def request_capture(self, kind: str = "empty") -> None:
        if kind not in ("empty", "occupied"):
            raise ValueError("kind must be 'empty' or 'occupied'")
        self._clear_session()
        self._reset_label()
        self._capture_quality_warning = None  # Clear previous warning on new capture
        self.state = "capturing"
        self.capture_kind = kind
        self._capture_remaining = self.min_baseline
        self.last_reason = f"{kind}_capture_requested"

    def complete_capture(self) -> None:
        """Commit after enough samples; the caller owns duration and coverage gates."""
        if self.state != "capturing" or len(self._capture_buffer) < self.min_baseline:
            return
        kind = self.capture_kind
        reference = deque(self._capture_buffer, maxlen=self.baseline_window)
        links = self._capture_links.copy()
        if kind == "empty":
            self._baseline, self._link_empty = reference, links
            self._baseline_links = len(links)
            # A fresh explicit empty capture is the trusted anchor for the
            # drift bound; it also clears a previous suspect flag.
            self._baseline_anchor = _stats(reference)
            self._baseline_drift_suspect = False
            # Empty capture clears any previous warning
            self._capture_quality_warning = None
        else:
            self._occupied, self._link_occupied = reference, links
            # Manual occupied captures count as active evidence; quiet share
            # is only earned through learn_occupied(kind="quiet").
            self._occupied_kinds = deque(
                ("active",) * len(reference), maxlen=self.baseline_window)
        # Validate capture quality after commit (only for occupied captures)
        quality_warning = self._validate_capture_quality(kind, self._reference()) if kind == "occupied" else None
        if quality_warning:
            self.last_reason = f"{kind}_capture_complete_with_warning"
            # Store warning for diagnostics (will be picked up by room_model_states)
            self._capture_quality_warning = quality_warning
        self._clear_session()
        self._reset_label()
        self._ineligible_streak = 0
        self.state = "ready" if self.baseline_ready else "learning"
        if not quality_warning:
            self.last_reason = f"{kind}_capture_complete"

    def abort_capture(self) -> None:
        if self.state != "capturing":
            return
        self._clear_session()
        self._reset_label()
        self.state = ("learning" if not self.baseline_ready else
                      "stale" if self._ineligible_streak >= self.stale_after else "ready")
        self.last_reason = "capture_aborted"

    def _clear_session(self) -> None:
        self._capture_buffer.clear()
        self._capture_links.clear()
        self._capture_remaining = 0
        self.capture_kind = "empty"

    def _reset_label(self) -> None:
        self._stable_label = None
        self._on_streak = 0
        self._clear_since = None
        self.last_eval = None
        self._decision_window.clear()

    def reset(self) -> None:
        self._baseline.clear()
        self._occupied.clear()
        self._occupied_kinds.clear()
        self._committed_empty_windows = 0
        self._committed_occupied_windows = 0
        self._proposal_marks = None
        self._cached_proposal = None
        self._link_weights.clear()
        self._link_empty.clear()
        self._link_occupied.clear()
        self._baseline_links = 0
        self._clear_session()
        self._reset_label()
        self._ineligible_streak = 0
        self._away_outlier_streak = 0
        self._baseline_anchor = None
        self._baseline_drift_suspect = False
        self._capture_quality_warning = None
        self.state = "learning"
        self.last_reason = "reset"

    @property
    def baseline_ready(self) -> bool:
        return len(self._baseline) >= self.min_baseline

    @property
    def occupied_reference_ready(self) -> bool:
        return len(self._occupied) >= self.min_baseline

    @property
    def link_weights(self) -> dict[str, float]:
        return dict(self._link_weights)

    @property
    def pending_link_weights(self) -> dict[str, float] | None:
        """Propose weights from paired explicit captures; never mutate live scale.

        A proposal is only *recomputed* once at least one new committed
        ``empty`` and one new committed occupied calibration window arrived
        since the last proposal; until then the still-unadopted proposal (or
        ``None``) is returned unchanged, so self-calibration commits cannot
        churn the suggested weights poll after poll.
        """
        # Do not train weights from a weak or inverted room calibration.
        if self._reference()[2] != "usable":
            return None
        marks = (self._committed_empty_windows, self._committed_occupied_windows)
        if (self._proposal_marks is not None
                and not (marks[0] > self._proposal_marks[0]
                         and marks[1] > self._proposal_marks[1])):
            return self._cached_proposal
        proposed = self._compute_link_weights()
        result = proposed if proposed != self._link_weights else None
        self._proposal_marks = marks
        self._cached_proposal = result
        return result

    def _compute_link_weights(self) -> dict[str, float]:
        proposed = dict(self._link_weights)
        min_samples = max(4, (self.min_baseline + 1) // 2)
        for link in sorted(self._link_empty.keys() & self._link_occupied.keys()):
            empty, occupied = self._link_empty[link], self._link_occupied[link]
            if min(len(empty), len(occupied)) < min_samples:
                continue
            # Weight by the link's Mann-Whitney AUC between its own empty and
            # occupied captures: robust on zero-inflated data where a MAD
            # separation would explode. AUC <= 0.5 (inverted or flat) earns
            # the minimum weight rather than being promoted.
            auc = _auc(empty, occupied)
            relative = min(1.0, max(0.0, (auc - 0.5) / 0.4))
            weight = round(LINK_WEIGHT_MIN + (1 - LINK_WEIGHT_MIN) * relative, 4)
            if weight == 1.0:
                proposed.pop(link, None)
            elif link in proposed or len(proposed) < MAX_LEARNED_LINKS:
                proposed[link] = weight
        return proposed

    def begin_away_learning(self) -> None:
        """Start a declared-empty window: eligible samples extend the baseline.

        The caller owns the declaration (the away-mode switch); the model
        only folds in samples while this flag is set and never treats its
        own predictions as evidence of emptiness.
        """
        if self._away_learning:
            return
        self._away_learning = True
        self._away_outlier_streak = 0
        self.last_reason = "away_learning"

    def end_away_learning(self) -> None:
        if not self._away_learning:
            return
        self._away_learning = False
        self._away_outlier_streak = 0
        self.last_reason = "away_learning_stopped"

    @property
    def away_learning(self) -> bool:
        return self._away_learning

    @property
    def baseline_drift_suspect(self) -> bool:
        """True when learned samples pushed the baseline past its drift bound."""
        return self._baseline_drift_suspect

    def _drift_limit(self) -> float:
        """Allowed distance of a learned sample from the drift anchor.

        ``max(MAX_BASELINE_DRIFT_ABS, BASELINE_DRIFT_SIGMAS * MAD * anchor)``
        scaled by anchor spread, then bounded by ``BASELINE_DRIFT_ABS_CAP``
        and — for a usable occupied reference — by half the demonstrated
        empty-to-occupied gap, so the bound can never exceed what the
        calibration itself proved distinguishable.
        """
        anchor_med, anchor_mad = self._baseline_anchor
        limit = min(max(MAX_BASELINE_DRIFT_ABS,
                        BASELINE_DRIFT_SIGMAS * MAD_SCALE * anchor_mad),
                    BASELINE_DRIFT_ABS_CAP)
        occupied_center, _separation, reference = self._reference()
        if reference == "usable" and occupied_center is not None:
            gap = occupied_center - anchor_med
            if gap > MIN_EFFECT:
                limit = min(limit, max(MAX_BASELINE_DRIFT_ABS,
                                       BASELINE_DRIFT_GAP_FRACTION * gap))
        return limit

    def _drift_exceeded(self, sample: float) -> bool:
        """True when ``sample`` sits beyond the allowed drift from the anchor."""
        if self._baseline_anchor is None:
            return False
        return abs(sample - self._baseline_anchor[0]) > self._drift_limit()

    def learn_empty(self, value: float | None, *,
                    link_evidence: Iterable[tuple[str, float]] | None = None,
                    source: str = "away_learning") -> bool:
        """Fold one declared-empty sample into the empty baseline.

        Returns ``True`` when the sample was accepted. While a baseline
        exists, samples must stay within ``AWAY_BAND_SIGMAS`` robust units
        of its median; a run of ``AWAY_SHIFT_STREAK`` consecutive
        out-of-band samples is accepted as a sustained new empty level
        (e.g. furniture moved while away), which also keeps tracking
        further samples until they fall back inside the band.

        ``source="away_learning"`` (default) requires the away-mode flag;
        ``source="auto_calibration"`` is the explicit path for committed
        self-calibration windows and bypasses only that flag — the band,
        streak and drift-bound checks apply identically.
        """
        if self.state == "capturing":
            return False
        if source == "away_learning":
            if not self._away_learning:
                return False
        elif source != "auto_calibration":
            raise ValueError("source must be 'away_learning' or 'auto_calibration'")
        sample = _unit(value)
        if sample is None:
            return False
        if self.baseline_ready:
            center, mad = _stats(self._baseline)
            band = max(MIN_EFFECT, AWAY_BAND_SIGMAS * MAD_SCALE * mad)
            if abs(sample - center) > band:
                self._away_outlier_streak += 1
                if self._away_outlier_streak < AWAY_SHIFT_STREAK:
                    return False
            else:
                self._away_outlier_streak = 0
        if self._drift_exceeded(sample):
            # A sustained run reached beyond the drift bound from the last
            # trusted empty reference: the "empty" declaration was probably
            # wrong (e.g. people still home). Flag the room for recalibration
            # instead of silently absorbing occupancy into the reference.
            self._baseline_drift_suspect = True
            self.last_reason = "baseline_drift_suspect"
            return False
        self._baseline.append(sample)
        self._link_samples_into(self._link_empty, link_evidence)
        self._baseline_links = len(self._link_empty)
        if self._baseline_anchor is None and self.baseline_ready:
            # Baseline grown purely by away learning gets its first-ready
            # anchor so subsequent drift is still bounded.
            self._baseline_anchor = _stats(self._baseline)
        return True

    def learn_occupied(self, value: float | None, *, kind: str,
                       link_evidence: Iterable[tuple[str, float]] | None = None
                       ) -> bool:
        """Fold one confirmed-occupied sample into the occupied reference.

        ``kind`` is ``"active"`` (motion/media evidence) or ``"quiet"``
        (resting-occupant evidence). There is still only one occupied
        reference for scoring; the kind is bookkeeping for the quiet-share
        cap and diagnostics. Quiet samples are refused once they would push
        the quiet share of the reference past ``MAX_QUIET_SHARE``.
        """
        if kind not in ("active", "quiet"):
            raise ValueError("kind must be 'active' or 'quiet'")
        if self.state == "capturing":
            return False
        sample = _unit(value)
        if sample is None:
            return False
        if kind == "quiet":
            quiet = sum(1 for k in self._occupied_kinds if k == "quiet")
            if (quiet + 1) / (len(self._occupied) + 1) > MAX_QUIET_SHARE:
                return False
        self._occupied.append(sample)
        self._occupied_kinds.append(kind)
        self._link_samples_into(self._link_occupied, link_evidence)
        return True

    def teach(self, kind: str,
              samples: Iterable[tuple[float | None,
                                      Iterable[tuple[str, float]] | None]]
              ) -> int:
        """Commit a user-declared instant calibration from recent samples.

        ``kind`` is ``"empty"`` or ``"occupied"``; ``samples`` are
        ``(value, link_evidence)`` pairs collected while the room was in
        the declared state. Like an explicit capture, the declaration is
        trusted ground truth: the reference is *replaced* (not appended
        to), the drift anchor is reset and a suspect flag cleared — this
        is the fast path for everyday recalibration. Returns the number
        of samples committed, or 0 when too few usable samples were
        supplied or a capture session owns the room.
        """
        if kind not in ("empty", "occupied"):
            raise ValueError("kind must be 'empty' or 'occupied'")
        if self.state == "capturing":
            return 0
        values: list[float] = []
        links: dict[str, deque[float]] = {}
        for value, pairs in samples:
            sample = _unit(value)
            if sample is None:
                continue
            values.append(sample)
            self._link_samples_into(links, pairs)
            if len(values) >= self.baseline_window:
                break
        if len(values) < TEACH_MIN_SAMPLES:
            return 0
        reference = deque(values, maxlen=self.baseline_window)
        if kind == "empty":
            self._baseline = reference
            self._link_empty = links
            self._baseline_links = len(links)
            # Same trusted-anchor semantics as a fresh empty capture.
            self._baseline_anchor = _stats(reference)
            self._baseline_drift_suspect = False
            self._away_outlier_streak = 0
        else:
            self._occupied = reference
            self._link_occupied = links
            self._occupied_kinds = deque(
                ("active",) * len(reference), maxlen=self.baseline_window)
        self._clear_session()
        self._reset_label()
        self._ineligible_streak = 0
        self.state = "ready" if self.baseline_ready else "learning"
        self.last_reason = f"taught_{kind}"
        return len(values)

    def note_committed_window(self, label: str) -> None:
        """Record one committed self-calibration window for link proposals.

        Called once per ``CommittedWindow`` handed to ``learn_empty`` /
        ``learn_occupied``; only the *count* matters — it gates when
        ``pending_link_weights`` may recompute its proposal.
        """
        if label == "empty":
            self._committed_empty_windows += 1
        elif label in ("occupied", "occupied_active", "occupied_quiet"):
            self._committed_occupied_windows += 1
        else:
            raise ValueError(f"unknown committed window label {label!r}")

    def calibration_stats(self) -> dict:
        """Reference composition for diagnostics (counts, never identity)."""
        active = sum(1 for k in self._occupied_kinds if k == "active")
        quiet = sum(1 for k in self._occupied_kinds if k == "quiet")
        return {
            "empty_samples": len(self._baseline),
            "occupied_samples": len(self._occupied),
            "occupied_active_samples": active,
            "occupied_quiet_samples": quiet,
            "baseline_ready": self.baseline_ready,
            "occupied_reference_ready": self.occupied_reference_ready,
            "committed_empty_windows": self._committed_empty_windows,
            "committed_occupied_windows": self._committed_occupied_windows,
            # Mann-Whitney separation of each occupied kind against the
            # empty reference; None until both sides have samples.
            "auc_active_vs_empty": self._kind_auc("active"),
            "auc_quiet_vs_empty": self._kind_auc("quiet"),
        }

    def _kind_auc(self, kind: str) -> float | None:
        if not self.baseline_ready:
            return None
        values = [v for v, k in zip(self._occupied, self._occupied_kinds)
                  if k == kind]
        return _auc(self._baseline, values) if values else None

    def adapt(self, value: float | None, *,
              link_evidence: Iterable[tuple[str, float]] | None = None) -> bool:
        """Fold one in-band sample into the empty baseline while calibrated.

        Label-free continuous adaptation behind the ``adaptive_baseline``
        option: only samples within ``ADAPT_BAND_SIGMAS`` robust units of the
        baseline median are absorbed; out-of-band samples are skipped without
        streak promotion, so sustained occupancy cannot silently re-center
        the reference the way ``AWAY_SHIFT_STREAK`` deliberately allows
        during a declared-away window. Never trains from own predictions —
        the caller supplies fresh measured aggregates only.
        """
        if self.state == "capturing" or not self.baseline_ready:
            return False
        sample = _unit(value)
        if sample is None:
            return False
        center, _mad = _stats(self._baseline)
        # Band width comes from the *anchor* baseline's spread, not the
        # running one: like the link-level noise estimate in B1, the running
        # MAD collapses as in-band samples accumulate and would progressively
        # narrow the admission band (self-truncating adaptation).
        anchor_mad = (self._baseline_anchor[1] if self._baseline_anchor is not None
                      else _mad)
        # A zero-MAD anchor (perfectly flat capture) still implies at least
        # the sensor's resolution; without this floor the adapt band would
        # collapse to MIN_EFFECT and freeze the baseline permanently.
        band = max(MIN_EFFECT, ADAPT_BAND_SIGMAS * MAD_SCALE
                   * max(anchor_mad, POSITIVE_DENSITY_SCALE_FLOOR))
        if abs(sample - center) > band:
            return False
        if self._drift_exceeded(sample):
            self._baseline_drift_suspect = True
            self.last_reason = "baseline_drift_suspect"
            return False
        self._baseline.append(sample)
        self._link_samples_into(self._link_empty, link_evidence)
        self._baseline_links = len(self._link_empty)
        if self._baseline_anchor is None and self.baseline_ready:
            self._baseline_anchor = _stats(self._baseline)
        return True

    def _link_samples_into(self, store: dict[str, deque[float]],
                           pairs: Iterable[tuple[str, float]] | None) -> None:
        seen: set[str] = set()
        for pair in pairs or ():
            if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                continue
            link, raw = pair
            value = _unit(raw)
            if not isinstance(link, str) or not 1 <= len(link) <= 256 or value is None or link in seen:
                continue
            seen.add(link)
            if link in store:
                # Reinsert so dict order tracks most-recently-touched: it is
                # the eviction order used when the store is full below.
                store[link] = store.pop(link)
            else:
                if len(store) >= MAX_LEARNED_LINKS:
                    # Full: evict the stalest link instead of dropping every
                    # new id, so feed/matter link churn cannot permanently
                    # starve legitimate new evidence.
                    store.pop(next(iter(store)))
                store[link] = deque(maxlen=self.baseline_window)
            store[link].append(value)

    def apply_pending_link_weights(self) -> bool:
        """Opt in to a new scale; existing room references must be recaptured."""
        if self.state == "capturing":
            return False
        proposed = self.pending_link_weights
        if proposed is None:
            return False
        self.reset()
        self._link_weights = proposed
        self.last_reason = "link_weights_updated_recalibrate"
        return True

    def update(self, value: float | None, *, eligible: bool,
               link_evidence: Iterable[tuple[str, float]] | None = None,
               quality: float | None = None,
               now: datetime | None = None) -> dict:
        """Process one fresh poll. If quality is omitted, the caller gates it.

        ``now`` timestamps the poll for the asymmetric hysteresis hold; it
        defaults to the wall clock. ``link_evidence`` may be any iterable —
        it is materialized once so generators are not consumed twice.
        """
        self.last_eval = None
        moment = now or datetime.now(UTC)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        pairs = (tuple(link_evidence) if link_evidence is not None else None)
        sample = _unit(value)
        quality_value = _unit(quality)
        quality_ok = quality is None or (quality_value is not None and quality_value >= self.quality_gate)
        if not eligible or sample is None or not quality_ok:
            self._ineligible_streak = min(self.stale_after, self._ineligible_streak + 1)
            self._on_streak = 0
            if self.state == "ready" and self._ineligible_streak >= self.stale_after:
                self.state = "stale"
                self._reset_label()
                self.last_reason = "stale_no_eligible_samples"
            return self._result(None, "unknown", ("no_eligible_sample",))

        self._ineligible_streak = 0
        if self.state == "capturing":
            self._capture_buffer.append(sample)
            self._capture_remaining = max(0, self.min_baseline - len(self._capture_buffer))
            self._capture_link_sample(pairs)
            return self._result(None, "unknown", ("capture_in_progress",))
        if not self.baseline_ready:
            return self._result(None, "unknown", ("baseline_incomplete",))
        if self.state == "stale":
            self.last_reason = "recovered_eligible_samples"
        self.state = "ready"
        link_count = len(pairs) if pairs is not None else None
        self._decision_window.append(sample)
        return self._score(sample, link_count=link_count, now=moment)

    def _capture_link_sample(self, pairs: Iterable[tuple[str, float]] | None) -> None:
        self._link_samples_into(self._capture_links, pairs)

    def _reference(self) -> tuple[float | None, float | None, str]:
        if not self.baseline_ready or not self.occupied_reference_ready:
            return None, None, "missing"
        med_e, mad_e = _stats(self._baseline)
        med_o, mad_o = _stats(self._occupied)
        separation = (med_o - med_e) / max(MIN_EFFECT, MAD_SCALE * max(mad_e, mad_o))
        if med_o < med_e:
            return med_o, separation, "inverted"
        return med_o, separation, "usable" if separation >= MIN_OCCUPIED_SEPARATION else "weak"

    def _validate_capture_quality(self, kind: str, reference: tuple[float | None, float | None, str]) -> str | None:
        """Return warning message if capture quality is suspect, else None."""
        if kind != "occupied":
            return None
        _, separation, status = reference
        if status == "inverted":
            return ("Occupied reference shows LOWER RF evidence than empty baseline. "
                    "This is physically inverted - presence should increase RF disturbance. "
                    "Possible causes: capture contamination (room not truly empty during baseline), "
                    "interference from outside sources, or network topology issues. "
                    "Re-capture with strict empty baseline and verify no movement during capture.")
        if status == "weak":
            return (f"Occupied reference separation is weak ({separation:.2f} < {MIN_OCCUPIED_SEPARATION}). "
                    "Detection reliability may be poor. Consider re-capturing with more movement "
                    "or check for environmental interference.")
        return None

    @staticmethod
    def _two_part(values: Iterable[float], x: float) -> tuple[float, float, float]:
        """Two-part density model for a 0..1 reference: (density, p0, exceedance).

        The empty room aggregate is usually *exactly* 0.0, so a plain robust
        Gaussian would give that mass probability zero and every tiny positive
        value an absurd density ratio. Instead the reference is split into a
        point mass ``p0`` at zero and a positive part modelled as a robust
        Gaussian (median / MAD sigma, floored). ``exceedance`` is the
        add-half-smoothed P(reference >= x), kept as a fallback score when no
        occupied reference exists.
        """
        data = [v for v in values]
        n = len(data)
        if n == 0:
            return DENSITY_EPS, 0.0, 1.0
        zeros = sum(1 for v in data if v == 0.0)
        p0 = zeros / n
        pos = [v for v in data if v > 0.0]
        if pos:
            med = median(pos)
            spread = max(POSITIVE_DENSITY_SCALE_FLOOR,
                         MAD_SCALE * median(abs(v - med) for v in pos))
        else:
            med, spread = 0.0, POSITIVE_DENSITY_SCALE_FLOOR
        if x <= 0.0:
            density = p0
            # P(X >= 0) = 1 for unit-scale evidence.
            exceedance = 1.0
        else:
            z = (x - med) / spread
            density = ((1.0 - p0) * exp(-0.5 * z * z)
                       / (spread * sqrt(2.0 * pi))) if pos else 0.0
            # Survival of the positive part under a *wider* scale floor than
            # the density: with a perfectly flat baseline the raw empirical
            # exceedance is 0 for any unseen value, which would saturate the
            # fallback score. MIN_SCORE_SCALE keeps mid-range margins graded,
            # matching the role it played for the old logit score.
            wide = max(MIN_SCORE_SCALE, spread)
            zw = (x - med) / wide
            exceedance = (1.0 - p0) * 0.5 * erfc(zw / sqrt(2.0)) if pos else 0.0
        return density, p0, exceedance

    def _score(self, value: float, *, link_count: int | None = None,
               now: datetime | None = None) -> dict:
        # The decision runs on the median of the recent eligible window so a
        # single-poll spike cannot flip the label; ``value`` stays the raw
        # sample for last_eval diagnostics.
        decision_value = median(self._decision_window)
        center, mad = _stats(self._baseline)
        scale = max(MIN_SCORE_SCALE, MAD_SCALE * mad)
        boundary = center + max(MIN_EFFECT, EMPTY_MARGIN_SIGMAS * MAD_SCALE * mad)
        occupied_center, separation, reference = self._reference()
        evidence = ["room_presence_model", MODEL_VERSION]
        if (self._baseline_links and link_count
                and not LINK_COVERAGE_RATIO[0] <= link_count / self._baseline_links
                <= LINK_COVERAGE_RATIO[1]):
            evidence.append("link_coverage_changed")
        if self._baseline_drift_suspect:
            evidence.append("baseline_drift_suspect")
        # Only use occupied reference for boundary if it's usable, not inverted or weak
        if reference == "usable" and occupied_center is not None:
            boundary = max(boundary, (center + occupied_center) / 2)
            evidence.append("occupied_reference")
        elif reference == "inverted":
            # Inverted reference: occupied shows LOWER evidence than empty.
            # The occupied model is excluded from the likelihood ratio below;
            # the boundary additionally demands an additive margin in robust
            # baseline units so a backwards calibration cannot lower the bar.
            evidence.append("inverted_occupied_reference_ignored")
            boundary += INVERTED_REFERENCE_MARGIN_SIGMAS * scale
        elif reference == "weak":
            evidence.append("weak_reference_separation")
        # The configured threshold shifts the decision boundary in robust
        # units, preserving its meaning now that the score is a likelihood.
        # ``threshold=None`` selects the automatic boundary: a
        # precision-weighted midpoint between the empty baseline center and
        # the occupied reference center, clamped so it never drops to the
        # empty side or rises above the occupied median. Without a usable
        # occupied reference auto degrades to the fixed 0.55 behaviour
        # (zero logit shift).
        if self.threshold is None:
            if reference == "usable" and occupied_center is not None:
                _, mad_occupied = _stats(self._occupied)
                scale_occupied = max(MIN_SCORE_SCALE, MAD_SCALE * mad_occupied)
                auto_boundary = (center / scale
                                 + occupied_center / scale_occupied) / (1 / scale + 1 / scale_occupied)
                boundary = min(max(center + MIN_EFFECT, auto_boundary), occupied_center)
        else:
            threshold_logit = _logit(self.threshold)
            boundary = max(center + MIN_EFFECT,
                           boundary + scale * (threshold_logit - _logit(0.55)))
        if boundary > 1:
            evidence.append("no_score_headroom")

        # Score = likelihood ratio between the occupied and empty reference
        # densities when a usable occupied capture exists; otherwise the
        # complement of the empty exceedance probability. Both component
        # likelihoods are exposed for Bayes-style fusion (e.g. Area Occupancy
        # Detection) — they are densities under each hypothesis, not
        # posteriors.
        likelihood_empty, _p0_empty, exceedance = self._two_part(self._baseline, decision_value)
        likelihood_occupied: float | None = None
        if reference == "usable":
            likelihood_occupied, _p0_occ, _ = self._two_part(self._occupied, decision_value)
            lr = ((likelihood_occupied + DENSITY_EPS)
                  / (likelihood_empty + DENSITY_EPS))
            lr = min(1e4, max(1e-4, lr))
            score = lr / (1.0 + lr)
        else:
            score = 1.0 - exceedance
        # Safeguard: rooms without a *usable* occupied reference should be
        # cautious about "occupied" labels — the capture cannot prove the
        # room was distinguishable. Missing references suppress moderate
        # scores (<0.8); weak separations demand an even higher bar (<0.9)
        # because overlapping references cannot reliably separate the
        # hypotheses. A drift-suspect baseline is equally untrusted: the
        # empty level may have absorbed occupancy, so moderate occupied
        # claims are suppressed the same way. Only very strong evidence
        # still reports occupied.
        suppress_below = (SUPPRESSED_SCORE_NO_REFERENCE if reference == "missing"
                          else SUPPRESSED_SCORE_WEAK_REFERENCE
                          if reference == "weak" or self._baseline_drift_suspect
                          else None)
        suppress_flag = ("occupied_label_suppressed_no_reference"
                         if reference == "missing"
                         else "occupied_label_suppressed_baseline_drift"
                         if self._baseline_drift_suspect and reference != "missing"
                         else "occupied_label_suppressed_weak_reference")
        rank = _rank(self._baseline, decision_value)
        margin = decision_value - boundary
        candidate = "occupied" if margin >= 0 else "clear"
        if (suppress_below is not None and candidate == "occupied"
                and score < suppress_below):
            candidate = "unknown"
            evidence.append(suppress_flag)
        if boundary > 1:
            self._reset_label()
            label = "unknown"
        else:
            label = self._apply_label_hysteresis(candidate, now or datetime.now(UTC))
        self.last_eval = {
            "value": round(decision_value, 4), "raw_value": round(value, 4),
            "baseline_median": round(center, 4),
            "baseline_spread": round(mad, 4), "baseline_percentile": round(rank * 100, 1),
            "occupied_median": occupied_center,
            "occupied_percentile": round(_rank(self._occupied, decision_value) * 100, 1) if self.occupied_reference_ready else None,
            "reference_separation": round(separation, 3) if separation is not None else None,
            "occupied_reference_status": reference, "decision_boundary": round(boundary, 4),
            "likelihood_empty": round(likelihood_empty, 6),
            "likelihood_occupied": (round(likelihood_occupied, 6)
                                    if likelihood_occupied is not None else None),
            "candidate_label": candidate if boundary <= 1 else "unknown",
            "baseline_links": self._baseline_links or None, "evidence_links": link_count,
            "baseline_drift_suspect": self._baseline_drift_suspect,
            "baseline_drift_limit": (round(self._drift_limit(), 4)
                                     if self._baseline_anchor is not None else None),
        }
        return self._result(round(score, 4) if label != "unknown" else None, label, tuple(evidence))

    def _apply_label_hysteresis(self, candidate: str, now: datetime) -> str:
        """Asymmetric hysteresis: fast ON, slow OFF.

        Turning ``occupied`` requires ``on_polls`` consecutive occupied
        candidates; once occupied, the label only returns to ``clear`` after
        clear candidates have persisted for ``off_hold_seconds`` of
        wall-clock time (measured from the first contrary candidate, so a
        long occupancy does not make the release instant).
        """
        if candidate not in ("occupied", "clear"):
            # Suppressed/eval-only candidates (e.g. "unknown" without an
            # occupied reference) bypass hysteresis without corrupting the
            # stable label.
            return candidate
        if self._stable_label is None:
            self._stable_label = candidate
            return candidate
        if candidate == "occupied":
            self._clear_since = None
            if self._stable_label != "occupied":
                self._on_streak += 1
                if self._on_streak >= max(1, self.on_polls):
                    self._stable_label = "occupied"
                    self._on_streak = 0
            return self._stable_label
        # candidate == "clear"
        self._on_streak = 0
        if self._stable_label == "occupied":
            if self.off_hold_seconds <= 0:
                self._stable_label = "clear"
                self._clear_since = None
                return "clear"
            if self._clear_since is None:
                self._clear_since = now
            if (now - self._clear_since).total_seconds() >= self.off_hold_seconds:
                self._stable_label = "clear"
                self._clear_since = None
            return self._stable_label
        self._stable_label = "clear"
        return "clear"

    def _result(self, score: float | None, label: str, evidence: tuple[str, ...]) -> dict:
        return {"probability": score, "label": label,
                "confidence": f"heuristic_{MODEL_VERSION}" if score is not None else "unavailable",
                "model_state": self.state, "model_version": MODEL_VERSION, "evidence": evidence}

    def to_dict(self) -> dict:
        """Persist committed calibration, not live capture or inference state."""
        return {"version": MODEL_VERSION, "room_id": self.room_id,
                "state": "ready" if self.baseline_ready else "learning", "capture_kind": "empty",
                "baseline": list(self._baseline), "occupied": list(self._occupied),
                "occupied_kinds": list(self._occupied_kinds),
                "baseline_window": self.baseline_window, "min_baseline": self.min_baseline,
                "quality_gate": self.quality_gate, "threshold": self.threshold,
                "stale_after": self.stale_after, "on_polls": self.on_polls,
                "off_hold_seconds": self.off_hold_seconds,
                "last_reason": self.last_reason if self.state not in ("capturing", "stale") else "restored",
                "baseline_links": self._baseline_links,
                "link_weights": dict(self._link_weights),
                "link_empty": {k: list(v) for k, v in self._link_empty.items()},
                "link_occupied": {k: list(v) for k, v in self._link_occupied.items()},
                "capture_quality_warning": self._capture_quality_warning,
                "baseline_anchor": ([self._baseline_anchor[0], self._baseline_anchor[1]]
                                    if self._baseline_anchor is not None else None),
                "baseline_drift_suspect": self._baseline_drift_suspect}

    @classmethod
    def from_dict(cls, data: dict) -> RoomPresenceModel:
        def integer(key: str, default: int, minimum: int = 1) -> int:
            try:
                return _integer(data.get(key, default), key, minimum)
            except ValueError:
                return default

        def number(key: str, default: float):
            raw = data.get(key, default)
            # ``None`` is the automatic threshold: it round-trips as-is
            # instead of falling back to the numeric default.
            if key == "threshold" and raw is None:
                return None
            try:
                value = _number(raw, key)
            except ValueError:
                return default
            return default if key == "threshold" and not 0 < value < 1 else value

        window = integer("baseline_window", DEFAULT_BASELINE_WINDOW)
        # ``on_polls``/``off_hold_seconds`` replace ``hysteresis_polls``; fall
        # back to the legacy field so pre-v12 persisted models still load
        # (the version check below forces recalibration anyway).
        on_polls = integer("on_polls",
                           integer("hysteresis_polls", DEFAULT_ON_POLLS, 0), 0)
        try:
            off_hold = float(data.get("off_hold_seconds", DEFAULT_OFF_HOLD_SECONDS))
            if not isfinite(off_hold) or off_hold < 0:
                off_hold = DEFAULT_OFF_HOLD_SECONDS
        except (TypeError, ValueError):
            off_hold = DEFAULT_OFF_HOLD_SECONDS
        model = cls(str(data.get("room_id", "room")), baseline_window=window,
                    min_baseline=min(window, integer("min_baseline", DEFAULT_MIN_BASELINE)),
                    quality_gate=number("quality_gate", DEFAULT_QUALITY_GATE),
                    threshold=number("threshold", 0.55), stale_after=integer("stale_after", DEFAULT_STALE_AFTER),
                    on_polls=on_polls, off_hold_seconds=off_hold)
        if data.get("version") != MODEL_VERSION:
            model.last_reason = "model_version_changed_recalibrate"
            return model

        def values(raw: object) -> deque[float]:
            out: deque[float] = deque(maxlen=window)
            if isinstance(raw, (list, tuple)):
                for item in raw:
                    value = _unit(item)
                    if value is not None:
                        out.append(value)
            return out

        def links(raw: object) -> dict[str, deque[float]]:
            out: dict[str, deque[float]] = {}
            if isinstance(raw, dict):
                for key, items in raw.items():
                    if len(out) >= MAX_LEARNED_LINKS:
                        break
                    if isinstance(key, str) and 1 <= len(key) <= 256 and (sample := values(items)):
                        out[key] = sample
            return out

        model._baseline = values(data.get("baseline"))
        model._occupied = values(data.get("occupied"))
        # Occupied kinds are diagnostic bookkeeping: missing or mismatched
        # data degrades to all-"active", which is the conservative default
        # (manual captures are active evidence).
        kinds_raw = data.get("occupied_kinds")
        if (isinstance(kinds_raw, (list, tuple))
                and len(kinds_raw) == len(model._occupied)
                and all(k in ("active", "quiet") for k in kinds_raw)):
            model._occupied_kinds = deque(kinds_raw, maxlen=window)
        else:
            model._occupied_kinds = deque(
                ("active",) * len(model._occupied), maxlen=window)
        model._link_empty = links(data.get("link_empty"))
        model._link_occupied = links(data.get("link_occupied"))
        weights = data.get("link_weights")
        if isinstance(weights, dict):
            for key, raw in weights.items():
                if len(model._link_weights) >= MAX_LEARNED_LINKS:
                    break
                value = _unit(raw)
                if isinstance(key, str) and 1 <= len(key) <= 256 and value is not None and LINK_WEIGHT_MIN <= value < 1:
                    model._link_weights[key] = value
        try:
            model._baseline_links = max(0, _integer(data.get("baseline_links", 0),
                                                    "baseline_links", 0))
        except ValueError:
            model._baseline_links = 0
        model.state = "ready" if model.baseline_ready else "learning"
        model.last_reason = str(data.get("last_reason") or "restored")[:200]
        # Restore capture quality warning if present
        warning = data.get("capture_quality_warning")
        model._capture_quality_warning = str(warning)[:500] if warning else None
        # Restore the drift anchor defensively: only finite floats in the
        # plausible ranges (baseline values are unit-scale, MAD <= 0.5).
        anchor = data.get("baseline_anchor")
        if isinstance(anchor, (list, tuple)) and len(anchor) == 2:
            med, mad = anchor
            if (all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in anchor)
                    and isfinite(med) and isfinite(mad)
                    and 0 <= med <= 1 and 0 <= mad <= 0.5):
                model._baseline_anchor = (float(med), float(mad))
        model._baseline_drift_suspect = data.get("baseline_drift_suspect") is True
        return model


def capture_status(model_state: dict[str, Any]) -> dict[str, Any]:
    """Return the public capture status fields consumed by diagnostics."""
    status = _capture_status_impl(model_state)
    light = _calibration_light(model_state.get("calibration"))
    if light is not None:
        status["calibration_light"] = light
    return status


def _calibration_light(calibration: dict[str, Any] | None) -> str | None:
    """Status light for self-calibration: maturing, ready, or indistinguishable.

    ``quiet_indistinguishable`` means quiet occupancy cannot be separated from
    empty (AUC below 0.6 with at least 30 committed quiet samples). Returns
    ``None`` when no self-calibration has run, so manual-only rooms are
    unaffected.
    """
    if not isinstance(calibration, dict):
        return None
    mode = calibration.get("mode")
    if mode not in ("auto", "mixed"):
        return None
    auc_quiet = calibration.get("auc_quiet_vs_empty")
    quiet_samples = calibration.get("occupied_quiet_samples") or 0
    if (isinstance(auc_quiet, (int, float)) and quiet_samples >= 30
            and auc_quiet < 0.6):
        return "quiet_indistinguishable"
    if calibration.get("bootstrap_satisfied"):
        return "ready"
    return "maturing"


def _capture_status_impl(model_state: dict[str, Any]) -> dict[str, Any]:
    """Return the public capture status fields consumed by diagnostics."""
    state = model_state.get("state", "learning")
    kind = model_state.get("capture_kind") or "empty"
    reason = str(model_state.get("last_reason") or "")
    quality_warning = model_state.get("capture_quality_warning")
    last_result = None
    if "recalibrate" in reason:
        last_result = "recalibration_required"
    elif "partial_coverage" in reason:
        last_result = "capture_finished_partial_coverage"
    elif "with_warning" in reason:
        last_result = "capture_finished_with_warning"
    elif reason.endswith("capture_complete"):
        last_result = "capture_finished"
    elif reason == "capture_aborted":
        last_result = "capture_aborted"
    elif reason.endswith("capture_requested"):
        last_result = "capture_started"
    elif reason == "reset":
        last_result = "model_reset"
    result = {"last_capture_result": last_result, "detail": "", "instruction": ""}
    if state == "capturing":
        elapsed = model_state.get("capture_elapsed_seconds") or 0
        minimum = model_state.get("capture_min_seconds") or 0
        covered = model_state.get("capture_links_covered")
        total = model_state.get("capture_links_total")
        samples = model_state.get("capture_samples")
        parts = [f"{int(elapsed // 60)}:{int(elapsed % 60):02d} elapsed"]
        if total and covered is not None:
            parts.append(f"links heard {covered}/{total}")
        if samples is not None:
            parts.append(f"samples {samples}")
        parts.append(f"min. {minimum / 60:g} min")
        return {**result, "status": f"Capturing {kind} baseline", "detail": " · ".join(parts),
                "instruction": ("Keep someone in the room and move between different spots until the capture completes."
                                if kind == "occupied" else "Keep the room empty until the capture completes.")}
    if state == "learning" and model_state.get("away_learning"):
        return {**result, "status": "Away mode: learning empty baseline",
                "instruction": "Keep every monitored area empty while away mode is on."}
    if state == "ready":
        detail = f"baseline {model_state.get('baseline_samples', 0)} samples"
        if model_state.get("occupied_reference"):
            detail += f" · occupied reference {model_state.get('occupied_samples', 0)} samples"
        if quality_warning:
            warning = (quality_warning[:100] + "..."
                       if len(quality_warning) > 100 else quality_warning)
            detail += f" · ⚠️ {warning}"
        if model_state.get("baseline_drift_suspect"):
            return {**result, "status": "Baseline suspect: recapture empty baseline",
                    "detail": detail,
                    "instruction": ("Away or adaptive learning detected sustained drift beyond the "
                                    "trusted empty baseline — the room was probably not empty. "
                                    "Recapture the empty baseline with the room verified empty.")}
        return {**result, "status": "Calibrated" if not quality_warning else "Calibrated (with warning)",
                "detail": detail, "instruction": quality_warning or ""}
    if state == "stale":
        return {**result, "status": "Stale: insufficient fresh data",
                "instruction": "Check that the room's Thread devices are reachable."}
    if "recalibrate" in reason:
        return {**result, "status": "Recalibration needed",
                "instruction": ("The score scale changed. Repeat “Capture "
                                "empty baseline” with the room empty, then "
                                "“Capture occupied baseline” with someone "
                                "moving inside it — this happens once per "
                                "model or weight update.")}
    if model_state.get("next_step") == "empty_capture_required":
        return {**result, "status": "Calibration incomplete", "detail": "empty baseline missing",
                "instruction": "Capture an empty baseline and keep the room empty throughout."}
    return {**result, "status": "Needs calibration",
            "instruction": "Capture an empty baseline first. An occupied capture is optional."}
