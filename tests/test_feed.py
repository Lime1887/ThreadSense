"""Tests for the neighbor-diagnostics feed parser."""
from datetime import datetime, timezone

import pytest

from custom_components.threadsense.collectors.neighbors import (
    MAX_FEED_ROWS,
    feed_neighbor_rows,
    feed_observer_id,
    iter_feed_nodes,
    parse_feed_payload,
)

TS = datetime(2025, 6, 1, tzinfo=timezone.utc)


def _node(observer="node-1", rows=None):
    return {"ObserverId": observer, "NeighborTable": rows if rows is not None else [
        {"ExtAddress": "aa", "LastRssi": -64, "AverageRssi": -70, "LQI": 180, "Age": 3},
    ]}


def test_parse_feed_payload_list_shape():
    samples = parse_feed_payload([_node("obs-a"), _node("obs-b")], timestamp=TS)
    assert len(samples) == 2
    assert {s.link_id.split(":")[0] for s in samples} == {"obs-a", "obs-b"}
    assert all(s.source_id == "thread_neighbor_feed" for s in samples)
    assert all(s.rssi_dbm == -64 for s in samples)


def test_parse_feed_payload_nodes_wrapper_and_single_node():
    wrapped = parse_feed_payload({"nodes": [_node("n1")]}, timestamp=TS)
    assert len(wrapped) == 1
    single = parse_feed_payload(_node("solo"), timestamp=TS)
    assert len(single) == 1
    assert single[0].link_id.startswith("solo:")


def test_parse_feed_payload_skips_rows_without_measurements():
    node = _node(rows=[{"ExtAddress": "no-values"}, {"ExtAddress": "bad", "LastRssi": "n/a"}])
    assert parse_feed_payload([node], timestamp=TS) == []


def test_parse_feed_payload_ignores_route_only_fields():
    # PathCost/LQIIn/LQIOut are RouteTableStruct fields (forwarding state),
    # not NeighborTable measurements; a feed row carrying them must not
    # fabricate neighbor metadata from them.
    node = _node(rows=[{"ExtAddress": "aa", "LastRssi": -64, "Age": 3,
                        "LinkQualityIn": 3, "LinkQualityOut": 2, "PathCost": 1}])
    samples = parse_feed_payload([node], timestamp=TS)
    assert len(samples) == 1
    meta = samples[0].metadata
    assert "link_quality_in" not in meta
    assert "link_quality_out" not in meta
    assert "path_cost" not in meta


def test_parse_feed_payload_marks_stale_rows():
    node = _node(rows=[{"ExtAddress": "old", "LastRssi": -80, "Age": 300}])
    samples = parse_feed_payload([node], timestamp=TS)
    assert len(samples) == 1
    assert "stale" in samples[0].quality_flags


def test_parse_feed_payload_treats_invalid_values_as_missing():
    # OpenThread reports an unknown RSSI as 127; LQI scaling differs across
    # stacks; json.loads accepts NaN literals. None of these may raise or be
    # kept as measurements.
    node = _node(rows=[
        {"ExtAddress": "bad-last", "LastRssi": 127, "AverageRssi": -70, "LQI": 3},
        {"ExtAddress": "bad-lqi", "LastRssi": -60, "LQI": 300},
        {"ExtAddress": "nan", "LastRssi": float("nan"), "LQI": 3},
        {"ExtAddress": "strings", "LastRssi": "-62", "LQI": "180"},
    ])
    samples = parse_feed_payload([node], timestamp=TS)
    assert len(samples) == 4
    assert any(s.rssi_dbm == -70.0 and s.lqi == 3.0 for s in samples)
    assert any(s.rssi_dbm == -60.0 and s.lqi is None for s in samples)
    assert any(s.rssi_dbm is None and s.lqi == 3.0 for s in samples)
    assert any(s.rssi_dbm == -62.0 and s.lqi == 180.0 for s in samples)


def test_parse_feed_payload_deduplicates_repeated_links():
    node = _node(rows=[
        {"ExtAddress": "aa", "LastRssi": -60},
        {"ExtAddress": "aa", "LastRssi": -61},  # same neighbor listed twice
        {"ExtAddress": "bb", "LastRssi": -70},
    ])
    samples = parse_feed_payload([node], timestamp=TS)
    assert len(samples) == 2
    assert samples[0].rssi_dbm == -60.0  # first row wins, like the Matter reader


def test_feed_observer_id_is_capped():
    assert len(feed_observer_id({"id": "x" * 500})) == 128


def test_parse_feed_payload_rejects_garbage():
    assert parse_feed_payload(None, timestamp=TS) == []
    assert parse_feed_payload("not json", timestamp=TS) == []
    assert parse_feed_payload({"unexpected": 1}, timestamp=TS) == []
    assert list(iter_feed_nodes(42)) == []


def test_observer_id_fallbacks_and_row_aliases():
    assert feed_observer_id({}) == "observer"
    assert feed_observer_id({"id": "x1"}) == "x1"
    assert feed_neighbor_rows({"neighbors": [{"LastRssi": -60}]}) == [{"LastRssi": -60}]
    assert feed_neighbor_rows({"NeighborTable": "nope"}) == []


def test_parse_feed_payload_rejects_excessive_rows():
    # A 1 MiB payload of tiny rows must not allocate unbounded samples.
    node = {"ObserverId": "o", "NeighborTable": [
        {"ExtAddress": f"e{i}", "LastRssi": -60} for i in range(MAX_FEED_ROWS + 1)]}
    with pytest.raises(ValueError, match="row limit"):
        parse_feed_payload([node], timestamp=TS)
    # Rows are counted across nodes too.
    nodes = [_node("a", rows=[{"ExtAddress": "x", "LastRssi": -60}] * MAX_FEED_ROWS),
             _node("b", rows=[{"ExtAddress": "y", "LastRssi": -60}])]
    with pytest.raises(ValueError, match="row limit"):
        parse_feed_payload(nodes, timestamp=TS)
