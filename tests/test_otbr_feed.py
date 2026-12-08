"""Tests for the OTBR neighbor-table feed exporter (tools/otbr_neighbor_feed.py)."""
import http.client
import importlib.util
import json
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from custom_components.threadsense.collectors.neighbors import parse_feed_payload

_TOOL_PATH = Path(__file__).resolve().parents[1] / "tools" / "otbr_neighbor_feed.py"
_spec = importlib.util.spec_from_file_location("otbr_neighbor_feed", _TOOL_PATH)
feed_tool = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(feed_tool)

# Realistic `ot-ctl neighbor table` output (OpenThread CLI table format).
_TABLE = """\
| Role | RLOC16 | Age | Avg RSSI | Last RSSI |R|S|D|N| Extended MAC     |
+------+--------+-----+----------+-----------+-+-+-+------------------+
| R | 0x8c00 | 5 | -76 | -76 |1|1|1|1| c208cac4616521eb |
| C | 0xcc01 | 96 | -46 | -51 |1|1|1|1| 1eb9ba8a6522636b |
| R | 0xf000 | 3 | - | - |1|0|1|1| 0ad7ed6beaa6016d |
Done
"""


def test_parse_neighbor_table_extracts_measured_rows():
    rows = feed_tool.parse_neighbor_table_output(_TABLE)
    assert len(rows) == 2  # the row without RSSI values is dropped
    assert rows[0]["Age"] == 5
    assert rows[0]["AverageRssi"] == -76.0
    assert rows[0]["LastRssi"] == -76.0
    assert rows[0]["ExtAddress"] == "c208cac4616521eb"
    assert rows[1]["LastRssi"] == -51.0


def test_parse_tolerates_alternate_headers():
    table = """\
| Role | RLOC16 | Age | Average RSSI | Last RSSI | Extended MAC |
+------+--------+-----+--------------+-----------+------------------+
| R | 0x0400 | 8 | -58 | -59 | 265edb578a0f00eb |
Done
"""
    rows = feed_tool.parse_neighbor_table_output(table)
    assert len(rows) == 1
    assert rows[0]["AverageRssi"] == -58.0


def test_feed_payload_is_pseudonymized_and_stable():
    rows = feed_tool.parse_neighbor_table_output(_TABLE)
    payload = feed_tool.build_feed_payload(rows, "otbr-1")
    node = payload["nodes"][0]
    assert node["ObserverId"] == "otbr-1"
    exts = [r["ExtAddress"] for r in node["NeighborTable"]]
    assert all(e.startswith("ot-") for e in exts)
    assert "c208cac4616521eb" not in json.dumps(payload)
    again = feed_tool.build_feed_payload(rows, "otbr-1")
    assert exts == [r["ExtAddress"] for r in again["nodes"][0]["NeighborTable"]]
    other = feed_tool.build_feed_payload(rows, "otbr-2")
    assert exts != [r["ExtAddress"] for r in other["nodes"][0]["NeighborTable"]]


# Realistic `ot-ctl router table` output.
_ROUTER_TABLE = """\
| ID | RLOC16 | Next Hop | Path Cost | LQ In | LQ Out | Age | Extended MAC     | Link |
+----+--------+----------+-----------+-------+--------+-----+------------------+------+
|  6 | 0x1800 |       63 |         1 |     3 |      2 |  10 | c208cac4616521eb |    0 |
| 35 | 0x8c00 |       63 |         1 |     3 |      3 |  10 | 9a91556102c39ddb |    1 |
Done
"""


def test_router_table_metrics_merge_by_address():
    rows = feed_tool.parse_neighbor_table_output(_TABLE)
    metrics = feed_tool.parse_router_table_output(_ROUTER_TABLE)
    feed_tool.merge_router_metrics(rows, metrics)
    by_mac = {r["ExtAddress"]: r for r in rows}
    assert by_mac["c208cac4616521eb"]["LinkQualityIn"] == 3
    assert by_mac["c208cac4616521eb"]["LinkQualityOut"] == 2
    assert by_mac["c208cac4616521eb"]["PathCost"] == 1
    # Neighbors without a router-table entry stay untouched.
    assert "LinkQualityIn" not in by_mac["1eb9ba8a6522636b"]


def test_age_column_is_not_confused_by_average_rssi():
    # "average rssi" contains the substring "age"; the age column must still
    # be found when it does not come first.
    table = """\
| Role | Average RSSI | Age | Last RSSI | Extended MAC |
+------+---------------+-----+-----------+------------------+
| R | -70 | 12 | -71 | aabbccddeeff0011 |
Done
"""
    rows = feed_tool.parse_neighbor_table_output(table)
    assert len(rows) == 1
    assert rows[0]["Age"] == 12
    assert rows[0]["AverageRssi"] == -70.0


