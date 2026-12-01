from datetime import datetime, timezone

from collectors.thread_diagnostics import diagnostic_capability_summary, parse_neighbor_table


def test_parser_keeps_real_diagnostic_fields_and_pseudonymizes_neighbor():
    rows = [{
        "ExtAddress": "0011223344556677",
        "AverageRssi": -70,
        "LastRssi": -64,
        "LQI": 180,
        "Age": 4,
        "FrameErrorRate": 0.02,
        "LinkFrameCounter": 50,
    }]
    samples = parse_neighbor_table("observer", rows,
                                   timestamp=datetime(2025, 1, 1, tzinfo=timezone.utc))
    assert len(samples) == 1
    sample = samples[0]
    assert sample.rssi_dbm == -64
    assert sample.lqi == 180
    assert sample.link_id.startswith("observer:")
    assert "0011223344556677" not in sample.link_id
    assert sample.metadata["average_rssi_dbm"] == -70
    assert "stale" not in sample.quality_flags


def test_parser_skips_rows_without_actual_signal_and_marks_old_data_stale():
    rows = [
        {"ExtAddress": "no-signal"},
        {"ExtAddress": "old", "AverageRssi": -80, "Age": 121},
    ]
    samples = parse_neighbor_table("observer", rows,
                                   timestamp=datetime(2025, 1, 1, tzinfo=timezone.utc))
    assert len(samples) == 1
    assert samples[0].rssi_dbm == -80
    assert "stale" in samples[0].quality_flags


def test_parser_treats_out_of_range_values_as_missing_not_errors():
    rows = [
        {"ExtAddress": "a", "LastRssi": 127, "AverageRssi": -70, "LQI": 300},
        {"ExtAddress": "b", "LastRssi": "-60", "LQI": "180"},
    ]
    samples = parse_neighbor_table("observer", rows,
                                   timestamp=datetime(2025, 1, 1, tzinfo=timezone.utc))
    assert len(samples) == 2
    assert samples[0].rssi_dbm == -70   # invalid LastRssi fell back to AverageRssi
    assert samples[0].lqi is None       # LQI 300 is not a valid measurement
    assert samples[1].rssi_dbm == -60 and samples[1].lqi == 180


def test_parser_treats_zero_rssi_as_missing_sentinel():
    # 0.0 dBm is a firmware "no measurement" sentinel, not a real RSSI: it
    # must fall back to AverageRssi instead of fabricating a saturated
    # deviation, and a row carrying only the sentinel is dropped entirely.
    rows = [
        {"ExtAddress": "a", "LastRssi": 0, "AverageRssi": -55, "Age": 0},
        {"ExtAddress": "b", "LastRssi": 0, "Age": 0},
        {"ExtAddress": "c", "AverageRssi": 0, "LQI": 120, "Age": 0},
    ]
    samples = parse_neighbor_table("observer", rows,
                                   timestamp=datetime(2025, 1, 1, tzinfo=timezone.utc))
    assert len(samples) == 2
    assert samples[0].rssi_dbm == -55
    assert samples[0].metadata["last_rssi_dbm"] is None
    assert "rssi_sentinel_dropped" in samples[0].quality_flags
    # AverageRssi 0.0 is dropped too; the row survives on its LQI value.
    assert samples[1].rssi_dbm is None and samples[1].lqi == 120
    assert "rssi_sentinel_dropped" in samples[1].quality_flags


def test_coverage_summary_does_not_claim_sensing_readiness_from_counts():
    summary = diagnostic_capability_summary([
        {"NeighborTable": [{"ExtAddress": "a", "LastRssi": -60},
                           {"ExtAddress": "b", "AverageRssi": -70}]},
        {"NeighborTable": [{"ExtAddress": "c", "LQI": 100}]},
    ])
    assert summary == {
        "nodes_with_neighbor_diagnostics": 2,
        "measured_direct_links": 2,
        "has_any_measured_diagnostics": True,
    }
