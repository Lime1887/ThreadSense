"""Per-link ``traffic`` feature: frame-counter arrival rate."""
from datetime import datetime, timedelta, timezone

import pytest

from models.samples import SignalSample
from processing.algorithm import LinkProcessor
from custom_components.threadsense.core.algorithm import LinkTuning

BASE = datetime(2025, 1, 1, tzinfo=timezone.utc)
LINK = "link-a"


def _obs(i, counter=None, step=10, rssi=-60.0, link=LINK, **meta):
    metadata = dict(meta)
    if counter is not None:
        metadata["link_frame_counter"] = counter
    return SignalSample("test", link, BASE + timedelta(seconds=step * i),
                        rssi_dbm=rssi, metadata=metadata)


def _names(state):
    return dict(state.features)


def _feed(processor, start, count, counter_fn, **meta):
    states = []
    for j in range(count):
        i = start + j
        states.append(processor.add(_obs(i, counter_fn(i), **meta)))
    return states


def test_steady_counter_rate_produces_neutral_traffic_feature():
    # One counter tick per 10 s poll is a steady cadence: after warmup the
    # traffic feature is present for provenance but stays near zero.
    processor = LinkProcessor()
    states = _feed(processor, 0, 15, lambda i: i)
    names = _names(states[-1])
    assert "traffic" in names
    assert names["traffic"] < 0.3
    assert states[-1].feature is not None


def test_burst_raises_traffic_and_quiet_polling_decays_it():
    processor = LinkProcessor()
    _feed(processor, 0, 15, lambda i: i)
    # Burst: the counter jumps 50 ticks per 10 s poll — 50x the steady rate.
    counter = 14
    burst = []
    for j in range(6):
        counter += 50
        burst.append(processor.add(_obs(15 + j, counter)))
    burst_names = _names(burst[-1])
    assert "traffic" in burst_names
    assert burst_names["traffic"] > 0.5
    # Quiet again: one tick per poll restores the steady cadence and the
    # feature decays back to neutral.
    steady = []
    for j in range(6):
        counter += 1
        steady.append(processor.add(_obs(21 + j, counter)))
    steady_names = _names(steady[-1])
    assert "traffic" in steady_names
    assert steady_names["traffic"] < burst_names["traffic"]
    assert steady_names["traffic"] < 0.3


def test_traffic_needs_minimum_rate_history():
    # The first observation only anchors the cadence; with fewer than
    # TRAFFIC_MIN_SAMPLES rates the link yields no traffic feature at all
    # (not a zero).
    processor = LinkProcessor()
    states = _feed(processor, 0, 6, lambda i: i)
    for state in states:
        assert "traffic" not in _names(state)
    # Once enough rates accumulate the feature appears.
    states = _feed(processor, 6, 8, lambda i: i)
    assert "traffic" in _names(states[-1])


def test_same_counter_polls_do_not_dilute_rate():
    # Polls that re-report the same counter are 'same' freshness: they must
    # not append ~0 rates, or steady traffic would be diluted by quiet
    # polling. Interleave same-counter polls inside a steady run.
    processor = LinkProcessor()
    counter = 0
    for i in range(15):
        counter += 1
        processor.add(_obs(i, counter))
        if i % 3 == 0:
            # Same counter, later stamp: no new frame, no rate sample.
            processor.add(SignalSample(
                "test", LINK, BASE + timedelta(seconds=10 * i + 5),
                rssi_dbm=-60.0, metadata={"link_frame_counter": counter}))
    # 14 rates from the 15 advancing polls; the 5 quiet polls add none.
    assert len(processor._traffic_rates[LINK]) == 14
    # Steady advancing counters resume; the long gap since the last
    # advancing observation is one honest low-rate sample.
    states = _feed(processor, 20, 4, lambda i: counter + (i - 19))
    assert len(processor._traffic_rates[LINK]) == 18
    assert "traffic" in _names(states[-1])


def test_counter_reset_clears_traffic_history():
    processor = LinkProcessor()
    states = _feed(processor, 0, 15, lambda i: i)
    assert "traffic" in _names(states[-1])
    reset = processor.add(_obs(15, 3))
    assert "counter_reset" in reset.flags
    # Relearn: rate history was cleared, so traffic stays absent until
    # enough new rates accumulate again.
    counter = 3
    relearned = []
    for j in range(7):
        counter += 1
        relearned.append(processor.add(_obs(16 + j, counter)))
    for state in relearned:
        assert "traffic" not in _names(state)
    for j in range(6):
        counter += 1
        relearned.append(processor.add(_obs(23 + j, counter)))
    assert "traffic" in _names(relearned[-1])


def test_topology_change_clears_traffic_history():
    def routed(i, counter, rloc16):
        return _obs(i, counter, rloc16=rloc16, is_child=False)

    processor = LinkProcessor()
    for i in range(15):
        processor.add(routed(i, i, 100.0))
    changed = processor.add(routed(15, 15, 200.0))
    assert "topology_changed" in changed.flags
    counter = 15
    relearned = []
    for j in range(13):
        counter += 1
        relearned.append(processor.add(routed(16 + j, counter, 200.0)))
    # Early relearn polls have no traffic feature; it returns once the
    # rate history is deep enough again.
    assert "traffic" not in _names(relearned[5])
    assert "traffic" in _names(relearned[-1])


def test_signal_unit_change_clears_traffic_history():
    processor = LinkProcessor()
    for i in range(15):
        processor.add(_obs(i, i, last_rssi_dbm=-60.0))
    switched = processor.add(_obs(15, 15, average_rssi_dbm=-60.0))
    assert "signal_unit_changed" in switched.flags
    counter = 15
    relearned = []
    for j in range(13):
        counter += 1
        relearned.append(processor.add(_obs(16 + j, counter,
                                             average_rssi_dbm=-60.0)))
    assert "traffic" not in _names(relearned[5])
    assert "traffic" in _names(relearned[-1])


def test_forget_clears_traffic_history():
    processor = LinkProcessor()
    _feed(processor, 0, 15, lambda i: i)
    processor.forget(LINK)
    counter = 14
    relearned = []
    for j in range(13):
        counter += 1
        relearned.append(processor.add(_obs(15 + j, counter)))
    assert "traffic" not in _names(relearned[5])
    assert "traffic" in _names(relearned[-1])


def test_counterless_samples_have_no_traffic_feature():
    # Rows without frame counters still produce RSSI features but never a
    # traffic feature, and must not crash.
    processor = LinkProcessor()
    states = _feed(processor, 0, 15, lambda i: None)
    for state in states:
        assert "traffic" not in _names(state)
    assert states[-1].feature is not None


def test_mle_counter_alone_feeds_traffic():
    # Without link_frame_counter the mle_frame_counter channel is used.
    processor = LinkProcessor()
    states = []
    for i in range(15):
        states.append(processor.add(SignalSample(
            "test", LINK, BASE + timedelta(seconds=10 * i), rssi_dbm=-60.0,
            metadata={"mle_frame_counter": i})))
    assert "traffic" in _names(states[-1])


def test_traffic_disabled_via_link_tuning():
    processor = LinkProcessor(
        tuning=LinkTuning(disabled_features=frozenset({"traffic"})))
    states = _feed(processor, 0, 15, lambda i: i)
    names = _names(states[-1])
    assert "traffic" not in names
    # Other features still flow, so the link is not simply featureless.
    assert names
