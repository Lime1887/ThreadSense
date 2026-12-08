"""Evidence carry-forward and freshness decay (room-presence-v13)."""
from datetime import datetime, timedelta, timezone

import pytest

from models.samples import LinkState, SignalSample
from processing.algorithm import (LinkProcessor, aggregate_links,
                                  group_link_paths)
from custom_components.threadsense.core.algorithm import (
    EVIDENCE_FRESH_SECONDS, EVIDENCE_MAX_AGE_SECONDS, AggregateTuning,
    _link_evidence_raws, infer_shadow_occupancy)

BASE = datetime(2025, 1, 1, tzinfo=timezone.utc)


def _obs(i, counter, rssi=-60.0, link="link-a", **meta):
    return SignalSample("test", link, BASE + timedelta(seconds=10 * i),
                        rssi_dbm=rssi,
                        metadata={"link_frame_counter": counter, **meta})


def _learned_processor(steps=10):
    """A link with an advancing counter that has produced a feature."""
    processor = LinkProcessor()
    states = [processor.add(_obs(i, i)) for i in range(steps)]
    assert states[-1].feature is not None
    return processor, states[-1]


def test_no_new_frame_carries_last_feature():
    # Only frames with an advancing counter produce features; polls that
    # re-report the same counter now carry the last measured feature
    # instead of contributing nothing.
    processor, last = _learned_processor()
    stamp = last.updated_at
    carried = processor.add(_obs(10, 9))
    assert "no_new_frame" in carried.flags
    assert "carried_evidence" in carried.flags
    assert carried.feature == pytest.approx(last.feature)
    assert carried.features == last.features
    assert carried.feature_at == stamp
    assert carried.updated_at == BASE + timedelta(seconds=100)
    # The carried feature is real evidence for the room aggregate.
    room = aggregate_links([carried], {"link-a": "room"})["room"]
    assert room.probability is not None
    assert room.link_count == 1
    # A second quiet poll keeps carrying the same frame's evidence.
    again = processor.add(_obs(11, 9))
    assert again.feature == pytest.approx(last.feature)
    assert again.feature_at == stamp


def _aged_state(age_seconds, feature=0.8, feature_at=None, updated=None):
    now = updated or BASE
    return LinkState("l", 8, -60, 1, -60, 0, 1.0, feature, now,
                     feature_at=(now - timedelta(seconds=age_seconds)
                                 if feature_at is None and age_seconds is not None
                                 else feature_at))


def test_evidence_raws_fresh_and_decayed_weights():
    fresh = _aged_state(30)
    decayed = _aged_state(300)
    expired = _aged_state(700)
    timeless = LinkState("t", 8, -60, 1, -60, 0, 1.0, 0.8, BASE)
    negative = LinkState("n", 8, -60, 1, -60, 0, 1.0, 0.8, BASE,
                         feature_at=BASE + timedelta(seconds=5))
    raws = _link_evidence_raws([fresh, decayed, expired, timeless, negative])
    # age 30 <= 90: full weight.
    assert raws["l"] is not None
    assert _link_evidence_raws([fresh])["l"] == pytest.approx(0.8)
    # age 300 of a 510 s decay span: weight (600-300)/510.
    expected = 0.8 * (EVIDENCE_MAX_AGE_SECONDS - 300) / (
        EVIDENCE_MAX_AGE_SECONDS - EVIDENCE_FRESH_SECONDS)
    assert _link_evidence_raws([decayed])["l"] == pytest.approx(expected)
    # age 700 > 600: omitted entirely — an expired link is not coverage.
    assert "l" not in _link_evidence_raws([expired])
    # feature_at=None is backward compatible: treated as fresh.
    assert raws["t"] == pytest.approx(0.8)
    # Clock weirdness (feature_at after updated_at) is treated as fresh.
    assert raws["n"] == pytest.approx(0.8)


def test_aggregate_links_omits_expired_links_from_common_mode_pool():
    # Expired links leave the leave-room-out median pool, so they can no
    # longer trigger common-mode rejection of a real room.
    now = datetime.now(timezone.utc)

    def state(link_id, age):
        return LinkState(link_id, 8, -60, 1, -60, 0, 1.0, 0.5, now,
                         feature_at=now - timedelta(seconds=age))

    room_links = [LinkState(f"r{i}", 8, -60, 1, -50, 3, 1.0, 0.9, now)
                  for i in range(3)]
    others_fresh = [state(f"o{i}", 30) for i in range(8)]
    others_expired = [state(f"o{i}", 700) for i in range(8)]
    rooms = {f"r{i}": "r" for i in range(3)} | {f"o{i}": "other"
             for i in range(8)}

    rejected = aggregate_links(room_links + others_fresh, rooms)["r"]
    assert "common_mode_rejected" in rejected.evidence
    assert rejected.probability == pytest.approx(0.4)

    kept = aggregate_links(room_links + others_expired, rooms)["r"]
    assert "common_mode_rejected" not in kept.evidence
    assert kept.probability == pytest.approx(0.9)


