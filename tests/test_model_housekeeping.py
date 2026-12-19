"""Housekeeping regression tests: bounded learned-link stores and manual labels."""
from datetime import UTC, datetime, timedelta

from custom_components.threadsense.core.calibration_labels import (
    EMPTY,
    OCCUPIED_ACTIVE,
    CalibrationLabeler,
    CalibrationSources,
    LabelDecision,
    MAX_MANUAL_LABELS_PER_ROOM,
)
from custom_components.threadsense.core.model import (
    MAX_LEARNED_LINKS,
    RoomPresenceModel,
)

T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def _learn_empty(model, value=0.1, links=()):
    return model.learn_empty(value, source="auto_calibration",
                             link_evidence=links)


# -- learned link stores -----------------------------------------------------

def test_new_link_ids_are_not_dropped_once_store_is_full():
    # Rotating dead link ids must not permanently occupy all
    # MAX_LEARNED_LINKS slots: a later legitimate link still accumulates
    # samples (previously it was silently discarded).
    m = RoomPresenceModel(room_id="r")
    for i in range(MAX_LEARNED_LINKS + 5):
        assert _learn_empty(m, links=((f"dead-{i}", 0.2),)) is True
    assert _learn_empty(m, links=(("stable", 0.3),)) is True
    assert len(m._link_empty) == MAX_LEARNED_LINKS
    assert list(m._link_empty["stable"]) == [0.3]


def test_active_link_survives_churn_because_evict_is_least_recent():
    # A link touched on every poll must outlive hundreds of one-shot ids:
    # eviction is by last-touched recency, not insertion order (a plain
    # FIFO would evict "anchor" first since it was inserted earliest).
    m = RoomPresenceModel(room_id="r")
    for i in range(MAX_LEARNED_LINKS + 10):
        _learn_empty(m, links=(("anchor", 0.1), (f"dead-{i}", 0.2)))
    assert len(m._link_empty) == MAX_LEARNED_LINKS
    assert "anchor" in m._link_empty
    assert "dead-0" not in m._link_empty
    # The deque is window-capped like every other sample store.
    assert len(m._link_empty["anchor"]) == m.baseline_window


def test_under_cap_link_stores_unchanged():
    m = RoomPresenceModel(room_id="r")
    _learn_empty(m, links=(("a", 0.1), ("b", 0.2)))
    _learn_empty(m, links=(("a", 0.15),))
    assert list(m._link_empty["a"]) == [0.1, 0.15]
    assert list(m._link_empty["b"]) == [0.2]
    # Occupied store shares the same bounded path.
    m.learn_occupied(0.9, kind="active",
                     link_evidence=(("a", 0.8), ("c", 0.7)))
    assert list(m._link_occupied["a"]) == [0.8]
    assert list(m._link_occupied["c"]) == [0.7]


def test_capture_link_store_stays_bounded_and_commits():
    # Churn during an active capture evicts stale capture links the same
    # way; the committed reference stays within the link cap and the
    # aggregate capture buffer is unaffected.
    m = RoomPresenceModel(room_id="r", min_baseline=3)
    m.request_capture("empty")
    for i in range(MAX_LEARNED_LINKS + 10):
        m.update(0.05, eligible=True,
                 link_evidence=(("anchor", 0.1), (f"dead-{i}", 0.2)))
    m.complete_capture()
    assert m.state == "ready"
    assert len(m._link_empty) == MAX_LEARNED_LINKS
    assert "anchor" in m._link_empty
    assert m._baseline_links == len(m._link_empty)
    # Aborted captures still discard everything.
    m.request_capture("empty")
    m.update(0.05, eligible=True, link_evidence=(("x", 0.1),))
    m.abort_capture()
    assert m._capture_links == {}


# -- manual calibration labels ----------------------------------------------

def _labeler() -> CalibrationLabeler:
    return CalibrationLabeler(CalibrationSources())


def test_manual_labels_bounded_per_room():
    labeler = _labeler()
    for i in range(MAX_MANUAL_LABELS_PER_ROOM + 10):
        labeler.mark_room("kitchen", EMPTY,
                          at=T0 + timedelta(minutes=i),
                          duration=timedelta(hours=12))
    kitchen = [e for e in labeler._manual if e[0] == "kitchen"]
    assert len(kitchen) == MAX_MANUAL_LABELS_PER_ROOM
    # The most recent windows are the ones retained.
    assert kitchen[-1][2] == T0 + timedelta(
        minutes=MAX_MANUAL_LABELS_PER_ROOM + 9)


def test_manual_label_cap_is_per_room():
    labeler = _labeler()
    for i in range(MAX_MANUAL_LABELS_PER_ROOM + 5):
        labeler.mark_room("kitchen", EMPTY, at=T0,
                          duration=timedelta(hours=12))
    labeler.mark_room("bedroom", OCCUPIED_ACTIVE, at=T0,
                      duration=timedelta(hours=1))
    assert len(labeler._manual) == MAX_MANUAL_LABELS_PER_ROOM + 1
    decision = labeler.label("bedroom", T0 + timedelta(minutes=30))
    assert decision == LabelDecision(OCCUPIED_ACTIVE, "manual")


def test_overlapping_manual_labels_still_resolve_first_appended_wins():
    labeler = _labeler()
    # Fill the room to the cap, then add one more overlapping mark: the
    # oldest retained entry is evicted and the rest keep their order.
    for i in range(MAX_MANUAL_LABELS_PER_ROOM):
        labeler.mark_room(
            "kitchen", OCCUPIED_ACTIVE,
            at=T0 + timedelta(minutes=10 + i),
            duration=timedelta(minutes=30))
    labeler.mark_room("kitchen", EMPTY, at=T0 + timedelta(minutes=15),
                      duration=timedelta(hours=1))
    # At T0+20 every retained occupied mark (earliest starts T0+11) covers
    # the instant and precedes the later EMPTY mark in the list.
    decision = labeler.label("kitchen", T0 + timedelta(minutes=20))
    assert decision == LabelDecision(OCCUPIED_ACTIVE, "manual")
    # Past the last occupied window only the EMPTY mark still covers.
    decision = labeler.label("kitchen", T0 + timedelta(minutes=70))
    assert decision == LabelDecision(EMPTY, "manual")


def test_expired_manual_labels_still_pruned():
    labeler = _labeler()
    for i in range(MAX_MANUAL_LABELS_PER_ROOM + 3):
        labeler.mark_room("kitchen", EMPTY, at=T0 + timedelta(minutes=i),
                          duration=timedelta(minutes=5))
    assert labeler._manual
    labeler.label("kitchen", T0 + timedelta(hours=1))
    assert labeler._manual == []
