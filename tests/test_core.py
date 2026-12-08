from datetime import datetime, timezone, timedelta

import pytest

from models.samples import LinkState, SignalSample
from processing.algorithm import (LinkProcessor, aggregate_links, group_link_paths,
                                  infer_shadow_occupancy, robust_mad)


def sample(value, i=0, flags=()):
    return SignalSample("test", "link-a", datetime(2025, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=i),
                        rssi_dbm=value, quality_flags=flags)


def test_signal_sample_requires_real_value_and_aware_time():
    with pytest.raises(ValueError):
        SignalSample("s", "l", datetime.now(timezone.utc))
    with pytest.raises(ValueError):
        SignalSample("s", "l", datetime(2025, 1, 1), rssi_dbm=-50)


def test_robust_mad_handles_empty_and_outlier():
    assert robust_mad([]) == (None, None)
    center, mad = robust_mad([-60, -61, -59, -60, -100])
    assert center == -60
    assert mad == 1


def test_baseline_learns_then_rejects_large_outlier():
    processor = LinkProcessor()
    states = [processor.add(sample(-60 + (i % 2), i)) for i in range(8)]
    assert "baseline_learning" in states[0].flags
    outlier = processor.add(sample(-90, 9))
    assert outlier.normalized_deviation is not None
    assert outlier.normalized_deviation < -10
    assert outlier.baseline > -70


def test_flagged_samples_are_excluded_from_link_statistics():
    # v6: a sample carrying an invalid flag never enters the baseline or
    # history; it reports zero quality and no feature instead of diluting
    # the link's statistics with a fraction-valid window.
    processor = LinkProcessor()
    for i in range(5):
        state = processor.add(sample(-60, i, flags=("stale",) if i else ()))
    assert state.quality == 0.0
    assert state.feature is None
    assert "stale" in state.flags
    # Only the one unflagged sample was ever admitted.
    assert processor.tracked_links == 1


def test_static_offset_after_baseline_keeps_feature_high():
    processor = LinkProcessor()
    for i in range(10):
        processor.add(sample(-62.0, i))
    # A sustained offset well beyond routine mesh drift must stay evidence;
    # the feature margin requires roughly 6 dB on a stable link.
    state = processor.add(sample(-50.0, 10))
    assert state.normalized_deviation is not None and state.normalized_deviation > 3
    assert state.feature is not None and state.feature > 0.8
    # A sustained offset must not decay back to a low change-only feature.
    for i in range(11, 18):
        state = processor.add(sample(-50.0, i))
    assert state.feature is not None and state.feature > 0.8


def _quiet_links(processor, n_links, steps, rng, offset=lambda i, k: 0.0):
    """Synthetic integer-dB RSSI with ±2 dB jitter; returns the last states."""
    states = []
    for i in range(steps):
        states = [processor.add(SignalSample(
            "test", f"obs:{k}", datetime(2025, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=i),
            rssi_dbm=float(round(-70 + offset(i, k) + rng.choice(range(-2, 3))))))
            for k in range(n_links)]
        yield i, states


def test_quiet_links_do_not_add_up_to_occupied():
    # Many links each showing only quantisation jitter must stay clear; the
    # top-links aggregate used to saturate (10 links: 100% occupied).
    import random

    high = 0
    for i, states in _quiet_links(LinkProcessor(), 10, 400, random.Random(1)):
        if i >= 60:
            room = infer_shadow_occupancy("room", states)
            high += room.probability is not None and room.probability >= 0.55
    assert high == 0


def test_step_on_links_among_many_quiet_links_is_detected():
    # A body shadow perturbs several mesh links at once; the room aggregate
    # averages the strongest links, so single-link motion in a large mesh is
    # intentionally weak evidence.
    import random

    def person_on_links(i, k):
        return -10.0 if k < 4 and i >= 300 else 0.0

    scores = [infer_shadow_occupancy("room", states).probability
              for i, states in _quiet_links(LinkProcessor(), 10, 330, random.Random(1),
                                            person_on_links) if i >= 300]
    assert sum(1 for s in scores if s is not None and s >= 0.55) >= 0.8 * len(scores)