def test_missing_age_stays_missing_instead_of_becoming_zero():
    # A "-" age cell means unknown; exporting 0 would claim a fresh link.
    table = """\
| Role | Age | Avg RSSI | Extended MAC |
+------+-----+----------+------------------+
| R | - | -70 | aabbccddeeff0011 |
Done
"""
    rows = feed_tool.parse_neighbor_table_output(table)
    assert len(rows) == 1
    assert rows[0]["Age"] is None


def test_router_table_output_without_metrics_is_empty():
    assert feed_tool.parse_router_table_output("no table here") == {}
    # A neighbor table has no LQ/path-cost columns, so it yields no metrics.
    assert feed_tool.parse_router_table_output(_TABLE) == {}


def test_feed_payload_feeds_threadsense_parser():
    rows = feed_tool.parse_neighbor_table_output(_TABLE)
    payload = feed_tool.build_feed_payload(rows, "otbr-1")
    samples = parse_feed_payload(payload)
    assert len(samples) == 2
    assert all(s.link_id.startswith("otbr-1:") for s in samples)
    assert all(s.rssi_dbm is not None for s in samples)
    assert all(s.source_id == "thread_neighbor_feed" for s in samples)


# --- HTTP hardening: auth, caching, generic errors ---


def _serve(handler):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def _get(port, path="/feed.json", headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("GET", path, headers=headers or {})
        response = conn.getresponse()
        return response.status, response.read()
    finally:
        conn.close()


def test_http_requires_bearer_token_when_configured():
    handler = feed_tool._make_handler(lambda: {"ok": True}, token="s3cret")
    server = _serve(handler)
    try:
        port = server.server_address[1]
        assert _get(port)[0] == 401
        assert _get(port, headers={"Authorization": "Bearer wrong"})[0] == 401
        assert _get(port, headers={"Authorization": "Basic s3cret"})[0] == 401
        status, body = _get(port, headers={"Authorization": "Bearer s3cret"})
        assert status == 200
        assert json.loads(body) == {"ok": True}
    finally:
        server.shutdown()
        server.server_close()


def test_http_is_open_without_token():
    handler = feed_tool._make_handler(lambda: {"ok": True}, token=None)
    server = _serve(handler)
    try:
        status, _ = _get(server.server_address[1])
        assert status == 200
    finally:
        server.shutdown()
        server.server_close()


def test_http_error_body_does_not_leak_collector_details():
    def boom():
        raise RuntimeError("docker exec otbr-posix ot-ctl failed: /secret/path")

    handler = feed_tool._make_handler(boom, token=None)
    server = _serve(handler)
    try:
        status, body = _get(server.server_address[1])
        assert status == 503
        assert json.loads(body) == {"error": "neighbor table unavailable"}
        assert b"secret" not in body and b"ot-ctl" not in body
    finally:
        server.shutdown()
        server.server_close()


def test_payload_cache_serves_within_ttl_and_recovers(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(feed_tool.time, "monotonic", lambda: clock[0])
    calls = []

    def factory():
        calls.append(1)
        return {"n": len(calls)}

    cache = feed_tool._PayloadCache(factory, ttl_seconds=5.0)
    assert cache.get() == {"n": 1}
    clock[0] += 4.9
    assert cache.get() == {"n": 1}
    assert len(calls) == 1
    clock[0] += 0.2  # past the TTL
    assert cache.get() == {"n": 2}
    assert len(calls) == 2


def test_payload_cache_caches_failures_for_the_ttl(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(feed_tool.time, "monotonic", lambda: clock[0])
    calls = []

    def boom():
        calls.append(1)
        raise RuntimeError("ot-ctl missing")

    cache = feed_tool._PayloadCache(boom, ttl_seconds=5.0)
    with pytest.raises(RuntimeError):
        cache.get()
    clock[0] += 1.0
    with pytest.raises(RuntimeError):
        cache.get()
    assert len(calls) == 1  # the failure is cached, not retried per request
    clock[0] += 5.0
    with pytest.raises(RuntimeError):
        cache.get()
    assert len(calls) == 2


def test_payload_cache_disabled_with_zero_ttl(monkeypatch):
    monkeypatch.setattr(feed_tool.time, "monotonic", lambda: 42.0)
    calls = []
    cache = feed_tool._PayloadCache(lambda: calls.append(1) or {"n": len(calls)},
                                    ttl_seconds=0)
    cache.get()
    cache.get()
    assert len(calls) == 2


def test_bearer_token_parsing():
    assert feed_tool._bearer_token("Bearer abc") == "abc"
    assert feed_tool._bearer_token("bearer  abc  ") == "abc"
    assert feed_tool._bearer_token("Basic abc") is None
    assert feed_tool._bearer_token("Bearer") is None
    assert feed_tool._bearer_token(None) is None
