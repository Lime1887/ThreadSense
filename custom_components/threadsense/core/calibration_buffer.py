"""Quarantine buffer for self-calibration windows (HA-free, deterministic).

Room evidence is labelled per poll by ``CalibrationLabeler`` and appended
here. A window only becomes learnable after ``quarantine_delay`` has passed
*and* (for ``empty`` and wasp-confirmed labels) a future confirm event has
arrived — delayed commit is what makes wrong labels detectable without a
model. See docs/calibration.md.
"""
from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from math import isfinite
from statistics import median
from typing import Any

from .calibration_labels import EMPTY, LABELS, UNKNOWN, LabelDecision


@dataclass(frozen=True)
class BufferTuning:
    quarantine_delay: timedelta = timedelta(minutes=30)
    min_window_empty: timedelta = timedelta(minutes=10)
    min_window_occupied: timedelta = timedelta(minutes=3)
    transition_trim: timedelta = timedelta(minutes=10)
    max_gap: timedelta = timedelta(minutes=5)
    confirm_tolerance: timedelta = timedelta(minutes=15)
    max_samples: int = 2000
    contamination_rank: float = 0.8
    contamination_fraction: float = 0.2


@dataclass(frozen=True)
class CommittedWindow:
    label: str
    reason: str
    start: datetime  # time of first remaining sample
    end: datetime  # time of last remaining sample
    values: tuple[float, ...]
    # Per sample: tuple of (link_id, value) evidence pairs.
    link_evidence: tuple[tuple[tuple[str, float], ...], ...]


@dataclass
class _Window:
    label: str
    reason: str
    confirmed: bool
    samples: list[tuple[datetime, float, tuple[tuple[str, float], ...]]]

    @property
    def start(self) -> datetime:
        return self.samples[0][0]

    @property
    def end(self) -> datetime:
        return self.samples[-1][0]


def _aware(at: datetime) -> datetime:
    if not isinstance(at, datetime) or at.tzinfo is None or at.utcoffset() is None:
        raise ValueError("timestamps must be timezone-aware")
    return at