def test_signal_unit_switch_restarts_link_statistics():
    # A link that reports last-frame RSSI on some polls and only the averaged
    # value on others must not blend the two series in one baseline: the
    # channel switch resets the link's statistics and flags the transition.
    # LQI is never a measurement channel, so an LQI-only poll is simply
    # no_rssi and leaves the learned state untouched.
    base = datetime(2025, 1, 1, tzinfo=timezone.utc)

    def observed(i, **meta):
        return SignalSample("test", "link-a", base + timedelta(seconds=i),
                            rssi_dbm=-60.0, metadata=meta)

    processor = LinkProcessor()
    for i in range(10):
        processor.add(observed(i, last_rssi_dbm=-60.0 + (i % 2),
                               average_rssi_dbm=-61.0))
    switched = processor.add(observed(10, last_rssi_dbm=None, average_rssi_dbm=-61.0))
    assert "signal_unit_changed" in switched.flags
    assert "baseline_learning" in switched.flags
    # The reported baseline is the pre-sample center: after the reset it is
    # empty, proving the average scale never blended into last-frame stats.
    assert switched.baseline is None
    # Switching back to last-frame RSSI resets again rather than reusing
    # average-channel statistics.
    back = processor.add(observed(11, last_rssi_dbm=-60.0))
    assert "signal_unit_changed" in back.flags
    assert back.baseline is None
    # LQI alone carries no measurement: flagged, featureless, state kept.
    lqi_only = processor.add(SignalSample(
        "test", "link-a", base + timedelta(seconds=12), lqi=200.0))
    assert "no_rssi" in lqi_only.flags
    assert lqi_only.feature is None
    assert "signal_unit_changed" not in lqi_only.flags


def test_occupancy_without_features_is_unknown_not_clear():
    state = infer_shadow_occupancy("room", [])
    assert state.probability is None
    assert state.label == "unknown"


def test_occupancy_aggregates_links_and_bounds_probability():
    now = datetime.now(timezone.utc)
    states = [LinkState(f"l{i}", 8, -60, 1, -65, -3, 0.9, 0.7, now) for i in range(2)]
    room = aggregate_links(states, {"l0": "living", "l1": "living"})["living"]
    assert 0 <= room.probability <= 1
    # Evidence-only: the occupied/clear decision belongs to RoomPresenceModel.
    assert room.label == "evidence_only"
    assert room.link_count == 2
    assert room.confidence == "heuristic"


def test_occupancy_reports_evidence_only_regardless_of_score():
    # RoomState carries calibrated evidence; the label never decides —
    # that is RoomPresenceModel's single decision point.
    now = datetime.now(timezone.utc)
    for feature in (0.1, 0.9):
        states = [LinkState(f"l{i}", 8, -60, 1, -65, -3, 0.9, feature, now)
                  for i in range(3)]
        room = infer_shadow_occupancy("r", states)
        assert room.label == "evidence_only"
        assert room.probability is not None


def test_link_weights_scale_room_evidence():
    # Unresolved/inter-room links are down-weighted so they cannot dominate
    # a room's aggregate the way fully-attributed links do.
    now = datetime.now(timezone.utc)
    states = [LinkState(f"l{i}", 8, -60, 1, -65, -3, 0.9, f, now)
              for i, f in enumerate((0.7, 0.3))]
    rooms = {"l0": "r", "l1": "r"}
    full = aggregate_links(states, rooms)["r"]
    assert full.probability == pytest.approx((0.7 * 0.9 + 0.3 * 0.9) / 2)
    # Down-weighting the stronger link lowers the top-links mean.
    weighted = aggregate_links(states, rooms,
                               link_weights={"l0": 0.5, "l1": 1.0})["r"]
    assert weighted.probability == pytest.approx((0.7 * 0.9 * 0.5 + 0.3 * 0.9) / 2)
    assert weighted.probability < full.probability
    # A weight of exactly 0 removes the link from the usable set entirely.
    none_left = infer_shadow_occupancy("r", states,
                                       link_weights={"l0": 0.0, "l1": 0.0})
    assert none_left.label == "unknown"
    assert none_left.link_count == 0


