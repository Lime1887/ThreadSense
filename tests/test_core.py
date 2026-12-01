from datetime import datetime, timezone, timedelta

import pytest

from models.samples import LinkState, SignalSample
from processing.algorithm import LinkProcessor, aggregate_links, infer_shadow_occupancy, robust_mad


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

    occupied = 0
    for i, states in _quiet_links(LinkProcessor(), 10, 400, random.Random(1)):
        if i >= 60:
            occupied += infer_shadow_occupancy("room", states).label == "occupied"
    assert occupied == 0


def test_step_on_links_among_many_quiet_links_is_detected():
    # A body shadow perturbs several mesh links at once; the room aggregate
    # averages the strongest links, so single-link motion in a large mesh is
    # intentionally weak evidence.
    import random

    def person_on_links(i, k):
        return -10.0 if k < 4 and i >= 300 else 0.0

    labels = [infer_shadow_occupancy("room", states).label
              for i, states in _quiet_links(LinkProcessor(), 10, 330, random.Random(1),
                                            person_on_links) if i >= 300]
    assert labels.count("occupied") >= 0.8 * len(labels)


def test_signal_unit_switch_restarts_link_statistics():
    # A link that reports RSSI (dBm) on some polls and only LQI (0-255) on
    # others must not blend the two scales in one baseline: the second scale
    # would fabricate huge deviations. The unit switch resets the link's
    # statistics and flags the transition.
    processor = LinkProcessor()
    for i in range(10):
        processor.add(sample(-60 + (i % 2), i))
    switched = processor.add(SignalSample(
        "test", "link-a",
        datetime(2025, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=10),
        lqi=200.0))
    assert "signal_unit_changed" in switched.flags
    assert "baseline_learning" in switched.flags
    # The reported baseline is the pre-sample center: after the reset it is
    # empty, proving the LQI scale never blended into the RSSI statistics.
    assert switched.baseline is None
    # And switching back to RSSI resets again rather than reusing LQI stats.
    back = processor.add(sample(-60, 11))
    assert "signal_unit_changed" in back.flags
    assert back.baseline is None


def test_occupancy_without_features_is_unknown_not_clear():
    state = infer_shadow_occupancy("room", [])
    assert state.probability is None
    assert state.label == "unknown"


def test_occupancy_aggregates_links_and_bounds_probability():
    now = datetime.now(timezone.utc)
    states = [LinkState(f"l{i}", 8, -60, 1, -65, -3, 0.9, 0.7, now) for i in range(2)]
    room = aggregate_links(states, {"l0": "living", "l1": "living"})["living"]
    assert 0 <= room.probability <= 1
    assert room.label == "occupied"
    assert room.link_count == 2
    assert room.confidence == "heuristic"


def test_occupied_threshold_changes_label():
    now = datetime.now(timezone.utc)
    states = [LinkState(f"l{i}", 8, -60, 1, -65, -3, 0.9, 0.4, now) for i in range(2)]
    strict = aggregate_links(states, {"l0": "r", "l1": "r"}, occupied_threshold=0.9)["r"]
    loose = aggregate_links(states, {"l0": "r", "l1": "r"}, occupied_threshold=0.1)["r"]
    assert strict.probability == loose.probability
    assert strict.label == "clear"
    assert loose.label == "occupied"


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


def test_rssi_divergence_feature_needs_no_baseline():
    # |LastRssi - AverageRssi| is self-normalizing: it can carry evidence
    # while the link baseline is still collecting.
    processor = LinkProcessor()
    state = processor.add(SignalSample(
        "test", "link-a",
        datetime(2025, 1, 1, tzinfo=timezone.utc),
        rssi_dbm=-62.0,
        metadata={"last_rssi_dbm": -62.0, "average_rssi_dbm": -63.0}))
    assert "baseline_learning" in state.flags
    assert state.feature is not None
    assert state.feature == pytest.approx(0.1)  # 1 dB of 10 dB scale

    # Without the metadata pair there is no divergence channel at all.
    quiet = processor.add(sample(-62.0, 1))
    assert quiet.feature is None or quiet.feature < 0.1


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