def test_custom_aggregate_tuning_decay_constants_are_honored():
    state = _aged_state(50)
    default = _link_evidence_raws([state])
    # 50 s is inside the default fresh window: full weight.
    assert default["l"] == pytest.approx(0.8)
    tuning = AggregateTuning(evidence_fresh_seconds=10.0,
                             evidence_max_age_seconds=100.0)
    custom = _link_evidence_raws([state], tuning)
    assert custom["l"] == pytest.approx(0.8 * (100 - 50) / (100 - 10))
    # The same tuning flows through aggregate_links' common-mode pool:
    # with a 20 s max age the 50 s-old links are expired and cannot form
    # the pool; widening the window lets them reject the room's evidence.
    now = datetime.now(timezone.utc)

    def pool_tuning(fresh, max_age):
        return AggregateTuning(common_mode_min_links=2,
                               common_mode_min_center=0.01,
                               evidence_fresh_seconds=fresh,
                               evidence_max_age_seconds=max_age)

    aged = [LinkState(f"o{i}", 8, -60, 1, -60, 0, 1.0, 0.5, now,
                      feature_at=now - timedelta(seconds=50))
            for i in range(3)]
    rooms = {"r": "r", **{f"o{i}": "other" for i in range(3)}}
    room_link = LinkState("r", 8, -60, 1, -50, 3, 1.0, 0.9, now)
    expired = aggregate_links([room_link] + aged, rooms,
                              tuning=pool_tuning(10.0, 20.0))["r"]
    assert "common_mode_rejected" not in expired.evidence
    kept = aggregate_links([room_link] + aged, rooms,
                           tuning=pool_tuning(40.0, 200.0))["r"]
    assert "common_mode_rejected" in kept.evidence


def test_freshness_decay_reaches_room_scoring():
    # Decay is not only a common-mode-pool filter: infer_shadow_occupancy
    # must weight raw evidence by frame age and drop expired links, so an
    # old measurement cannot keep a room looking occupied.
    now = datetime.now(timezone.utc)

    def state(link_id, age, feature=0.8):
        return LinkState(link_id, 8, -60, 1, -60, 0, 1.0, feature, now,
                         feature_at=now - timedelta(seconds=age))

    fresh = state("fresh", 30)
    decayed = state("decayed", 300)
    expired = state("expired", 700)

    room = infer_shadow_occupancy(
        "room", [fresh, decayed, expired],
        link_weights={"fresh": 1.0, "decayed": 1.0, "expired": 1.0})
    # The expired link is not usable at all; the decayed link contributes
    # less than its nominal feature.
    assert room.link_count == 2
    raws = dict(room.link_evidence)
    assert raws["fresh"] == pytest.approx(0.8, abs=1e-4)
    expected_decayed = 0.8 * (EVIDENCE_MAX_AGE_SECONDS - 300) / (
        EVIDENCE_MAX_AGE_SECONDS - EVIDENCE_FRESH_SECONDS)
    assert raws["decayed"] == pytest.approx(expected_decayed, abs=1e-4)
    assert "expired" not in raws
    assert room.probability < 0.8

    # A room whose only link is expired reports unavailable, not zero.
    empty = infer_shadow_occupancy("room", [expired])
    assert empty.probability is None
    assert empty.label == "unknown"
    assert empty.confidence == "unavailable"
    assert "no_usable_signal_features" in empty.evidence

    # Through aggregate_links the decay applies the same way.
    rooms = {"fresh": "room", "decayed": "room", "expired": "room"}
    aggregated = aggregate_links([fresh, decayed, expired], rooms)["room"]
    assert aggregated.link_count == 2
    assert dict(aggregated.link_evidence)["fresh"] == pytest.approx(0.8, abs=1e-4)