def test_extra_rooms_let_inter_room_link_evidence_two_rooms():
    # An inter-room link's path straddles both rooms: with link_extra_rooms
    # it contributes to its primary room and weakly to the target room.
    now = datetime.now(timezone.utc)
    states = [LinkState("l0", 8, -60, 1, -65, -3, 0.9, 0.7, now)]
    rooms = aggregate_links(states, {"l0": "kitchen"},
                            link_extra_rooms={"l0": ("office",)})
    assert set(rooms) == {"kitchen", "office"}
    assert rooms["kitchen"].link_count == 1
    assert rooms["office"].link_count == 1
    # Without extras the link only feeds its primary room.
    primary_only = aggregate_links(states, {"l0": "kitchen"})
    assert set(primary_only) == {"kitchen"}


def test_per_room_link_weight_keys_override_link_wide_weights():
    # (room, link) tuple keys let the same link carry different weights in
    # its primary and secondary rooms; the damped room scores lower.
    now = datetime.now(timezone.utc)
    states = [LinkState("l0", 8, -60, 1, -65, -3, 0.9, 0.7, now)]
    rooms = aggregate_links(
        states, {"l0": "kitchen"},
        link_extra_rooms={"l0": ("office",)},
        link_weights={("kitchen", "l0"): 1.0, ("office", "l0"): 0.1,
                      "l0": 1.0})
    kitchen_ev = dict(rooms["kitchen"].top_links)["l0"]
    office_ev = dict(rooms["office"].top_links)["l0"]
    assert kitchen_ev > 0
    assert office_ev == pytest.approx(kitchen_ev * 0.1)


def test_rssi_divergence_feature_needs_ready_baseline():
    # |LastRssi - AverageRssi| is normalized per link against its own
    # history, so it is a calibrated feature like the others: nothing is
    # emitted while the baseline is still learning.
    base = datetime(2025, 1, 1, tzinfo=timezone.utc)

    def observed(i, last, avg):
        return SignalSample("test", "link-a", base + timedelta(seconds=i),
                            rssi_dbm=last,
                            metadata={"last_rssi_dbm": last, "average_rssi_dbm": avg})

    processor = LinkProcessor()
    first = processor.add(observed(0, -62.0, -63.0))
    assert "baseline_learning" in first.flags
    assert first.feature is None
    quiet_feature = None
    for i in range(1, 15):
        state = processor.add(observed(i, -62.0, -63.0))
        quiet_feature = state.feature
    # A last-vs-average gap far outside the link's own history stands out
    # against the calibrated empty distribution.
    spike = processor.add(observed(15, -58.0, -63.0))
    assert spike.feature is not None and quiet_feature is not None
    assert "feature_divergence" in spike.flags
    assert spike.feature > max(0.1, quiet_feature * 10)

    # Without the metadata pair there is no divergence channel at all.
    quiet = processor.add(sample(-62.0, 16))
    assert quiet.feature is None or quiet.feature <= quiet_feature + 0.05


def test_error_rates_damp_link_quality_and_flag_degraded_links():
    # NeighborTable error rates are percentages (0-100); the worst reported
    # rate scales quality down as evidence dampening.
    processor = LinkProcessor()
    for i in range(5):
        state = processor.add(SignalSample(
            "test", "link-a",
            datetime(2025, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=i),
            rssi_dbm=-60.0, metadata={"frame_error_rate": 40.0}))
    assert state.quality == pytest.approx(0.6)
    assert "high_link_error_rate" not in state.flags

    for i in range(5, 10):
        state = processor.add(SignalSample(
            "test", "link-a",
            datetime(2025, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=i),
            rssi_dbm=-60.0, metadata={"frame_error_rate": 80.0}))
    assert state.quality == pytest.approx(0.2)
    assert "high_link_error_rate" in state.flags

    # Out-of-range reports are non-conformant devices: ignored, not clamped.
    odd = processor.add(SignalSample(
        "test", "link-a",
        datetime(2025, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=10),
        rssi_dbm=-60.0, metadata={"frame_error_rate": 124.0}))
    assert odd.quality == pytest.approx(1.0)


