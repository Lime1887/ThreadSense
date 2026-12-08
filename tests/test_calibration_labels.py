"""Tests for the house-wide calibration labeler."""
from datetime import UTC, datetime, timedelta

import pytest

from custom_components.threadsense.core.calibration_labels import (
    EMPTY,
    LABELS,
    OCCUPIED_ACTIVE,
    OCCUPIED_QUIET,
    UNKNOWN,
    CalibrationEvent,
    CalibrationLabeler,
    CalibrationSources,
    LabelDecision,
    LabelerTuning,
    validate_label_source,
)

T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def _sources(**overrides) -> CalibrationSources:
    base = {
        "home_presence": ("person.a", "person.b"),
        "alarm": None,
        "room_activity": {"kitchen": ("binary_sensor.kitchen_motion",),
                          "bedroom": ("binary_sensor.bedroom_motion",)},
        "room_quiet_occupied": {"bedroom": ("media_player.bedroom_tv",)},
        "room_doors": {"bedroom": ("binary_sensor.bedroom_door",)},
    }
    base.update(overrides)
    return CalibrationSources(**base)


def _home(labeler, at=T0):
    labeler.observe("person.a", "home", at)
    labeler.observe("person.b", "home", at)


def _away(labeler, at=T0):
    labeler.observe("person.a", "not_home", at)
    labeler.observe("person.b", "not_home", at + timedelta(seconds=1))


# -- constants / validation -------------------------------------------------

def test_label_constants():
    assert LABELS == frozenset({EMPTY, OCCUPIED_ACTIVE, OCCUPIED_QUIET, UNKNOWN})


@pytest.mark.parametrize("method", ["observe", "label", "mark_room"])
def test_naive_timestamps_rejected(method):
    labeler = CalibrationLabeler(_sources())
    naive = datetime(2026, 1, 1, 12, 0)
    if method == "observe":
        with pytest.raises(ValueError):
            labeler.observe("person.a", "home", naive)
    elif method == "label":
        with pytest.raises(ValueError):
            labeler.label("kitchen", naive)
    else:
        with pytest.raises(ValueError):
            labeler.mark_room("kitchen", EMPTY, at=naive,
                              duration=timedelta(minutes=5))


def test_unconfigured_entities_are_ignored():
    labeler = CalibrationLabeler(_sources())
    labeler.observe("light.unrelated", "on", T0)
    assert labeler.drain_events() == []
    assert labeler.label("kitchen", T0).label == UNKNOWN


def test_unchanged_observe_is_noop():
    labeler = CalibrationLabeler(_sources())
    _home(labeler)  # first observations start the 10 min guard at T0
    # A repeated identical state must not extend the guard.
    labeler.observe("person.a", "home", T0 + timedelta(minutes=9))
    decision = labeler.label("kitchen", T0 + timedelta(minutes=10, seconds=1))
    assert decision.reason == "no_evidence"


# -- presence / house absence -----------------------------------------------

def test_zone_names_count_as_absent():
    labeler = CalibrationLabeler(_sources(home_presence=("person.a",)))
    labeler.observe("person.a", "Arbeit", T0)
    assert labeler.house_away is True


@pytest.mark.parametrize("bad", ["unknown", "unavailable", ""])
def test_invalid_person_states_are_not_absent(bad):
    labeler = CalibrationLabeler(_sources(home_presence=("person.a",)))
    labeler.observe("person.a", bad, T0)
    assert labeler.house_away is False


def test_missing_person_state_is_not_absent():
    labeler = CalibrationLabeler(_sources(home_presence=("person.a", "person.b")))
    labeler.observe("person.a", "not_home", T0)
    # person.b was never observed -> invalid -> not all absent.
    assert labeler.house_away is False


def test_armed_away_alone_marks_house_away():
    labeler = CalibrationLabeler(_sources(home_presence=(),
                                          alarm="alarm_control_panel.home"))
    labeler.observe("alarm_control_panel.home", "armed_away", T0)
    assert labeler.house_away is True


@pytest.mark.parametrize("state", ["armed_home", "armed_night", "disarmed", "unknown"])
def test_non_away_alarm_states_do_not_mark_absence(state):
    labeler = CalibrationLabeler(_sources(home_presence=(),
                                          alarm="alarm_control_panel.home"))
    labeler.observe("alarm_control_panel.home", state, T0)
    assert labeler.house_away is False


def test_all_persons_absent_marks_house_away():
    labeler = CalibrationLabeler(_sources())
    _away(labeler)
    assert labeler.house_away is True


# -- away lifecycle / events -------------------------------------------------