def _sample_value(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    result = float(value)
    return result if isfinite(result) else None


def _evidence_pairs(raw: Iterable[Any]) -> tuple[tuple[str, float], ...]:
    pairs: list[tuple[str, float]] = []
    for item in raw or ():
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            continue
        link, value = item
        number = _sample_value(value)
        if isinstance(link, str) and link and number is not None:
            pairs.append((link, number))
    return tuple(pairs)


def _rank_against(baseline: Sequence[float], value: float) -> float:
    below = equal = 0
    for x in baseline:
        below += x < value
        equal += x == value
    return (below + 0.5 * equal + 0.5) / (len(baseline) + 1)


class QuarantineBuffer:
    """Per-room pending windows; nothing is learnable straight from ``add``."""

    def __init__(self, room_id: str, tuning: BufferTuning = BufferTuning()) -> None:
        self.room_id = room_id
        self._tuning = tuning
        self._open: _Window | None = None
        self._closed: list[_Window] = []
        self._last_at: datetime | None = None
        self._stored = 0
        self._rejected: dict[str, int] = {}

    # -- properties ---------------------------------------------------------

    @property
    def rejected(self) -> dict[str, int]:
        """Copy of the per-reason rejection counters."""
        return dict(self._rejected)

    @property
    def pending_windows(self) -> int:
        return len(self._closed) + (1 if self._open is not None else 0)

    @property
    def stored_samples(self) -> int:
        return self._stored

    # -- ingestion ----------------------------------------------------------

    def add(self, at: datetime, decision: LabelDecision, value: float | None,
            link_evidence: Iterable[tuple[str, float]] = ()) -> None:
        """Append one labelled poll sample; ``unknown`` closes the window."""
        _aware(at)
        if self._last_at is not None and at < self._last_at:
            raise ValueError("timestamps must not move backwards")
        self._last_at = at
        number = _sample_value(value)
        if number is None:
            return  # missing evidence is ignored and closes nothing
        label = getattr(decision, "label", None)
        reason = getattr(decision, "reason", "") or ""
        if label == UNKNOWN or label not in LABELS:
            # unknown (and anything unrecognised) closes the open window and
            # is never stored.
            self._close_open()
            return
        if self._open is not None and self._open.samples \
                and at - self._open.samples[-1][0] > self._tuning.max_gap:
            self._close_open()
        if self._open is not None and (self._open.label, self._open.reason) != (label, reason):
            self._close_open()
        if self._open is None:
            self._open = _Window(label=label, reason=reason, confirmed=False,
                                 samples=[])
        self._open.samples.append((at, number, _evidence_pairs(link_evidence)))
        self._stored += 1
        self._enforce_capacity()

    def _close_open(self) -> None:
        if self._open is not None and self._open.samples:
            self._closed.append(self._open)
        self._open = None

    def _enforce_capacity(self) -> None:
        """Evict oldest samples once the total exceeds ``max_samples``."""
        while self._stored > self._tuning.max_samples:
            victim = self._closed[0] if self._closed else self._open
            if victim is None or not victim.samples:
                break
            victim.samples.pop(0)
            self._stored -= 1
            if not victim.samples:
                if victim is self._open:
                    self._open = None
                else:
                    self._closed.pop(0)
                self._rejected["overflow"] = self._rejected.get("overflow", 0) + 1

    # -- events -------------------------------------------------------------

    def confirm(self, label: str, at: datetime) -> None:
        """Confirm the newest pending window of ``label`` within tolerance."""
        _aware(at)
        for window in reversed(self._closed):
            if window.label != label or window.confirmed:
                continue
            if timedelta(0) <= at - window.end <= self._tuning.confirm_tolerance:
                window.confirmed = True
            return  # only the newest unconfirmed window is eligible

    def invalidate(self, label: str, reason: str) -> None:
        """Drop every pending window of ``label`` immediately."""
        kept_closed: list[_Window] = []
        dropped = 0
        dropped_samples = 0
        for window in self._closed:
            if window.label == label:
                dropped += 1
                dropped_samples += len(window.samples)
            else:
                kept_closed.append(window)
        self._closed = kept_closed
        if self._open is not None and self._open.label == label:
            dropped += 1
            dropped_samples += len(self._open.samples)
            self._open = None
        if dropped:
            self._stored -= dropped_samples
            self._rejected[reason] = self._rejected.get(reason, 0) + dropped

    # -- commit -------------------------------------------------------------

    def pop_ready(self, at: datetime, *,
                  empty_baseline: Sequence[float] | None = None,
                  occupied_boundary: float | None = None,
                  occupied_reference: Sequence[float] | None = None
                  ) -> list[CommittedWindow]:
        """Return windows whose quarantine elapsed; each is judged once."""
        _aware(at)
        if self._open is not None and self._open.samples \
                and at - self._open.samples[-1][0] > self._tuning.max_gap:
            self._close_open()
        ready: list[CommittedWindow] = []
        while self._closed:
            window = self._closed[0]
            if at - window.end < self._tuning.quarantine_delay:
                break  # windows are time-ordered; later ones are younger
            self._closed.pop(0)
            self._stored -= len(window.samples)
            outcome = self._judge(window, empty_baseline, occupied_boundary,
                                  occupied_reference)
            if isinstance(outcome, CommittedWindow):
                ready.append(outcome)
            else:
                self._rejected[outcome] = self._rejected.get(outcome, 0) + 1
        return ready

    def _judge(self, window: _Window,
               empty_baseline: Sequence[float] | None,
               occupied_boundary: float | None,
               occupied_reference: Sequence[float] | None
               ) -> CommittedWindow | str:
        # Delayed-commit confirmation: empty labels (except manual) and
        # wasp-in-a-box exits must be confirmed by future evidence.
        needs_confirm = ((window.label == EMPTY and window.reason != "manual")
                         or window.reason == "closed_room_motion")
        if needs_confirm and not window.confirmed:
            return "unconfirmed"
        samples = window.samples
        if window.label == EMPTY:
            trim = self._tuning.transition_trim
            lo = samples[0][0] + trim
            hi = samples[-1][0] - trim
            kept = [sample for sample in samples if lo <= sample[0] <= hi]
            if not kept:
                return "too_short"
            min_length = self._tuning.min_window_empty
            if not empty_baseline:
                # First calibration needs a longer empty window.
                min_length *= 2
            if kept[-1][0] - kept[0][0] < min_length:
                return "too_short"
            values = [sample[1] for sample in kept]
            contaminated = self._contamination(values, empty_baseline,
                                               occupied_boundary,
                                               occupied_reference)
            if contaminated is not None:
                return contaminated
            samples = kept
        else:
            if samples[-1][0] - samples[0][0] < self._tuning.min_window_occupied:
                return "too_short"
        return CommittedWindow(
            label=window.label, reason=window.reason,
            start=samples[0][0], end=samples[-1][0],
            values=tuple(sample[1] for sample in samples),
            link_evidence=tuple(sample[2] for sample in samples))

    def _contamination(self, values: list[float],
                       empty_baseline: Sequence[float] | None,
                       occupied_boundary: float | None,
                       occupied_reference: Sequence[float] | None) -> str | None:
        """Reject empty windows whose values look like occupancy."""
        baseline = list(empty_baseline or ())
        if not baseline:
            return None
        ranks = [_rank_against(baseline, value) for value in values]
        if median(ranks) > self._tuning.contamination_rank:
            return "looks_occupied"
        if occupied_boundary is not None:
            share = sum(1 for value in values if value > occupied_boundary) / len(values)
            if share > self._tuning.contamination_fraction:
                return "looks_occupied"
        reference = list(occupied_reference or ())
        if reference:
            window_median = median(values)
            base_median = median(baseline)
            occ_median = median(reference)
            if abs(window_median - occ_median) < abs(window_median - base_median):
                return "nearer_occupied"
        return None


def isolated_rooms(ranks: dict[str, float], *,
                   high: float = 0.8, low: float = 0.6) -> set[str]:
    """Rooms whose evidence rose alone during an absence (pets, missed persons).

    With fewer than two ranked rooms there is nothing to isolate. Exactly one
    room must sit at or above ``high`` while every other room stays at or
    below ``low``; anything else returns an empty set.
    """
    if len(ranks) < 2:
        return set()
    high_rooms = [room for room, rank in ranks.items() if rank >= high]
    if len(high_rooms) != 1:
        return set()
    others_low = all(rank <= low for room, rank in ranks.items()
                     if room != high_rooms[0])
    return {high_rooms[0]} if others_low else set()


def empty_bootstrap_satisfied(windows: Iterable[CommittedWindow]) -> bool:
    """True once committed ``empty`` windows span at least two calendar days."""
    days = {window.start.date() for window in windows if window.label == EMPTY}
    return len(days) >= 2