def test_uncorroborated_link_spike_is_damped():
    # One noisy link in a large mesh must not be able to dominate the room
    # score through the top-k mean alone; the corroboration damp scales the
    # aggregate down until enough weighted links agree.
    now = datetime.now(timezone.utc)
    states = [LinkState(f"l{i}", 8, -60, 1, -60, 0, 1.0, 0.0, now) for i in range(9)]
    states.append(LinkState("l9", 8, -60, 1, -50, 3, 1.0, 0.9, now))
    room = infer_shadow_occupancy("room", states)
    # top-5 mean = (0.9 + 0 + 0 + 0 + 0) / 5 = 0.18
    # elevated weight 1 of 10 -> corroboration 0.4 -> factor 0.65 + 0.35*0.4 = 0.79
    assert room.probability == pytest.approx(0.1422, abs=1e-3)
    assert "weak_link_corroboration" in room.evidence


def test_corroborated_links_release_full_score():
    # Once >=25% of the room's link weight shows elevated evidence, the
    # damp is fully released and the top-k mean passes through unchanged.
    now = datetime.now(timezone.utc)
    states = [LinkState(f"l{i}", 8, -60, 1, -60, 0, 1.0, 0.9 if i < 3 else 0.0, now)
              for i in range(10)]
    room = infer_shadow_occupancy("room", states)
    # top-5 mean = (0.9 * 3 + 0 + 0) / 5 = 0.54, corroboration saturated
    assert room.probability == pytest.approx(0.54)
    assert "weak_link_corroboration" not in room.evidence


def test_infer_shadow_occupancy_reports_top_contributing_links():
    # Traceability: the room state names the links that drove the score.
    states = [
        LinkState("matter-1:a", 5, -60.0, 1.0, -60.0, 0.0, 1.0, 0.0,
                  datetime(2025, 1, 1, tzinfo=timezone.utc), ()),
        LinkState("matter-1:b", 5, -60.0, 1.0, -55.0, 2.0, 1.0, 0.8,
                  datetime(2025, 1, 1, tzinfo=timezone.utc), ()),
        LinkState("matter-1:c", 5, -60.0, 1.0, -60.0, 0.0, 1.0, 0.1,
                  datetime(2025, 1, 1, tzinfo=timezone.utc), ()),
    ]
    state = infer_shadow_occupancy("room", states)
    assert state.probability is not None
    assert state.top_links
    assert state.top_links[0][0] == "matter-1:b"
    assert state.top_links[0][1] >= state.top_links[-1][1]


def test_persistence_feature_detects_sustained_small_offset():
    # A steady ~3 dB shadow sits exactly at the instantaneous deviation
    # floor, so the deviation feature alone scores ~0. The persistence
    # channel still accumulates evidence because the offset never leaves.
    processor = LinkProcessor()
    for i in range(10):
        processor.add(sample(-60.0, i))
    spike = processor.add(sample(-63.0, 10))
    assert spike.feature is None or spike.feature < 0.5
    state = spike
    for i in range(11, 20):
        state = processor.add(sample(-63.0, i))
    assert state.feature is not None and state.feature >= 0.9


def test_topology_change_discards_link_baseline():
    # rloc16/is_child identify the measured route; when they change, the old
    # baseline describes a different radio path. path_cost is deliberately
    # not a topology key: it lives in RouteTable and fluctuates with the
    # presence signal itself.
    meta = {"rloc16": 100.0, "is_child": False, "path_cost": 1.0}

    base = datetime(2025, 1, 1, tzinfo=timezone.utc)

    def routed(i, **overrides):
        return SignalSample("test", "link-a", base + timedelta(seconds=i),
                            rssi_dbm=-60.0, metadata={**meta, **overrides})

    processor = LinkProcessor()
    for i in range(10):
        processor.add(routed(i))
    # A path_cost change alone must NOT reset: it is not link topology.
    cost_only = processor.add(routed(10, path_cost=2.0))
    assert "topology_changed" not in cost_only.flags
    # An rloc16 change is a different route: baseline discarded, relearn.
    changed = processor.add(routed(11, rloc16=200.0))
    assert "topology_changed" in changed.flags
    assert changed.feature is None
    assert changed.baseline is None
    for i in range(12, 21):
        processor.add(routed(i, rloc16=200.0))
    relearned = processor.add(routed(21, rloc16=200.0))
    assert relearned.baseline is not None
    assert "topology_changed" not in relearned.flags
    # RSSI-only movement under a stable route never resets the baseline.
    rssi_move = processor.add(SignalSample(
        "test", "link-a", base + timedelta(seconds=22),
        rssi_dbm=-55.0, metadata={**meta, "rloc16": 200.0}))
    assert "topology_changed" not in rssi_move.flags