def test_away_begin_confirm_on_return():
    labeler = CalibrationLabeler(_sources())
    _home(labeler)
    _away(labeler, T0 + timedelta(minutes=1))
    back = T0 + timedelta(hours=1)
    labeler.observe("person.a", "home", back)
    events = labeler.drain_events()
    assert len(events) == 1
    event = events[0]
    assert isinstance(event, CalibrationEvent)
    assert event.kind == "confirm"
    assert event.label == EMPTY
    assert event.room is None
    assert event.at == back


def test_no_confirm_when_away_ends_without_return():
    labeler = CalibrationLabeler(_sources())
    _away(labeler)
    # person goes unknown: absence ends but nobody "returned".
    labeler.observe("person.a", "unknown", T0 + timedelta(hours=1))
    assert labeler.drain_events() == []


def test_alarm_return_confirms_empty():
    labeler = CalibrationLabeler(_sources(home_presence=(),
                                          alarm="alarm_control_panel.home"))
    labeler.observe("alarm_control_panel.home", "armed_away", T0)
    labeler.observe("alarm_control_panel.home", "disarmed",
                    T0 + timedelta(hours=1))
    events = labeler.drain_events()
    assert [e.kind for e in events] == ["confirm"]


def test_contradiction_invalidates_and_blocks():
    tuning = LabelerTuning(source_block=timedelta(hours=24))
    labeler = CalibrationLabeler(_sources(), tuning)
    _away(labeler)
    motion_at = T0 + timedelta(minutes=30)
    labeler.observe("binary_sensor.kitchen_motion", "on", motion_at)
    events = labeler.drain_events()
    assert len(events) == 1
    event = events[0]
    assert event.kind == "invalidate"
    assert event.label == EMPTY
    assert event.room is None
    assert event.reason == "away_contradicted"
    # Rule order: the active source block reports before the contradiction.
    later = motion_at + timedelta(hours=2)
    decision = labeler.label("bedroom", later)
    assert decision.label == UNKNOWN
    assert decision.reason == "source_blocked"
    # With no block window the contradiction reason surfaces instead.
    unblocked = CalibrationLabeler(
        _sources(), LabelerTuning(source_block=timedelta(0)))
    _away(unblocked)
    unblocked.observe("binary_sensor.kitchen_motion", "on", motion_at)
    unblocked.drain_events()
    assert unblocked.label("bedroom", later).reason == "away_contradicted"


def test_source_block_survives_new_absence():
    tuning = LabelerTuning(away_min_duration=timedelta(minutes=1),
                           source_block=timedelta(hours=24),
                           transition_guard=timedelta(0))
    labeler = CalibrationLabeler(_sources(), tuning)
    _away(labeler)
    labeler.observe("binary_sensor.kitchen_motion", "on",
                    T0 + timedelta(minutes=10))
    labeler.drain_events()
    # Everyone comes home, then leaves again within the block window.
    labeler.observe("person.a", "home", T0 + timedelta(minutes=20))
    labeler.observe("person.b", "home", T0 + timedelta(minutes=21))
    labeler.observe("person.a", "not_home", T0 + timedelta(minutes=30))
    labeler.observe("person.b", "not_home", T0 + timedelta(minutes=31))
    decision = labeler.label("kitchen",
                             T0 + timedelta(minutes=31) + timedelta(minutes=5))
    assert decision.reason == "source_blocked"


def test_repeated_motion_does_not_recontradict():
    labeler = CalibrationLabeler(_sources())
    _away(labeler)
    labeler.observe("binary_sensor.kitchen_motion", "on", T0 + timedelta(minutes=5))
    labeler.observe("binary_sensor.kitchen_motion", "off", T0 + timedelta(minutes=6))
    labeler.observe("binary_sensor.kitchen_motion", "on", T0 + timedelta(minutes=7))
    events = labeler.drain_events()
    assert len(events) == 1  # only the first contradiction emits


# -- label() rule order ------------------------------------------------------

def test_manual_label_has_top_priority():
    labeler = CalibrationLabeler(_sources())
    at = T0
    labeler.mark_room("kitchen", OCCUPIED_QUIET, at=at,
                      duration=timedelta(minutes=30))
    decision = labeler.label("kitchen", at + timedelta(minutes=5))
    assert (decision.label, decision.reason) == (OCCUPIED_QUIET, "manual")


def test_manual_label_expires():
    labeler = CalibrationLabeler(_sources())
    labeler.mark_room("kitchen", EMPTY, at=T0, duration=timedelta(minutes=5))
    decision = labeler.label("kitchen", T0 + timedelta(minutes=6))
    assert decision.reason != "manual"