def test_feature_at_is_frame_receipt_time_not_poll_time():
    # A feature describes the frame that produced it. When the neighbor row
    # reports the frame's age, evidence is stamped at receipt time so
    # freshness decay measures the true measurement age.
    processor = LinkProcessor()
    for i in range(9):
        state = processor.add(_obs(i, i))
    assert state.feature is not None
    # Fresh frame, no age reported: evidence stamp is the poll time.
    fresh = processor.add(_obs(9, 9))
    assert fresh.feature_at == BASE + timedelta(seconds=90)
    # Advancing counter proves a new frame even when the row reports the
    # frame as 100 s old; the evidence is stamped 100 s in the past. A
    # shifted RSSI keeps the combined feature clearly positive.
    aged = processor.add(_obs(10, 10, rssi=-75.0, age_seconds=100.0))
    assert "no_new_frame" not in aged.flags
    assert aged.feature is not None and aged.feature > 0
    assert aged.feature_at == BASE + timedelta(seconds=100 - 100)
    # That evidence is already inside the decay window at poll time.
    raws = _link_evidence_raws([aged])
    weight = (EVIDENCE_MAX_AGE_SECONDS - 100) / (
        EVIDENCE_MAX_AGE_SECONDS - EVIDENCE_FRESH_SECONDS)
    assert raws["link-a"] == pytest.approx(min(0.95, aged.feature or 0) * weight,
                                            abs=1e-4)


def test_counter_reset_clears_carried_evidence():
    processor, last = _learned_processor()
    # A lower counter is a reset; pair it with a degraded link so the
    # reset sample itself produces no feature and cannot re-seed evidence.
    reset = processor.add(_obs(10, 3, frame_error_rate=80.0))
    assert "counter_reset" in reset.flags
    assert reset.feature is None
    # The next poll re-reports the reset counter: no new frame, and with
    # the evidence cleared there is nothing to carry.
    quiet = processor.add(_obs(11, 3))
    assert "no_new_frame" in quiet.flags
    assert quiet.feature is None
    assert "carried_evidence" not in quiet.flags
    # Sanity: the pre-reset feature was real evidence before the reset.
    assert last.feature is not None


def test_topology_change_clears_carried_evidence():
    def routed(i, counter, rloc16):
        return _obs(i, counter, rloc16=rloc16, is_child=False)

    processor = LinkProcessor()
    for i in range(10):
        state = processor.add(routed(i, i, 100.0))
    assert state.feature is not None
    # A new frame on a different route discards learned state and any
    # carried evidence; the sample itself reports no feature.
    changed = processor.add(routed(10, 10, 200.0))
    assert "topology_changed" in changed.flags
    assert changed.feature is None
    # Re-polling the new route with the same counter carries nothing.
    quiet = processor.add(routed(11, 10, 200.0))
    assert "no_new_frame" in quiet.flags
    assert quiet.feature is None
    assert "carried_evidence" not in quiet.flags


def test_forget_clears_carried_evidence():
    processor, _ = _learned_processor()
    processor.forget("link-a")
    # forget() also clears the counters, so the next poll is a new frame
    # that relearns from scratch; the poll after that is quiet again and
    # must find no carried evidence.
    processor.add(_obs(10, 9))
    quiet = processor.add(_obs(11, 9))
    assert "no_new_frame" in quiet.flags
    assert quiet.feature is None
    assert "carried_evidence" not in quiet.flags


def test_path_grouping_keeps_oldest_feature_at():
    now = datetime.now(timezone.utc)
    fresh_dir = LinkState("a", 8, -60, 1, -65, -3, 0.9, 0.8, now,
                          feature_at=now - timedelta(seconds=30))
    stale_dir = LinkState("b", 8, -60, 1, -70, -5, 0.7, 0.6, now,
                          feature_at=now - timedelta(seconds=120))
    endpoints = {"a": ("AA" * 8, "BB" * 8), "b": ("BB" * 8, "AA" * 8)}
    paths, _ = group_link_paths([fresh_dir, stale_dir], endpoints)
    assert len(paths) == 1
    # A path is only as fresh as its stalest direction.
    assert paths[0].feature_at == now - timedelta(seconds=120)
    # Singleton links keep their own feature_at untouched.
    lone = LinkState("c", 8, -60, 1, -65, -3, 0.9, 0.8, now,
                     feature_at=now - timedelta(seconds=45))
    paths, _ = group_link_paths([lone], {})
    assert paths[0].feature_at == now - timedelta(seconds=45)
    # Members without feature_at are ignored; all-None stays None.
    undated = LinkState("d", 8, -60, 1, -65, -3, 0.9, 0.8, now)
    paths, _ = group_link_paths(
        [undated, LinkState("e", 8, -60, 1, -65, -3, 0.9, 0.8, now,
                            feature_at=now - timedelta(seconds=10))],
        {"d": ("CC" * 8, "DD" * 8), "e": ("DD" * 8, "CC" * 8)})
    assert paths[0].feature_at == now - timedelta(seconds=10)