def test_common_mode_rejection_removes_network_wide_elevation():
    # Every link reporting the same moderate evidence is a common
    # disturbance, not room-local signal. The median is computed
    # leave-room-out: room "r" is scored against the other eight links.
    now = datetime.now(timezone.utc)
    states = ([LinkState(f"r{i}", 8, -60, 1, -60, 0, 1.0, 0.5, now) for i in range(3)]
              + [LinkState(f"o{i}", 8, -60, 1, -60, 0, 1.0, 0.5, now) for i in range(8)])
    rooms = {f"r{i}": "r" for i in range(3)} | {f"o{i}": "other" for i in range(8)}
    direct = infer_shadow_occupancy("r", states[:3])
    aggregated = aggregate_links(states, rooms)["r"]
    assert "common_mode_rejected" in aggregated.evidence
    assert aggregated.probability == pytest.approx(0.0)
    assert aggregated.probability < direct.probability


def test_common_mode_rejection_preserves_local_residual():
    # Links above the common level keep their residual evidence: the eight
    # background links set the 0.5 center, the room's two 0.9 links keep 0.4.
    now = datetime.now(timezone.utc)
    states = ([LinkState(f"r{i}", 8, -60, 1, -50, 3, 1.0, 0.9, now) for i in range(2)]
              + [LinkState(f"o{i}", 8, -60, 1, -60, 0, 1.0, 0.5, now) for i in range(8)])
    rooms = {f"r{i}": "r" for i in range(2)} | {f"o{i}": "other" for i in range(8)}
    aggregated = aggregate_links(states, rooms)["r"]
    assert aggregated.probability == pytest.approx(0.4)


def test_common_mode_rejection_needs_minimum_link_count():
    # Below COMMON_MODE_MIN_LINKS there is no stable median, so nothing is
    # subtracted and the evidence flags stay honest.
    now = datetime.now(timezone.utc)
    states = [LinkState(f"l{i}", 8, -60, 1, -60, 0, 1.0, 0.9, now) for i in range(4)]
    rooms = {f"l{i}": "r" for i in range(4)}
    aggregated = aggregate_links(states, rooms)["r"]
    assert "common_mode_rejected" not in aggregated.evidence
    assert aggregated.probability == pytest.approx(0.9)


def test_bidirectional_links_count_as_one_path():
    # A->B and B->A measure the same physical path and must not corroborate
    # each other: the group collapses to one path with the mean feature.
    now = datetime.now(timezone.utc)
    a_to_b = LinkState("matter-1:aa", 8, -60, 1, -65, -3, 0.9, 0.8, now)
    b_to_a = LinkState("matter-2:bb", 8, -60, 1, -70, -5, 0.7, 0.6, now)
    endpoints = {"matter-1:aa": ("AA" * 8, "BB" * 8),
                 "matter-2:bb": ("BB" * 8, "AA" * 8)}
    states, members = group_link_paths([a_to_b, b_to_a], endpoints)
    assert len(states) == 1
    assert states[0].feature == pytest.approx(0.7)
    assert states[0].quality == pytest.approx(0.8)
    assert set(members[states[0].link_id]) == {"matter-1:aa", "matter-2:bb"}
    room = aggregate_links([a_to_b, b_to_a],
                           {"matter-1:aa": "kitchen", "matter-2:bb": "kitchen"},
                           link_endpoints=endpoints)["kitchen"]
    assert room.link_count == 1