@pytest.mark.parametrize("bad_label", [UNKNOWN, "bogus"])
def test_mark_room_rejects_bad_labels(bad_label):
    labeler = CalibrationLabeler(_sources())
    with pytest.raises(ValueError):
        labeler.mark_room("kitchen", bad_label, at=T0,
                          duration=timedelta(minutes=5))


@pytest.mark.parametrize("bad_duration", [timedelta(0), timedelta(minutes=-1)])
def test_mark_room_rejects_nonpositive_duration(bad_duration):
    labeler = CalibrationLabeler(_sources())
    with pytest.raises(ValueError):
        labeler.mark_room("kitchen", EMPTY, at=T0, duration=bad_duration)


def test_transition_guard_after_person_change():
    tuning = LabelerTuning(transition_guard=timedelta(minutes=10))
    labeler = CalibrationLabeler(_sources(), tuning)
    _home(labeler)
    change = T0 + timedelta(minutes=1)
    labeler.observe("person.a", "not_home", change)
    inside = change + timedelta(minutes=5)
    assert labeler.label("kitchen", inside).reason == "transition_guard"
    after = change + tuning.transition_guard
    assert labeler.label("kitchen", after).reason != "transition_guard"


def test_transition_guard_after_activity_off():
    tuning = LabelerTuning(transition_guard=timedelta(minutes=10))
    labeler = CalibrationLabeler(_sources(), tuning)
    _home(labeler)
    motion = T0
    labeler.observe("binary_sensor.kitchen_motion", "on", motion)
    off_at = motion + timedelta(minutes=1)
    labeler.observe("binary_sensor.kitchen_motion", "off", off_at)
    decision = labeler.label("kitchen", off_at + timedelta(minutes=2))
    assert decision.reason == "transition_guard"


def test_activity_hold_keeps_room_occupied_after_off():
    # Default tuning: 10 min guard, 90 s hold. Inside the hold the
    # off-transition guard is suspended so the label survives the dropout.
    labeler = CalibrationLabeler(_sources())
    _home(labeler, T0 - timedelta(hours=1))
    labeler.observe("binary_sensor.kitchen_motion", "on", T0)
    off_at = T0 + timedelta(seconds=30)
    labeler.observe("binary_sensor.kitchen_motion", "off", off_at)
    inside = off_at + timedelta(seconds=60)
    assert labeler.label("kitchen", inside) == \
        LabelDecision(OCCUPIED_ACTIVE, "room_active")


def test_activity_hold_expires_into_transition_guard():
    tuning = LabelerTuning(transition_guard=timedelta(minutes=10))
    labeler = CalibrationLabeler(_sources(), tuning)
    _home(labeler, T0 - timedelta(hours=1))
    labeler.observe("binary_sensor.kitchen_motion", "on", T0)
    off_at = T0 + timedelta(seconds=30)
    labeler.observe("binary_sensor.kitchen_motion", "off", off_at)
    inside = off_at + timedelta(seconds=89)
    assert labeler.label("kitchen", inside).label == OCCUPIED_ACTIVE
    # Past the hold the regular guard still applies until its own expiry.
    after = off_at + timedelta(seconds=90)
    assert labeler.label("kitchen", after).reason == "transition_guard"


def test_activity_hold_does_not_leak_to_other_rooms():
    tuning = LabelerTuning(transition_guard=timedelta(0))
    labeler = CalibrationLabeler(_sources(), tuning)
    _home(labeler, T0 - timedelta(hours=1))
    labeler.observe("binary_sensor.kitchen_motion", "on", T0)
    off_at = T0 + timedelta(seconds=30)
    labeler.observe("binary_sensor.kitchen_motion", "off", off_at)
    decision = labeler.label("bedroom", off_at + timedelta(seconds=30))
    assert decision == LabelDecision(UNKNOWN, "no_evidence")


def test_activity_hold_does_not_bypass_other_guards():
    tuning = LabelerTuning(transition_guard=timedelta(minutes=10))
    labeler = CalibrationLabeler(_sources(), tuning)
    _home(labeler, T0 - timedelta(hours=1))
    labeler.observe("binary_sensor.kitchen_motion", "on", T0)
    off_at = T0 + timedelta(seconds=30)
    labeler.observe("binary_sensor.kitchen_motion", "off", off_at)
    # A presence change during the hold re-arms the guard for every room.
    change = off_at + timedelta(seconds=10)
    labeler.observe("person.a", "not_home", change)
    decision = labeler.label("kitchen", change + timedelta(seconds=30))
    assert decision.reason == "transition_guard"


