"""House-wide calibration labeler for self-calibration (HA-free, deterministic).

Principles (see docs/calibration.md):

- Missing motion is never evidence of emptiness; ``empty`` labels only come
  from positive proof of whole-house absence (or a manual label).
- Labels are asymmetric: ``occupied_*`` comes from positive evidence,
  ``empty`` only from declared/confirmed absence.
- ``unknown`` is the default and is never learned.
- Committed learning is delayed: the quarantine buffer only learns a window
  after future evidence confirms its label.
- The labeler never learns from ThreadSense's own outputs.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

EMPTY = "empty"
OCCUPIED_ACTIVE = "occupied_active"
OCCUPIED_QUIET = "occupied_quiet"
UNKNOWN = "unknown"
LABELS = frozenset({EMPTY, OCCUPIED_ACTIVE, OCCUPIED_QUIET, UNKNOWN})
# Manual labels are explicit user truth, but service spam must not grow the
# list without bound: keep only the most recent
# MAX_MANUAL_LABELS_PER_ROOM non-expired windows per room. Within the
# retained set, label() still resolves overlaps by first-appended-wins.
MAX_MANUAL_LABELS_PER_ROOM = 8

# Entity states that carry no information either way. Anything else that is
# not "home" (zone names like "Arbeit", "not_home", ...) counts as absent.
_INVALID_STATES = frozenset({"", "unknown", "unavailable"})
_PRESENCE_HOME = "home"
_ALARM_AWAY = "armed_away"
_ACTIVITY_ON = "on"
_ACTIVITY_OFF = "off"
_QUIET_ACTIVE_STATES = frozenset({"on", "playing"})
_DOOR_OPEN = "on"
_DOOR_CLOSED = "off"


def _norm(state: object) -> str:
    return str(state).strip().lower() if state is not None else ""


def _aware(at: datetime) -> datetime:
    if not isinstance(at, datetime) or at.tzinfo is None or at.utcoffset() is None:
        raise ValueError("timestamps must be timezone-aware")
    return at


def _valid_state(state: object) -> bool:
    return _norm(state) not in _INVALID_STATES


@dataclass(frozen=True)
class LabelerTuning:
    transition_guard: timedelta = timedelta(minutes=10)
    away_min_duration: timedelta = timedelta(minutes=20)
    source_block: timedelta = timedelta(hours=24)
    exit_confirm_window: timedelta = timedelta(minutes=5)
    # How long a room stays ``occupied_active`` after its activity sensor
    # last reported ``off``. Kept well below ``min_window_occupied`` (3 min)
    # so a single motion pulse alone can never form a committable window;
    # only repeated motion keeps the label alive long enough to learn from.
    activity_hold: timedelta = timedelta(seconds=90)


@dataclass(frozen=True)
class CalibrationSources:
    """Entity ids feeding the labeler; all optional, empty means unused."""

    home_presence: tuple[str, ...] = ()
    alarm: str | None = None
    room_activity: dict[str, tuple[str, ...]] = field(default_factory=dict)
    room_quiet_occupied: dict[str, tuple[str, ...]] = field(default_factory=dict)
    room_doors: dict[str, tuple[str, ...]] = field(default_factory=dict)
    pets_present: bool = False
    pet_access_rooms: frozenset[str] = frozenset()


@dataclass(frozen=True)
class LabelDecision:
    label: str
    reason: str


@dataclass(frozen=True)
class CalibrationEvent:
    kind: str  # "confirm" | "invalidate"
    label: str  # EMPTY | OCCUPIED_QUIET
    room: str | None  # None = whole house
    at: datetime
    reason: str | None = None


def validate_label_source(entity_id: str, *, platform: str | None) -> str | None:
    """Reject entities whose state could reflect ThreadSense's own output.

    Returns ``"self_reference"`` for ThreadSense entities and
    ``"fused_source"`` for fused area-occupancy probabilities (which may
    already contain ThreadSense scores); ``None`` for acceptable sources.
    """
    if platform == "threadsense":
        return "self_reference"
    if platform == "area_occupancy":
        return "fused_source"
    return None


class CalibrationLabeler:
    """Stateful, house-wide labeler driven by observed HA entity states.

    The labeler is deliberately conservative: it only emits ``empty`` for a
    room while the *whole house* is provably absent, and it quarantines every
    automatic label behind future confirmation events.
    """

    def __init__(self, sources: CalibrationSources,
                 tuning: LabelerTuning = LabelerTuning()) -> None:
        self._sources = sources
        self._tuning = tuning
        self._states: dict[str, str] = {}
        self._events: list[CalibrationEvent] = []
        # entity_id -> (kind, room_id|None); first configured category wins.
        self._entities: dict[str, tuple[str, str | None]] = {}
        for entity_id in sources.home_presence:
            self._entities.setdefault(entity_id, ("presence", None))
        if sources.alarm:
            self._entities.setdefault(sources.alarm, ("alarm", None))
        for room, entities in sources.room_activity.items():
            for entity_id in entities:
                self._entities.setdefault(entity_id, ("activity", room))
        for room, entities in sources.room_quiet_occupied.items():
            for entity_id in entities:
                self._entities.setdefault(entity_id, ("quiet", room))
        for room, entities in sources.room_doors.items():
            for entity_id in entities:
                self._entities.setdefault(entity_id, ("door", room))
        self._manual: list[tuple[str, str, datetime, datetime]] = []
        # Whole-house absence tracking.
        self._away_since: datetime | None = None
        self._away_contradicted = False
        self._blocked_until: datetime | None = None
        # Per-room guard timestamps (rule 2 of label()).
        self._presence_changed_at: datetime | None = None
        self._alarm_changed_at: datetime | None = None
        self._door_changed_at: dict[str, datetime] = {}
        self._activity_off_at: dict[str, datetime] = {}
        # room -> deadline until which the last activity ``off`` still
        # counts as occupied (see LabelerTuning.activity_hold).
        self._activity_hold_until: dict[str, datetime] = {}
        # Wasp-in-a-box: armed rooms (closed doors + inside motion) and
        # remembered door exits awaiting a follow-up motion confirmation.
        self._armed: set[str] = set()
        self._pending_exits: dict[str, list[datetime]] = {}

    # -- public API ---------------------------------------------------------

    @property
    def house_away(self) -> bool:
        """Current whole-house absence state (for diagnostics/isolation)."""
        return self._house_away()

    def observe(self, entity_id: str, state: str, at: datetime) -> None:
        """Feed one entity state change; ``at`` must be timezone-aware."""
        _aware(at)
        kind_room = self._entities.get(entity_id)
        if kind_room is None:
            return
        kind, room = kind_room
        previous = self._states.get(entity_id)
        if previous == state:
            return  # unchanged state is not an event
        away_before = self._house_away()
        self._states[entity_id] = state
        away_after = self._house_away()

        if not away_before and away_after:
            # Absence begins: remember when and reset the contradiction flag.
            # A source block from an earlier contradicted absence survives.
            self._away_since = at
            self._away_contradicted = False
        elif away_before and not away_after:
            returned = ((kind == "presence" and _norm(state) == _PRESENCE_HOME)
                        or (kind == "alarm" and _valid_state(state)
                            and _norm(state) != _ALARM_AWAY))
            if returned and not self._away_contradicted:
                self._emit("confirm", EMPTY, None, at)
            self._away_since = None
            self._away_contradicted = False

        # Guard timestamps for the post-change transition window.
        if kind == "presence":
            self._presence_changed_at = at
        elif kind == "alarm":
            self._alarm_changed_at = at
        elif kind == "door" and room is not None:
            self._door_changed_at[room] = at
        elif kind == "activity" and room is not None and _norm(state) == _ACTIVITY_OFF:
            self._activity_off_at[room] = at
            self._activity_hold_until[room] = at + self._tuning.activity_hold

        # Contradiction: motion inside the house while absence is declared.
        if (away_after and self._away_since is not None
                and kind == "activity" and _norm(state) == _ACTIVITY_ON
                and not self._away_contradicted):
            self._away_contradicted = True
            self._blocked_until = at + self._tuning.source_block
            self._emit("invalidate", EMPTY, None, at, "away_contradicted")

        # Wasp-in-a-box tracking (only rooms with door sensors).
        if kind == "activity" and room is not None and _norm(state) == _ACTIVITY_ON:
            doors = self._sources.room_doors.get(room, ())
            if doors and all(_norm(self._states.get(d)) == _DOOR_CLOSED for d in doors):
                self._armed.add(room)
            self._check_pending_exits(at)
        elif kind == "door" and room is not None:
            was_armed = room in self._armed
            self._armed.discard(room)  # any door change disarms the room
            if _norm(state) == _DOOR_OPEN and was_armed:
                self._pending_exits.setdefault(room, []).append(at)

    def label(self, room_id: str, at: datetime) -> LabelDecision:
        """Label one room at ``at``; first matching rule wins."""
        _aware(at)
        self._prune_manual(at)
        # 1. Active manual label.
        for room, label, start, end in self._manual:
            if room == room_id and start <= at < end:
                return LabelDecision(label, "manual")
        # 2. Transition guard after relevant state changes. An activity
        # ``off`` inside its hold window is exempt: the hold exists precisely
        # to keep labelling the room occupied across that transition.
        guard = self._tuning.transition_guard
        activity_off = self._activity_off_at.get(room_id)
        hold_until = self._activity_hold_until.get(room_id)
        if (activity_off is not None and hold_until is not None
                and at < hold_until):
            activity_off = None
        candidates = [t for t in (self._presence_changed_at, self._alarm_changed_at,
                                  self._door_changed_at.get(room_id),
                                  activity_off)
                      if t is not None]
        if any(timedelta(0) <= at - t < guard for t in candidates):
            return LabelDecision(UNKNOWN, "transition_guard")
        # 3-7. Whole-house absence rules.
        if self._house_away():
            if self._blocked_until is not None and at < self._blocked_until:
                return LabelDecision(UNKNOWN, "source_blocked")
            if self._away_contradicted:
                return LabelDecision(UNKNOWN, "away_contradicted")
            if (self._away_since is None
                    or at - self._away_since < self._tuning.away_min_duration):
                return LabelDecision(UNKNOWN, "away_pending")
            if (self._sources.pets_present
                    and room_id in self._sources.pet_access_rooms):
                return LabelDecision(UNKNOWN, "pet_access")
            return LabelDecision(EMPTY, "house_away")
        # 8-11. Room-level positive evidence only.
        for entity_id in self._sources.room_activity.get(room_id, ()):
            if _norm(self._states.get(entity_id)) == _ACTIVITY_ON:
                return LabelDecision(OCCUPIED_ACTIVE, "room_active")
        if hold_until is not None and at < hold_until:
            # The sensor dropped out less than ``activity_hold`` ago: recent
            # motion still counts as active occupancy so brief dropouts do
            # not fragment occupied windows below ``min_window_occupied``.
            return LabelDecision(OCCUPIED_ACTIVE, "room_active")
        for entity_id in self._sources.room_quiet_occupied.get(room_id, ()):
            if _norm(self._states.get(entity_id)) in _QUIET_ACTIVE_STATES:
                return LabelDecision(OCCUPIED_QUIET, "room_quiet_source")
        if room_id in self._armed:
            return LabelDecision(OCCUPIED_QUIET, "closed_room_motion")
        return LabelDecision(UNKNOWN, "no_evidence")

    def mark_room(self, room_id: str, label: str, *,
                  at: datetime, duration: timedelta) -> None:
        """Manual label for ``room_id`` valid ``[at, at + duration)``."""
        _aware(at)
        if label not in LABELS or label == UNKNOWN:
            raise ValueError("label must be a non-unknown calibration label")
        if not isinstance(duration, timedelta) or duration <= timedelta(0):
            raise ValueError("duration must be a positive timedelta")
        self._manual.append((room_id, label, at, at + duration))
        self._prune_manual(at)
        # Bound concurrent manual labels per room: drop this room's oldest
        # retained entries once the cap is exceeded. Entries for other
        # rooms and first-match-wins resolution within the retained set
        # are unchanged.
        room_marks = [i for i, entry in enumerate(self._manual)
                      if entry[0] == room_id]
        for i in reversed(room_marks[:max(0, len(room_marks)
                                          - MAX_MANUAL_LABELS_PER_ROOM)]):
            del self._manual[i]

    def drain_events(self) -> list[CalibrationEvent]:
        """Return and clear pending confirm/invalidate events."""
        events = self._events
        self._events = []
        return events

    def reset_seed_transitions(self) -> None:
        """Undo side effects of bulk-seeding already-current states.

        Seeded states are not transitions: an activity sensor that was
        already ``on`` before startup must not contradict a just-declared
        absence (the labeler only treats *changes* as evidence), and pending
        door exits cannot be established from a single snapshot either.
        Events are drained and the contradiction/block state is cleared;
        ``_states``, guard timestamps and ``_away_since`` are kept so the
        labeler still reflects the observed present.
        """
        self._events.clear()
        self._away_contradicted = False
        self._blocked_until = None
        self._pending_exits.clear()
        # Seeded "off" states are snapshots, not observed motion endings;
        # they must not fabricate an occupancy hold.
        self._activity_hold_until.clear()

    # -- internals ----------------------------------------------------------

    def _emit(self, kind: str, label: str, room: str | None,
              at: datetime, reason: str | None = None) -> None:
        self._events.append(CalibrationEvent(kind=kind, label=label, room=room,
                                             at=at, reason=reason))

    def _person_absent(self, entity_id: str) -> bool:
        state = self._states.get(entity_id)
        if state is None:
            return False  # missing state is invalid, never absent
        norm = _norm(state)
        return norm not in _INVALID_STATES and norm != _PRESENCE_HOME

    def _house_away(self) -> bool:
        alarm = self._sources.alarm
        if alarm and _norm(self._states.get(alarm)) == _ALARM_AWAY:
            return True
        persons = self._sources.home_presence
        return bool(persons) and all(
            self._person_absent(entity_id) for entity_id in persons)

    def _check_pending_exits(self, at: datetime) -> None:
        """Any house-wide motion confirms remembered door exits.

        Exits older than ``exit_confirm_window`` (inclusive bound) are
        dropped; every pending exit is consumed either way.
        """
        if not self._pending_exits:
            return
        window = self._tuning.exit_confirm_window
        for room, exits in self._pending_exits.items():
            for exited_at in exits:
                if timedelta(0) <= at - exited_at <= window:
                    self._emit("confirm", OCCUPIED_QUIET, room, at)
        self._pending_exits.clear()

    def _prune_manual(self, at: datetime) -> None:
        self._manual = [entry for entry in self._manual if entry[3] > at]
