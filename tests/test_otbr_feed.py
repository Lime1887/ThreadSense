"""Tests for the OTBR neighbor-table feed exporter (tools/otbr_neighbor_feed.py)."""
import importlib.util
import json
from pathlib import Path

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