def test_activity_hold_zero_disables_hold():
    tuning = LabelerTuning(transition_guard=timedelta(0),
                           activity_hold=timedelta(0))
    labeler = CalibrationLabeler(_sources(), tuning)
    _home(labeler, T0 - timedelta(hours=1))
    labeler.observe("binary_sensor.kitchen_motion", "on", T0)
    off_at = T0 + timedelta(seconds=30)
    labeler.observe("binary_sensor.kitchen_motion", "off", off_at)
    assert labeler.label("kitchen", off_at + timedelta(seconds=1)) == \
        LabelDecision(UNKNOWN, "no_evidence")


def test_away_pending_until_min_duration():
    tuning = LabelerTuning(away_min_duration=timedelta(minutes=20),
                           transition_guard=timedelta(0))
    labeler = CalibrationLabeler(_sources(), tuning)
    _home(labeler, T0 - timedelta(hours=1))
    away_at = T0
    _away(labeler, away_at)
    early = away_at + timedelta(minutes=19)
    assert labeler.label("kitchen", early).reason == "away_pending"
    late = away_at + timedelta(minutes=21)
    assert labeler.label("kitchen", late) == LabelDecision(EMPTY, "house_away")


def test_pet_access_room_stays_unknown_while_away():
    sources = _sources(pets_present=True, pet_access_rooms=frozenset({"kitchen"}))
    tuning = LabelerTuning(away_min_duration=timedelta(minutes=1),
                           transition_guard=timedelta(0))
    labeler = CalibrationLabeler(sources, tuning)
    _home(labeler, T0 - timedelta(hours=1))
    _away(labeler, T0)
    at = T0 + timedelta(minutes=30)
    assert labeler.label("kitchen", at).reason == "pet_access"
    assert labeler.label("bedroom", at) == LabelDecision(EMPTY, "house_away")


def test_room_active_beats_quiet_source():
    labeler = CalibrationLabeler(_sources())
    _home(labeler)
    labeler.observe("binary_sensor.bedroom_motion", "on", T0)
    labeler.observe("media_player.bedroom_tv", "playing", T0)
    assert labeler.label("bedroom", T0 + timedelta(hours=1)) == \
        LabelDecision(OCCUPIED_ACTIVE, "room_active")


def test_quiet_source_labels_occupied_quiet():
    labeler = CalibrationLabeler(_sources())
    _home(labeler)
    labeler.observe("media_player.bedroom_tv", "playing", T0)
    decision = labeler.label("bedroom", T0 + timedelta(hours=1))
    assert decision == LabelDecision(OCCUPIED_QUIET, "room_quiet_source")


def test_unknown_room_gets_no_evidence():
    labeler = CalibrationLabeler(_sources())
    _home(labeler)
    assert labeler.label("garage", T0 + timedelta(hours=1)) == \
        LabelDecision(UNKNOWN, "no_evidence")


def test_door_change_starts_room_guard():
    tuning = LabelerTuning(transition_guard=timedelta(minutes=10))
    labeler = CalibrationLabeler(_sources(), tuning)
    _home(labeler)
    labeler.observe("binary_sensor.bedroom_door", "off", T0)
    change = T0 + timedelta(minutes=1)
    labeler.observe("binary_sensor.bedroom_door", "on", change)
    decision = labeler.label("bedroom", change + timedelta(minutes=2))
    assert decision.reason == "transition_guard"


# -- wasp in a box ------------------------------------------------------------

def _armed_bedroom(labeler, t=T0):
    """Drive bedroom into the armed (closed + inside motion) state."""
    labeler.observe("binary_sensor.bedroom_door", "off", t)
    labeler.observe("binary_sensor.bedroom_motion", "on", t + timedelta(seconds=1))
    labeler.observe("binary_sensor.bedroom_motion", "off", t + timedelta(seconds=2))
    labeler.observe("binary_sensor.bedroom_motion", "on", t + timedelta(seconds=3))


def test_wasp_room_labels_occupied_quiet_while_armed():
    labeler = CalibrationLabeler(_sources())
    _home(labeler)
    _armed_bedroom(labeler)
    # Motion stops but the room stays armed (closed + believed occupied).
    labeler.observe("binary_sensor.bedroom_motion", "off",
                    T0 + timedelta(minutes=30))
    decision = labeler.label("bedroom", T0 + timedelta(hours=1))
    assert decision == LabelDecision(OCCUPIED_QUIET, "closed_room_motion")


