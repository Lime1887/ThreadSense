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

# v4: link-scope-weighted room aggregation and top-links mean scoring —
# stored v3 baselines are reset on load because the aggregate score
# distribution changed.
# v3: symmetric drift-tracking band.
MODEL_VERSION = "room-presence-v4"
DEFAULT_BASELINE_WINDOW = 120
DEFAULT_MIN_BASELINE = 30
DEFAULT_QUALITY_GATE = 0.5
DEFAULT_STALE_AFTER = 10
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
    # Diagnostics of the most recent successful score evaluation; transient,
    # deliberately not persisted. ``None`` while no score was produced.
    last_eval: dict | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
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
        self._capture_remaining = self.min_baseline
        self.last_reason = f"{kind}_capture_requested"

    def complete_capture(self) -> None:
        """Commit the session buffer into the reference deque."""
        if self.state != "capturing" or not self._capture_buffer:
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
        self._capture_remaining = 0
        self.state = "ready" if self.baseline_ready else "learning"
        self.capture_kind = "empty"
        self.last_reason = "capture_aborted"

    def reset(self) -> None:
        self._baseline.clear()
        self._occupied.clear()
        self._capture_buffer.clear()
        self._capture_remaining = 0
        self._ineligible_streak = 0
        self.state = "learning"
        self.capture_kind = "empty"
        self.last_reason = "reset"

    # -- scoring -----------------------------------------------------------------

    def update(self, value: float | None, *, eligible: bool) -> dict:
        """Fold one room score sample in and return the model output."""
        self.last_eval = None
        if value is None or not eligible:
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
        if abs(z) <= DRIFT_ADMISSION_Z:
            self._baseline.append(value)

    def _score(self, value: float) -> dict:
        med_e, mad_e = _robust_stats(self._baseline)
        if med_e is None:
            return self._result(None, "unknown", "unavailable", self._public_state(),
                                ("baseline_empty",))
        evidence = ["room_presence_model", MODEL_VERSION]
        occupied_median = None
        separation = None
        if len(self._occupied) >= self.min_baseline:
            med_o, mad_o = _robust_stats(self._occupied)
            d_empty = _dist(value, med_e, mad_e)
            d_occ = _dist(value, med_o, mad_o) if med_o is not None else 1e9
            # Closer to the occupied reference than to the empty baseline
            # pushes the score up; equal distance sits at ~0.5.
            z = (d_empty - d_occ) * 0.75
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
            z = (value - med_e) / max(1.4826 * (mad_e or 0.0), _SCORE_EPS) - 1.0
        probability = 1.0 / (1.0 + math.exp(-z))
        probability = round(min(0.99, max(0.01, probability)), 4)
        label = "occupied" if probability >= self.threshold else "clear"
        # Expose the evaluation so users can see *why* a score is what it is:
        # where the value sits vs. baseline median/spread in robust-SD units.
        self.last_eval = {
            "value": round(value, 4),
            "baseline_median": round(med_e, 4),
            "baseline_spread": round(mad_e or 0.0, 4),
            "occupied_median": (round(occupied_median, 4)
                                if occupied_median is not None else None),
            "reference_separation": (round(separation, 3)
                                     if separation is not None else None),
            "score_logit": round(z, 3),
        }
        return self._result(probability, label, "model_v2_heuristic", "ready", tuple(evidence))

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

    # -- persistence ----------------------------------------------------------------

    def to_dict(self) -> dict:
        return {"version": MODEL_VERSION, "room_id": self.room_id, "state": self.state,
                "capture_kind": self.capture_kind, "baseline": list(self._baseline),
                "occupied": list(self._occupied), "capture_remaining": self._capture_remaining,
                "capture_buffer": list(self._capture_buffer),
                "baseline_window": self.baseline_window, "min_baseline": self.min_baseline,
                "quality_gate": self.quality_gate, "threshold": self.threshold,
                "stale_after": self.stale_after, "last_reason": self.last_reason}

    @classmethod
    def from_dict(cls, data: dict) -> "RoomPresenceModel":
        def _vals(key):
            return [float(v) for v in data.get(key, []) if isinstance(v, (int, float))]
        model = cls(
            room_id=str(data.get("room_id", "room")),
            baseline_window=int(data.get("baseline_window", DEFAULT_BASELINE_WINDOW)),
            min_baseline=int(data.get("min_baseline", DEFAULT_MIN_BASELINE)),
            quality_gate=float(data.get("quality_gate", DEFAULT_QUALITY_GATE)),
            threshold=float(data.get("threshold", 0.55)),
            stale_after=int(data.get("stale_after", DEFAULT_STALE_AFTER)),
            state=str(data.get("state", "learning")),
            capture_kind=str(data.get("capture_kind", "empty")),
        )
        model._baseline = deque(_vals("baseline")[-model.baseline_window:],
                                maxlen=model.baseline_window)
        model._occupied = deque(_vals("occupied")[-model.baseline_window:],
                                maxlen=model.baseline_window)
        model._capture_remaining = int(data.get("capture_remaining", 0))
        model._capture_buffer = deque(
            _vals("capture_buffer")[-model.baseline_window:],
            maxlen=model.baseline_window)
        model.last_reason = str(data.get("last_reason", "restored"))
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

    if "partial_coverage" in reason:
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