def test_links_without_endpoints_stay_singleton_paths():
    now = datetime.now(timezone.utc)
    states = [LinkState("l0", 8, -60, 1, -65, -3, 0.9, 0.8, now),
              LinkState("l1", 8, -60, 1, -65, -3, 0.9, 0.8, now)]
    paths, members = group_link_paths(states, {"l0": ("AA" * 8, "BB" * 8)})
    # l0 has resolvable endpoints so it becomes a single-member path; l1
    # has none and stays a singleton under its own id.
    assert len(paths) == 2
    path0 = next(s for s in paths if s.link_id != "l1")
    assert members[path0.link_id] == ("l0",)
    assert members["l1"] == ("l1",)


def test_single_path_room_is_damped():
    # One physical path cannot corroborate itself: below MIN_ROOM_PATHS the
    # aggregate is damped by BREADTH_DAMPING regardless of corroboration.
    now = datetime.now(timezone.utc)
    states = [LinkState("l0", 8, -60, 1, -50, 3, 1.0, 0.9, now)]
    single = infer_shadow_occupancy("r", states)
    pair = infer_shadow_occupancy("r", states + [LinkState("l1", 8, -60, 1, -50, 3, 1.0, 0.9, now)])
    assert single.probability is not None and pair.probability is not None
    assert single.probability == pytest.approx(pair.probability * 0.5, rel=0.2)
    assert "insufficient_path_breadth" in single.evidence


def test_leave_room_out_common_mode_uses_other_rooms():
    # A large occupied room must not subtract its own evidence: the pool for
    # room "r" excludes r's links, so with fewer than MIN links elsewhere no
    # rejection happens even though r dominates the network.
    now = datetime.now(timezone.utc)
    states = [LinkState(f"r{i}", 8, -60, 1, -50, 3, 1.0, 0.9, now) for i in range(10)]
    rooms = {f"r{i}": "r" for i in range(10)}
    aggregated = aggregate_links(states, rooms)["r"]
    assert "common_mode_rejected" not in aggregated.evidence
    assert aggregated.probability == pytest.approx(0.9)


def _counter_sample(i, rssi=-60.0, **meta):
    base = datetime(2025, 1, 1, tzinfo=timezone.utc)
    return SignalSample("test", "link-a", base + timedelta(seconds=10 * i),
                        rssi_dbm=rssi, metadata=meta)


def test_advancing_mle_counter_survives_stuck_link_counter():
    # Firmware that never updates linkFrameCounter must not veto freshness:
    # an advancing mleFrameCounter still proves new frames arrived.
    processor = LinkProcessor()
    meta = {"link_frame_counter": 5, "mle_frame_counter": 10}
    processor.add(_counter_sample(0, **meta))
    for i in range(1, 5):
        state = processor.add(_counter_sample(i, **meta))
        assert "no_new_frame" in state.flags
    state = processor.add(_counter_sample(5, link_frame_counter=5,
                                          mle_frame_counter=11))
    assert "no_new_frame" not in state.flags


def test_static_counters_fall_back_to_row_age():
    # With every counter frozen, the neighbor row's own age decides: a
    # last-heard frame younger than the poll gap is a new measurement.
    processor = LinkProcessor()
    meta = {"link_frame_counter": 5, "mle_frame_counter": 10}
    processor.add(_counter_sample(0, age_seconds=3, **meta))
    fresh = processor.add(_counter_sample(1, age_seconds=3, **meta))
    assert "no_new_frame" not in fresh.flags
    stale = processor.add(_counter_sample(2, age_seconds=25, **meta))
    assert "no_new_frame" in stale.flags


def test_counter_less_row_uses_age_fallback():
    # Rows without any frame counter (e.g. OTBR-style feeds) were previously
    # treated as fresh on every poll because the fallback compared the stamp
    # against itself; the age check must use the previous poll's timestamp.
    processor = LinkProcessor()
    processor.add(_counter_sample(0, age_seconds=3))
    fresh = processor.add(_counter_sample(1, age_seconds=3))
    assert "no_new_frame" not in fresh.flags
    stale = processor.add(_counter_sample(2, age_seconds=25))
    assert "no_new_frame" in stale.flags