def test_motion_before_closing_does_not_arm():
    labeler = CalibrationLabeler(_sources())
    _home(labeler)
    # Motion while the door is still open must not arm the room.
    labeler.observe("binary_sensor.bedroom_door", "on", T0)
    labeler.observe("binary_sensor.bedroom_motion", "on", T0 + timedelta(seconds=1))
    labeler.observe("binary_sensor.bedroom_door", "off", T0 + timedelta(seconds=2))
    labeler.observe("binary_sensor.bedroom_motion", "off", T0 + timedelta(seconds=3))
    decision = labeler.label("bedroom", T0 + timedelta(hours=1))
    assert decision == LabelDecision(UNKNOWN, "no_evidence")


def test_door_open_then_motion_confirms_quiet_exit():
    labeler = CalibrationLabeler(_sources())
    _home(labeler)
    _armed_bedroom(labeler)
    opened = T0 + timedelta(minutes=2)
    labeler.observe("binary_sensor.bedroom_door", "on", opened)
    # Room is disarmed by the door change; label falls back to no evidence
    # until the exit is confirmed.
    motion_at = opened + timedelta(minutes=1)
    labeler.observe("binary_sensor.kitchen_motion", "on", motion_at)
    events = [e for e in labeler.drain_events()
              if e.kind == "confirm" and e.room == "bedroom"]
    assert len(events) == 1
    event = events[0]
    assert event.label == OCCUPIED_QUIET
    assert event.at == motion_at


def test_exit_outside_confirm_window_is_dropped():
    tuning = LabelerTuning(exit_confirm_window=timedelta(minutes=5))
    labeler = CalibrationLabeler(_sources(), tuning)
    _home(labeler)
    _armed_bedroom(labeler)
    opened = T0 + timedelta(minutes=2)
    labeler.observe("binary_sensor.bedroom_door", "on", opened)
    labeler.observe("binary_sensor.kitchen_motion", "on",
                    opened + tuning.exit_confirm_window + timedelta(seconds=1))
    events = labeler.drain_events()
    assert not [e for e in events if e.room == "bedroom"]


def test_exit_confirm_window_is_inclusive():
    tuning = LabelerTuning(exit_confirm_window=timedelta(minutes=5))
    labeler = CalibrationLabeler(_sources(), tuning)
    _home(labeler)
    _armed_bedroom(labeler)
    opened = T0 + timedelta(minutes=2)
    labeler.observe("binary_sensor.bedroom_door", "on", opened)
    labeler.observe("binary_sensor.kitchen_motion", "on",
                    opened + tuning.exit_confirm_window)
    events = labeler.drain_events()
    assert any(e.room == "bedroom" and e.kind == "confirm" for e in events)


def test_pending_exits_consumed_even_without_confirm():
    tuning = LabelerTuning(exit_confirm_window=timedelta(minutes=5))
    labeler = CalibrationLabeler(_sources(), tuning)
    _home(labeler)
    _armed_bedroom(labeler)
    opened = T0 + timedelta(minutes=2)
    labeler.observe("binary_sensor.bedroom_door", "on", opened)
    # First motion is too late -> exit consumed without confirm.
    labeler.observe("binary_sensor.kitchen_motion", "on",
                    opened + timedelta(minutes=10))
    assert labeler.drain_events() == []
    # Motion must transition off->on again to retrigger the exit check.
    labeler.observe("binary_sensor.kitchen_motion", "off",
                    opened + timedelta(minutes=10, seconds=30))
    # A second exit followed by prompt motion still confirms (new pending).
    _armed_bedroom(labeler, opened + timedelta(minutes=11))
    opened2 = opened + timedelta(minutes=12)
    labeler.observe("binary_sensor.bedroom_door", "on", opened2)
    labeler.observe("binary_sensor.kitchen_motion", "on",
                    opened2 + timedelta(minutes=1))
    events = labeler.drain_events()
    assert any(e.room == "bedroom" and e.kind == "confirm" for e in events)


# -- drain / validate ---------------------------------------------------------

def test_drain_events_empties_queue():
    labeler = CalibrationLabeler(_sources())
    _away(labeler)
    labeler.observe("binary_sensor.kitchen_motion", "on", T0 + timedelta(minutes=5))
    first = labeler.drain_events()
    assert len(first) == 1
    assert labeler.drain_events() == []


@pytest.mark.parametrize("entity,platform,expected", [
    ("sensor.threadsense_score", "threadsense", "self_reference"),
    ("sensor.area_occupancy", "area_occupancy", "fused_source"),
    ("binary_sensor.motion", "hue", None),
    ("person.a", None, None),
])
def test_validate_label_source(entity, platform, expected):
    assert validate_label_source(entity, platform=platform) == expected
