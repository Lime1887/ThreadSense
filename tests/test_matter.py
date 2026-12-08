"""Matter Thread Network Diagnostics collector. All neighbor data is synthetic."""
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from homeassistant.core import HomeAssistant

from custom_components.threadsense.collectors.matter import (
    NEIGHBOR_TABLE_PATH, REFRESH_PATHS, ROUTE_TABLE_PATH, MatterNeighborReader,
    MatterNodeSnapshot, cluster_attribute_path, neighbor_rows)
from custom_components.threadsense.coordinator import (
    CAPTURE_MAX_SECONDS, CAPTURE_MIN_SECONDS, ThreadSenseCoordinator)

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _row(ext=0x1122334455667788, last=-62, avg=-63, lqi=3, age=4, link_fc=100, mle_fc=10):
    # Raw Matter Server cache form: struct fields keyed by tag as strings.
    return {"0": ext, "1": age, "2": 0x1800, "3": link_fc, "4": mle_fc, "5": lqi,
            "6": avg, "7": last, "8": 0, "9": 0, "10": True, "11": True, "12": True, "13": False}


def test_neighbor_rows_maps_tags_and_sdk_names():
    rows = neighbor_rows([_row(), {"extAddress": 7, "lastRssi": -70, "lqi": 2},
                          {0: 9, 7: -71}])
    assert rows is not None and len(rows) == 3
    first = rows[0]
    # ExtAddress is normalized to the canonical 16-hex form before use.
    assert first.ext_address == "1122334455667788"
    assert first.rssi_last_dbm == -62 and first.rssi_avg_dbm == -63
    assert first.lqi == 3 and first.age_seconds == 4
    # Full NeighborTableStruct coverage: error rates, RLOC16 and device flags.
    assert first.rloc16 == 0x1800
    assert first.frame_error_rate == 0 and first.message_error_rate == 0
    assert first.rx_on_when_idle is True and first.is_child is False
    assert first.link_frame_counter == 100 and first.mle_frame_counter == 10
    assert rows[1].ext_address == "0000000000000007"
    assert rows[1].rssi_last_dbm == -70 and rows[1].lqi == 2
    assert rows[2].ext_address == "0000000000000009"
    assert rows[2].rssi_last_dbm == -71


def test_route_table_is_counted_for_coverage_but_never_sampled():
    # RouteTableStruct (pathCost, LQIIn/LQIOut, nextHop) describes forwarding
    # state, not a direct link measurement: it feeds diagnostics counters
    # only and must not enrich or fabricate neighbor rows.
    from custom_components.threadsense.collectors.matter import route_row_count

    assert route_row_count([{"0": 1}, {"0": 2}]) == 2
    assert route_row_count(None) == 0
    rows = neighbor_rows([_row()])
    assert rows is not None and rows[0].rloc16 == 0x1800


def test_neighbor_rows_absent_attribute_is_none_and_invalid_rssi_is_missing():
    assert neighbor_rows(None) is None
    assert neighbor_rows({"not": "a list"}) is None
    assert neighbor_rows([]) == []
    rows = neighbor_rows([_row(last=127, avg=None)])  # OpenThread "invalid RSSI"
    assert rows is not None
    # OT_RADIO_RSSI_INVALID (127) is an explicit sentinel, not a measurement.
    assert rows[0].rssi_last_dbm is None and rows[0].rssi_avg_dbm is None
    assert rows[0].rssi_sentinel_dropped is True


def test_out_of_range_lqi_is_missing_and_does_not_abort_other_nodes():
    reader = MatterNeighborReader()
    result = reader.poll([MatterNodeSnapshot(1, True, [_row(lqi=300, last=None, avg=None)]),
                          MatterNodeSnapshot(2, True, [_row(lqi=-1)]),
                          MatterNodeSnapshot(3, True, [_row(ext=5)])], now=T0)
    # Node 1's only measurement was invalid, node 2 keeps its RSSI without LQI.
    assert {s.link_id.split(":")[0] for s in result.samples} == {"matter-2", "matter-3"}
    assert all(s.lqi is None for s in result.samples if s.link_id.startswith("matter-2"))


def test_duplicate_neighbor_rows_count_once_per_poll():
    reader = MatterNeighborReader()
    node = MatterNodeSnapshot(5, True, [_row(last=-60), _row(last=-70)])
    assert len(reader.poll([node], now=T0).samples) == 1
    # The duplicated row is deduplicated, but the surviving link is still a
    # measurement on the next poll — just an unchanged one.
    again = reader.poll([node], now=T0 + timedelta(seconds=5))
    assert len(again.samples) == 1
    assert again.changed_links == 0 and again.unchanged_links == 1


def test_reader_emits_a_sample_per_observed_row_every_poll():
    """Unchanged rows are valid measurements (e.g. an empty room stays quiet).

    Value *changes* are still counted separately for freshness diagnostics.
    """
    reader = MatterNeighborReader()
    node = MatterNodeSnapshot(5, True, [_row()])

    first = reader.poll([node], now=T0)
    assert len(first.samples) == 1
    assert first.samples[0].link_id.startswith("matter-5:")
    assert first.samples[0].rssi_dbm == -62
    assert first.changed_links == 1

    same = reader.poll([node], now=T0 + timedelta(seconds=5))
    assert len(same.samples) == 1
    assert same.changed_links == 0 and same.unchanged_links == 1
    assert same.observed_link_ids == {first.samples[0].link_id}

    changed = reader.poll([MatterNodeSnapshot(5, True, [_row(last=-68, link_fc=140)])],
                          now=T0 + timedelta(seconds=10))
    assert [s.rssi_dbm for s in changed.samples] == [-68]
    assert changed.changed_links == 1


def test_reader_observed_links_follow_row_presence_not_value_changes():
    reader = MatterNeighborReader()
    node = MatterNodeSnapshot(5, True, [_row()])
    reader.poll([node], now=T0)
    # An unchanged table polled successfully stays observed indefinitely.
    for step in (30, 300, 30000):
        result = reader.poll([node], now=T0 + timedelta(seconds=step))
        assert result.observed_link_ids, step
        assert result.samples
    # A node that goes offline or loses its table stops contributing links.
    assert not reader.poll([MatterNodeSnapshot(5, False, [_row()])],
                           now=T0 + timedelta(seconds=30001)).observed_link_ids
    assert not reader.poll([MatterNodeSnapshot(5, True, None)],
                           now=T0 + timedelta(seconds=30002)).observed_link_ids


def test_reader_route_table_counts_coverage_without_touching_links():
    # RouteTable is forwarding state, not a link measurement: it is counted
    # for diagnostics coverage but never enriches neighbor samples.
    reader = MatterNeighborReader()
    route = {"0": 0x1122334455667788, "1": 0x1800, "2": 3, "3": 1,
             "4": 2, "5": 200, "6": 180, "7": 9, "8": True}
    node = MatterNodeSnapshot(5, True, [_row()], route_table=[route])
    result = reader.poll([node], now=T0)
    assert result.nodes_with_route_table == 1 and result.routes_seen == 1
    meta = result.samples[0].metadata
    assert "path_cost" not in meta
    assert "link_quality_in" not in meta and "link_quality_out" not in meta
    # A route-table change alone must not count as a link measurement change.
    route["4"] = 5
    changed = reader.poll([node], now=T0 + timedelta(seconds=5))
    assert changed.changed_links == 0 and changed.unchanged_links == 1


def test_reader_skips_unavailable_nodes_and_counts_capability():
    reader = MatterNeighborReader()
    result = reader.poll([MatterNodeSnapshot(1, False, [_row()]),
                          MatterNodeSnapshot(2, True, None),
                          MatterNodeSnapshot(3, True, [_row(ext=1), _row(ext=2)])], now=T0)
    assert (result.nodes_seen, result.nodes_available, result.nodes_with_neighbor_table) == (3, 2, 1)
    assert {s.link_id.split(":")[0] for s in result.samples} == {"matter-3"}
    assert len(result.samples) == 2


async def test_config_flow_rejects_matter_source_without_matter_integration():
    from custom_components.threadsense.config_flow import ThreadSenseConfigFlow

    flow = ThreadSenseConfigFlow()
    flow.hass = SimpleNamespace(config_entries=SimpleNamespace(async_loaded_entries=lambda _d: []))
    result = await flow.async_step_user({"name": "ThreadSense", "source": "matter_thread_diagnostics"})
    assert result["errors"] == {"base": "matter_not_loaded"}


# -- coordinator ------------------------------------------------------------


class _FakeMatterClient:
    def __init__(self):
        self.tables = {}
        self.extra_attributes = {}
        self.endpoints = {}
        # ``tick`` simulates a live mesh: every get_nodes call advances each
        # row's linkFrameCounter, so polls observe newly received frames.
        # Without it the counter stays constant and LinkProcessor reports
        # ``no_new_frame`` — correct for a genuinely quiet link.
        self.tick = False
        self._fc = {}

    def get_nodes(self):
        nodes = []
        for node_id, table in self.tables.items():
            if self.tick and isinstance(table, list):
                for pos, row in enumerate(table):
                    if isinstance(row, dict) and "3" in row:
                        key = (node_id, pos, row.get("0"))
                        self._fc[key] = self._fc.get(key, 100) + 1
                        row["3"] = self._fc[key]
            nodes.append(SimpleNamespace(node_id=node_id, available=True,
                                         endpoints=self.endpoints.get(node_id, {}),
                                         node_data=SimpleNamespace(attributes={
                                             **({NEIGHBOR_TABLE_PATH: table}
                                                if table is not None else {}),
                                             **self.extra_attributes})))
        return nodes


def _matter_coordinator(hass, client, **data):
    entry = SimpleNamespace(entry_id="entry1", title="ThreadSense",
                            data={"source": "matter_thread_diagnostics", "link_rooms": "matter-5 = kitchen",
                                  "scan_interval": 5, "occupied_threshold": 0.55, **data},
                            options={}, async_on_unload=lambda _cb: None)
    coordinator = ThreadSenseCoordinator(hass, entry)
    coordinator._models_loaded = True
    coordinator._matter_client = lambda: client
    return coordinator


async def test_matter_source_unavailable_without_matter_integration(tmp_path):
    coordinator = _matter_coordinator(HomeAssistant(str(tmp_path)), None)
    data = await coordinator._async_update_data()
    assert data["status"] == "source_unavailable"
    assert data["source"] == "matter_thread_diagnostics"
    assert data["rooms"] == {}


async def test_matter_source_without_neighbor_tables_is_insufficient(tmp_path):
    client = _FakeMatterClient()
    client.tables = {5: None, 6: None}
    data = await _matter_coordinator(HomeAssistant(str(tmp_path)), client)._async_update_data()
    assert data["status"] == "insufficient_thread_diagnostics"
    assert data["nodes_with_neighbor_table"] == 0


async def test_matter_source_maps_observer_to_room_and_counts_unchanged_polls(tmp_path):
    client = _FakeMatterClient()
    client.tables = {5: [_row()]}
    # A live mesh keeps advancing linkFrameCounter, so every poll carries
    # newly received frames; a truly unchanged table would report
    # ``no_new_frame`` and produce no feature (covered by reader tests).
    client.tick = True
    coordinator = _matter_coordinator(HomeAssistant(str(tmp_path)), client, auto_baseline=True)

    # Link features need a learned baseline first; once eligible, the
    # auto-baseline path opens an empty capture for the room.
    data = await coordinator._async_update_data()
    for _ in range(7):
        data = await coordinator._async_update_data()
    assert data["status"] == "measured"
    link = next(iter(data["links"]))
    assert data["link_rooms"][link] == "kitchen"
    model = coordinator.room_models["kitchen"]
    assert model.state == "capturing"
    assert model._capture_remaining == model.min_baseline - len(model._capture_buffer)

    # Polls with fresh frames keep feeding the capture.
    held = await coordinator._async_update_data()
    for _ in range(4):
        held = await coordinator._async_update_data()
    assert held["status"] == "measured"
    assert link in held["links"]
    assert model._ineligible_streak == 0

    # A changed row still counts as a new measurement.
    before = len(model._capture_buffer)
    client.tables = {5: [_row(last=-62, link_fc=150)]}
    await coordinator._async_update_data()
    assert len(model._capture_buffer) == before + 1


def _observer(observer, area_id):
    return {"observer": observer, "area_id": area_id}


async def test_matter_source_maps_links_via_observer_device_area(tmp_path):
    client = _FakeMatterClient()
    client.tables = {5: [_row()]}
    coordinator = _matter_coordinator(HomeAssistant(str(tmp_path)), client,
                                    link_rooms="", room_areas=["kitchen"])
    coordinator._matter_observers = lambda *a, **k: [
        _observer("matter-5", "kitchen"), _observer("matter-9", "unselected_room")]

    data = await coordinator._async_update_data()

    link = next(iter(data["links"]))
    assert link.startswith("matter-5:")
    assert data["link_rooms"][link] == "kitchen"


async def test_matter_source_observer_without_selected_area_is_unassigned(tmp_path):
    client = _FakeMatterClient()
    client.tables = {5: [_row()]}
    coordinator = _matter_coordinator(HomeAssistant(str(tmp_path)), client,
                                    link_rooms="", room_areas=["kitchen"])
    coordinator._matter_observers = lambda *a, **k: [_observer("matter-5", None)]

    data = await coordinator._async_update_data()

    link = next(iter(data["links"]))
    assert data["link_rooms"][link] == "unassigned"


async def test_area_change_recomputes_rooms_without_new_neighbor_rows(tmp_path):
    # The cached neighbor table keeps reporting the same rows — only the
    # frame counters advance (tick) — so no new *row* arrives, but a device
    # moving HA area must still re-aggregate the links immediately.
    client = _FakeMatterClient()
    client.tick = True
    coordinator = _matter_coordinator(HomeAssistant(str(tmp_path)), client,
                                    link_rooms="", room_areas=["kitchen", "office"])
    observers = [_observer("matter-5", "kitchen")]
    coordinator._matter_observers = lambda *a, **k: observers

    client.tables = {5: [_row(last=-62, link_fc=100)]}
    # Enough fresh polls for the link baseline to learn before asserting.
    data = await coordinator._async_update_data()
    for _ in range(7):
        data = await coordinator._async_update_data()
    link = next(iter(data["links"]))
    assert data["link_rooms"][link] == "kitchen"
    assert data["rooms"]["kitchen"].link_count == 1

    observers[0]["area_id"] = "office"
    held = await coordinator._async_update_data()
    assert held["link_rooms"][link] == "office"
    assert held["rooms"]["office"].link_count == 1
    assert held["rooms"]["kitchen"].link_count == 0


async def test_matter_table_refresh_pulls_fresh_values_on_demand(tmp_path):
    # HA's attribute cache is passive for this cluster; refresh_attribute is
    # the bounded on-demand read that keeps the snapshot live.
    client = _FakeMatterClient()
    client.tables = {5: [_row(last=-62, link_fc=100)]}
    calls = []

    updates = iter([_row(last=-63, link_fc=200), _row(last=-64, link_fc=300)])

    async def refresh(node_id, path):
        # One command carries every refresh path; the client accepts a list.
        calls.append((node_id, tuple(path) if isinstance(path, list) else path))
        # The real client mutates the cached node in place; emulate that so
        # nodes fetched earlier in the same poll see the fresh table. Only
        # the neighbor table carries link measurements.
        if NEIGHBOR_TABLE_PATH in (path if isinstance(path, list) else [path]):
            client.tables[node_id][0].update(next(updates))

    client.refresh_attribute = refresh
    coordinator = _matter_coordinator(HomeAssistant(str(tmp_path)), client)

    first = await coordinator._async_update_data()
    # All refresh paths are read in a single command per node per interval.
    assert calls == [(5, tuple(REFRESH_PATHS))]
    assert first["table_refreshes"] == len(REFRESH_PATHS)
    assert first["nodes_refreshed"] == 1

    # Within the per-node interval the node is not refreshed again; the
    # unchanged table still counts as a measurement, not a stale link.
    second = await coordinator._async_update_data()
    assert calls == [(5, tuple(REFRESH_PATHS))]
    assert second["status"] == "measured"
    assert second["diagnostic"].startswith("0 changed")

    # Once due again, the refresh delivers a new measurement.
    coordinator._matter_refresh_at.clear()
    third = await coordinator._async_update_data()
    assert len(calls) == 2
    assert "1 changed" in third["diagnostic"]


async def test_matter_table_refresh_failures_do_not_break_the_poll(tmp_path):
    client = _FakeMatterClient()
    client.tables = {5: [_row()]}

    async def boom(node_id, path):
        raise RuntimeError("device unreachable")

    client.refresh_attribute = boom
    data = await _matter_coordinator(HomeAssistant(str(tmp_path)), client)._async_update_data()
    assert data["status"] == "measured"
    # One failed read per refreshed attribute; the poll itself still succeeds.
    assert data["table_refresh_failures"] == len(REFRESH_PATHS)


async def test_matter_table_refresh_skipped_on_old_server_schema(tmp_path):
    client = _FakeMatterClient()
    client.tables = {5: [_row()]}
    client.server_info = SimpleNamespace(schema_version=8)
    calls = []

    async def refresh(node_id, path):
        calls.append(node_id)

    client.refresh_attribute = refresh
    data = await _matter_coordinator(HomeAssistant(str(tmp_path)), client)._async_update_data()
    assert data["status"] == "measured"
    assert calls == []
    assert data["table_refreshes"] == 0


async def test_explicit_link_mapping_wins_over_device_area(tmp_path):
    client = _FakeMatterClient()
    client.tables = {5: [_row()]}
    coordinator = _matter_coordinator(HomeAssistant(str(tmp_path)), client,
                                    link_rooms="matter-5 = office", room_areas=["kitchen"])
    coordinator._matter_observers = lambda *a, **k: [_observer("matter-5", "kitchen")]

    data = await coordinator._async_update_data()

    link = next(iter(data["links"]))
    assert data["link_rooms"][link] == "office"


async def test_matter_observers_tolerate_nodes_without_endpoints(tmp_path, monkeypatch):
    # Regression: a node whose device lookup fails must not crash the poll.
    import sys
    import types

    # The real helpers module needs matter_server, absent in the test venv.
    monkeypatch.setitem(sys.modules, "homeassistant.components.matter",
                        types.ModuleType("homeassistant.components.matter"))
    monkeypatch.setitem(sys.modules, "homeassistant.components.matter.helpers",
                        types.SimpleNamespace(get_device_id=lambda *a: 1))

    client = _FakeMatterClient()
    client.tables = {5: None}
    client.server_info = object()
    coordinator = _matter_coordinator(HomeAssistant(str(tmp_path)), client)

    observers = coordinator._matter_observers()

    assert [o["observer"] for o in observers] == ["matter-5"]
    assert observers[0]["area_id"] is None


async def test_matter_observers_use_scoped_identifier_lookup(tmp_path, monkeypatch):
    # HA >= 2026 registries resolve identifiers per config entry via
    # async_get_device_by_identifier(identifier, config_entry_id).
    import sys
    import types

    monkeypatch.setitem(sys.modules, "homeassistant.components.matter",
                        types.ModuleType("homeassistant.components.matter"))
    monkeypatch.setitem(sys.modules, "homeassistant.components.matter.helpers",
                        types.SimpleNamespace(get_device_id=lambda *a: 1))

    from homeassistant.helpers import area_registry as ar
    from homeassistant.helpers import device_registry as dr

    calls = []
    device = SimpleNamespace(name_by_user="Hue bulb", name="Hue bulb", area_id="kitchen")
    devices = SimpleNamespace(
        async_get_device_by_identifier=lambda ident, ce: calls.append((ident, ce)) or device)
    areas = SimpleNamespace(async_get_area=lambda _aid: SimpleNamespace(name="Kitchen"))
    monkeypatch.setattr(dr, "async_get", lambda _hass: devices)
    monkeypatch.setattr(ar, "async_get", lambda _hass: areas)

    hass = HomeAssistant(str(tmp_path))
    hass.config_entries = SimpleNamespace(
        async_loaded_entries=lambda _domain: [SimpleNamespace(entry_id="matter-entry")])
    client = _FakeMatterClient()
    client.tables = {5: [_row()]}
    client.server_info = object()
    get_nodes = client.get_nodes
    client.get_nodes = lambda: [
        SimpleNamespace(**{**vars(node), "endpoints": [object()]}) for node in get_nodes()]
    coordinator = _matter_coordinator(hass, client)

    observers = coordinator._matter_observers()

    assert calls == [(("matter", "deviceid_1"), "matter-entry")]
    assert observers[0]["device"] == "Hue bulb"
    assert observers[0]["area"] == "Kitchen"
    assert observers[0]["area_id"] == "kitchen"


async def test_matter_source_reads_route_table_and_network_attributes(tmp_path):
    from custom_components.threadsense.collectors.matter import (
        ROUTE_TABLE_PATH, cluster_attribute_path)

    client = _FakeMatterClient()
    client.tables = {5: [_row()]}
    client.extra_attributes = {
        ROUTE_TABLE_PATH: [{"0": 0x1122334455667788, "1": 0x1800, "2": 3, "3": 1,
                            "4": 2, "5": 200, "6": 180, "7": 9, "8": True}],
        cluster_attribute_path(0x0000): 11,    # Channel
        cluster_attribute_path(0x0001): 4,     # RoutingRole
        cluster_attribute_path(0x0002): "ThreadSenseTest",
    }
    coordinator = _matter_coordinator(HomeAssistant(str(tmp_path)), client)

    data = await coordinator._async_update_data()

    assert data["status"] == "measured"
    assert data["nodes_with_route_table"] == 1 and data["routes_seen"] == 1
    assert data["network"]["channel"] == 11
    assert data["network"]["network_name"] == "ThreadSenseTest"
    # Route metrics are forwarding state, not link measurements: they are
    # counted for coverage but never merged into sample metadata.
    meta = data["sample"].metadata
    assert "path_cost" not in meta
    assert "link_quality_in" not in meta and "link_quality_out" not in meta
    # Full NeighborTableStruct fields reach the sample metadata.
    assert meta["message_error_rate"] == 0
    assert meta["rloc16"] == 0x1800
    assert meta["rx_on_when_idle"] is True and meta["is_child"] is False


async def test_diagnostics_export_includes_signal_values(tmp_path):
    client = _FakeMatterClient()
    client.tables = {5: [_row()]}
    coordinator = _matter_coordinator(HomeAssistant(str(tmp_path)), client)
    await coordinator._async_update_data()

    diag = await coordinator.async_get_config_entry_diagnostics()

    assert diag["signal_values_included"] is True
    signals = diag["link_signals"]
    assert signals, "expected per-link signal metrics in diagnostics"
    entry = next(iter(signals.values()))
    assert entry["last_rssi_dbm"] == -62 and entry["average_rssi_dbm"] == -63
    assert entry["lqi"] == 3 and entry["last_poll_ok"] is True
    assert "seconds_since_change" in entry and "seconds_since_seen" in entry
    assert diag["matter"]["link_freshness"]
    assert diag["context"] == {}


async def test_link_counter_deltas_exported_in_diagnostics(tmp_path):
    # Frame/MLE counter deltas are diagnostics-only liveness signals; a
    # counter reset reports None rather than a fabricated negative delta.
    client = _FakeMatterClient()
    client.tables = {5: [_row(link_fc=100, mle_fc=10)]}
    coordinator = _matter_coordinator(HomeAssistant(str(tmp_path)), client)
    await coordinator._async_update_data()

    client.tables = {5: [_row(link_fc=160, mle_fc=25)]}
    await coordinator._async_update_data()
    diag = await coordinator.async_get_config_entry_diagnostics()
    entry = next(iter(diag["link_signals"].values()))
    assert entry["link_frame_counter_delta"] == 60
    assert entry["mle_frame_counter_delta"] == 15

    client.tables = {5: [_row(link_fc=5, mle_fc=30)]}  # counter reset
    await coordinator._async_update_data()
    diag = await coordinator.async_get_config_entry_diagnostics()
    entry = next(iter(diag["link_signals"].values()))
    assert entry["link_frame_counter_delta"] is None
    assert entry["mle_frame_counter_delta"] == 5


async def test_failed_poll_preserves_link_room_mapping(tmp_path):
    client = _FakeMatterClient()
    client.tables = {5: [_row()]}
    coordinator = _matter_coordinator(HomeAssistant(str(tmp_path)), client)

    measured = await coordinator._async_update_data()
    assert measured["status"] == "measured"
    link_rooms = measured["link_rooms"]
    assert link_rooms

    # The node's table disappears: the poll degrades, but the last resolved
    # mapping must survive instead of resetting to {}.
    client.tables = {5: None}
    degraded = await coordinator._async_update_data()
    assert degraded["status"] == "insufficient_thread_diagnostics"
    assert degraded["link_rooms"] == link_rooms
    assert degraded["link_room_mapping" if "link_room_mapping" in degraded else "link_rooms"] == link_rooms


async def test_single_node_refresh_failure_keeps_mapping_and_capture(tmp_path):
    client = _FakeMatterClient()
    client.tables = {5: [_row()], 6: [_row(ext=0xAABBCCDDEEFF0011)]}
    calls = []

    async def flaky(node_id, path):
        calls.append((node_id, path))
        if node_id == 6:
            raise RuntimeError("node unreachable")

    client.refresh_attribute = flaky
    coordinator = _matter_coordinator(HomeAssistant(str(tmp_path)), client,
                                    link_rooms="", room_areas=["kitchen"],
                                    auto_baseline=True)
    coordinator._matter_observers = lambda *a, **k: [_observer("matter-5", "kitchen")]

    data = await coordinator._async_update_data()

    assert data["status"] == "measured"
    assert data["table_refresh_failures"] == len(REFRESH_PATHS)  # all reads of node 6 failed
    assert data["link_rooms"]
    model = coordinator.room_models.get("kitchen")
    assert model is not None


async def test_room_link_stats_and_model_progress_are_exported(tmp_path):
    client = _FakeMatterClient()
    client.tables = {5: [_row()]}
    coordinator = _matter_coordinator(HomeAssistant(str(tmp_path)), client)

    data = await coordinator._async_update_data()
    await coordinator._async_update_data()

    stats = data["room_links"]
    assert stats["kitchen"]["links"] == 1
    assert stats["kitchen"]["stale_links"] == 0
    assert stats["kitchen"]["median_seconds_since_change"] is not None

    diag = await coordinator.async_get_config_entry_diagnostics()
    assert diag["room_links"]["kitchen"]["links"] == 1
    model = diag["room_models"]["kitchen"]
    assert model["min_baseline"] > 0
    assert "capture_remaining" in model and "stale_links" in model


# -- node identity & extra diagnostics --------------------------------------


def test_mac_ext_candidates_covers_mac48_eui64_and_garbage():
    from custom_components.threadsense.coordinator import _mac_ext_candidates

    mac48 = _mac_ext_candidates("AA:BB:CC:DD:EE:FF")
    assert len(mac48) == 2  # EUI-64 with and without U/L bit flip
    eui = bytes.fromhex("aabbcc") + b"\xff\xfe" + bytes.fromhex("ddeeff")
    assert int.from_bytes(eui, "big") in mac48
    assert _mac_ext_candidates("1122334455667788") == [0x1122334455667788]
    assert _mac_ext_candidates(None) == []
    assert _mac_ext_candidates("not-an-address") == []


async def test_node_identity_resolves_link_target_room_and_scope(tmp_path):
    # node_diagnostics() gives each node's MAC; matched against a neighbor
    # row's ExtAddress it reveals which node — and thus which room — a link
    # actually points at, enabling intra/inter-room classification.
    client = _FakeMatterClient()
    client.tables = {5: [_row()], 9: [_row(ext=0xAABBCCDDEEFF0011)]}

    async def node_diagnostics(node_id):
        # Node 9's MAC matches node 5's neighbor ExtAddress -> the link
        # points at matter-9, which sits in "office".
        macs = {5: "0000000000000002", 9: "1122334455667788"}
        return SimpleNamespace(network_type=SimpleNamespace(value="thread"),
                               mac_address=macs[node_id], ip_adresses=["fd00::1"])

    client.node_diagnostics = node_diagnostics
    coordinator = _matter_coordinator(HomeAssistant(str(tmp_path)), client,
                                      link_rooms="", room_areas=["kitchen", "office"])
    coordinator._matter_observers = lambda *a, **k: [
        _observer("matter-5", "kitchen"), _observer("matter-9", "office")]

    data = await coordinator._async_update_data()

    link = next(iter(data["links"]))
    assert link.startswith("matter-5:")
    diag = await coordinator.async_get_config_entry_diagnostics()
    signal = diag["link_signals"][link]
    assert signal["target_node"] == "matter-9"
    assert signal["target_room"] == "office"
    assert signal["link_scope"] == "inter_room"
    assert diag["room_links"]["kitchen"]["inter_room_links"] == 1


async def test_inter_room_link_weakly_evidences_target_room(tmp_path):
    # The RF path of an inter-room link crosses both endpoint rooms, so the
    # link also contributes to the target room's aggregate — this is what
    # gives rooms without any intra-room links (e.g. a hallway) signal.
    client = _FakeMatterClient()
    client.tables = {5: [_row()], 9: [_row(ext=0xAABBCCDDEEFF0011)]}
    # Fresh frames every poll so both links finish baseline learning.
    client.tick = True

    async def node_diagnostics(node_id):
        macs = {5: "0000000000000002", 9: "1122334455667788"}
        return SimpleNamespace(network_type=SimpleNamespace(value="thread"),
                               mac_address=macs[node_id], ip_adresses=["fd00::1"])

    client.node_diagnostics = node_diagnostics
    coordinator = _matter_coordinator(HomeAssistant(str(tmp_path)), client,
                                      link_rooms="", room_areas=["kitchen", "office"])
    coordinator._matter_observers = lambda *a, **k: [
        _observer("matter-5", "kitchen"), _observer("matter-9", "office")]

    data = None
    for _ in range(8):
        data = await coordinator._async_update_data()
    assert data is not None

    link = next(iter(data["links"]))
    assert link.startswith("matter-5:")
    diag = await coordinator.async_get_config_entry_diagnostics()
    assert diag["link_signals"][link]["link_scope"] == "inter_room"
    # Primary room keeps the link; the target room picks it up as a weaker
    # secondary contribution on top of its own observer links.
    assert data["rooms"]["kitchen"].link_count == 1
    office_links = [lid for lid, room in data["link_rooms"].items() if room == "office"]
    assert data["rooms"]["office"].link_count == len(office_links) + 1


async def test_room_without_intra_room_links_is_flagged(tmp_path):
    # flur/badezimmer-style rooms: every assigned link crosses a boundary or
    # is unresolved, so the score can only ever be boundary evidence. The
    # evidence flags this instead of implying intra-room coverage.
    client = _FakeMatterClient()
    client.tables = {5: [_row()], 9: [_row(ext=0xAABBCCDDEEFF0011)]}

    async def node_diagnostics(node_id):
        macs = {5: "0000000000000002", 9: "1122334455667788"}
        return SimpleNamespace(network_type=SimpleNamespace(value="thread"),
                               mac_address=macs[node_id], ip_adresses=["fd00::1"])

    client.node_diagnostics = node_diagnostics
    coordinator = _matter_coordinator(HomeAssistant(str(tmp_path)), client,
                                      link_rooms="", room_areas=["kitchen", "office"])
    coordinator._matter_observers = lambda *a, **k: [
        _observer("matter-5", "kitchen"), _observer("matter-9", "office")]

    data = await coordinator._async_update_data()

    # kitchen's only link is inter_room -> boundary-only flag; office has an
    # unresolved link -> also boundary-only.
    assert "no_intra_room_links" in data["rooms"]["kitchen"].evidence
    assert "no_intra_room_links" in data["rooms"]["office"].evidence


async def test_node_identity_marks_unmatched_and_same_room_links(tmp_path):
    client = _FakeMatterClient()
    client.tables = {5: [_row()], 9: [_row(ext=0xAABBCCDDEEFF0011)]}

    async def node_diagnostics(node_id):
        # Node 9's MAC does not match any observed ExtAddress; node 5's own
        # neighbor points back at itself -> intra-room link.
        macs = {5: "1122334455667788", 9: "0000000000000001"}
        return SimpleNamespace(network_type=None, mac_address=macs[node_id],
                               ip_adresses=[])

    client.node_diagnostics = node_diagnostics
    coordinator = _matter_coordinator(HomeAssistant(str(tmp_path)), client,
                                      link_rooms="", room_areas=["kitchen"])
    coordinator._matter_observers = lambda *a, **k: [
        _observer("matter-5", "kitchen"), _observer("matter-9", "kitchen")]

    data = await coordinator._async_update_data()

    link = next(iter(data["links"]))
    diag = await coordinator.async_get_config_entry_diagnostics()
    signal = diag["link_signals"][link]
    # The neighbor ext matches node 5's own reported MAC -> same room.
    assert signal["target_node"] == "matter-5"
    assert signal["link_scope"] == "intra_room"

    # A link whose target cannot be resolved stays explicitly unknown.
    client.tables = {5: [_row(ext=0xDEADBEEFCAFEF00D)], 9: []}
    await coordinator._async_update_data()
    diag = await coordinator.async_get_config_entry_diagnostics()
    scopes = {s.get("link_scope") for s in diag["link_signals"].values()}
    assert "unknown_target" in scopes


async def test_extra_diagnostics_are_exported_as_context_only(tmp_path):
    client = _FakeMatterClient()
    client.tables = {5: [_row()]}
    client.extra_attributes = {
        "0/51/1": 3,          # GeneralDiagnostics RebootCount (0x0033)
        "0/51/2": 12345,      # UpTime
        "0/54/4": -55,        # WiFi RSSI (0x0036) — context, never a sample
    }
    coordinator = _matter_coordinator(HomeAssistant(str(tmp_path)), client)

    data = await coordinator._async_update_data()

    extras = data["device_diagnostics"]
    assert extras["matter-5"]["general_diagnostics"]["reboot_count"] == 3
    assert extras["matter-5"]["general_diagnostics"]["up_time"] == 12345
    assert extras["matter-5"]["wifi_diagnostics"]["rssi"] == -55
    # Wi-Fi RSSI must never be mistaken for a Thread link measurement.
    assert all("wifi" not in key for key in data["links"])


async def test_node_identity_failures_are_retried_not_fatal(tmp_path):
    client = _FakeMatterClient()
    client.tables = {5: [_row()]}
    calls = []

    async def boom(node_id):
        calls.append(node_id)
        raise RuntimeError("diagnostics unavailable")

    client.node_diagnostics = boom
    coordinator = _matter_coordinator(HomeAssistant(str(tmp_path)), client)

    data = await coordinator._async_update_data()

    assert data["status"] == "measured"
    assert calls == [5]
    assert coordinator._node_identity == {}
    assert 5 in coordinator._node_identity_failed


async def test_refresh_results_in_cluster_objects_drive_samples(tmp_path):
    # Regression: python-matter-server's refresh_attribute writes into
    # endpoint.clusters, NOT node_data.attributes (which only server
    # subscriptions update). Reading only the raw attribute dict made every
    # on-demand refresh invisible — the live "values never change" bug.
    client = _FakeMatterClient()
    client.tables = {5: [_row(last=-62)]}
    struct = SimpleNamespace(
        extAddress=0x1122334455667788, age=4, rloc16=1, linkFrameCounter=100,
        mleFrameCounter=10, lqi=3, averageRssi=-63, lastRssi=-62,
        frameErrorRate=0, messageErrorRate=0, rxOnWhenIdle=True,
        fullThreadDevice=True, fullNetworkData=True, isChild=False)
    cluster = SimpleNamespace(neighborTable=[struct], routeTable=None,
                              txTotalCount=100, rxTotalCount=200)
    endpoint = SimpleNamespace(
        clusters={0x0035: cluster},
        get_cluster=lambda cid, c=cluster: c if cid == 0x0035 else None)
    client.endpoints = {5: [endpoint]}

    neighbor_updates = iter([-60, -58])
    tx_updates = iter([140, 180])

    async def refresh(node_id, path):
        # Emulate the real client: the read result lands in the structured
        # cluster object, not in node_data.attributes. One command carries
        # all refresh paths.
        paths = path if isinstance(path, list) else [path]
        if NEIGHBOR_TABLE_PATH in paths:
            struct.lastRssi = next(neighbor_updates)
            struct.linkFrameCounter += 150
        if cluster_attribute_path(0x0016) in paths:
            cluster.txTotalCount = next(tx_updates)
        if cluster_attribute_path(0x0027) in paths:
            cluster.rxTotalCount += 60

    client.refresh_attribute = refresh
    coordinator = _matter_coordinator(HomeAssistant(str(tmp_path)), client)
    coordinator._matter_observers = lambda *a, **k: [_observer("matter-5", "kitchen")]

    data = await coordinator._async_update_data()

    assert data["status"] == "measured"
    link = next(iter(data["links"]))
    diag = await coordinator.async_get_config_entry_diagnostics()
    # The structured neighbor row was parsed into a link signal; the first
    # poll already sees the refresh result (-60, not the stale -62).
    assert diag["link_signals"][link]["last_rssi_dbm"] == -60
    # Activity counters surface per node.
    assert data["node_activity"]["matter-5"]["tx_total_count"] == 140
    assert data["node_activity"]["matter-5"]["rx_total_count"] == 260

    # Next due refresh: the cluster object changed -> counted as changed.
    coordinator._matter_refresh_at.clear()
    data = await coordinator._async_update_data()
    diag = await coordinator.async_get_config_entry_diagnostics()
    assert "1 changed" in data["diagnostic"]
    assert diag["link_signals"][link]["last_rssi_dbm"] == -58
    assert data["node_activity"]["matter-5"]["tx_total_count"] == 180


async def test_unassigned_link_room_is_not_misclassified_as_inter_room(tmp_path):
    # A link whose observer has no room lands in "unassigned"; even when the
    # target resolves to a real room, intra/inter classification is
    # meaningless and must stay explicitly unresolved.
    client = _FakeMatterClient()
    client.tables = {5: [_row()], 9: [_row(ext=0xAABBCCDDEEFF0011)]}

    async def node_diagnostics(node_id):
        macs = {5: "0000000000000002", 9: "1122334455667788"}
        return SimpleNamespace(network_type=None, mac_address=macs[node_id],
                               ip_adresses=[])

    client.node_diagnostics = node_diagnostics
    coordinator = _matter_coordinator(HomeAssistant(str(tmp_path)), client,
                                      link_rooms="", room_areas=["kitchen"])
    coordinator._matter_observers = lambda *a, **k: [
        _observer("matter-5", None), _observer("matter-9", "kitchen")]

    await coordinator._async_update_data()

    diag = await coordinator.async_get_config_entry_diagnostics()
    scopes = {s.get("link_scope") for s in diag["link_signals"].values()}
    assert "unassigned_link" in scopes
    assert "inter_room" not in scopes


async def test_room_model_states_hint_empty_capture_after_occupied_reference(tmp_path):
    coordinator = _matter_coordinator(HomeAssistant(str(tmp_path)),
                                      _FakeMatterClient())
    model = coordinator._model_for("kitchen")
    model.request_capture("occupied")
    for _ in range(model.min_baseline):
        model._occupied.append(0.8)
    model._capture_remaining = 0

    state = coordinator.room_model_states()["kitchen"]
    assert state["occupied_reference"] is True
    assert state["next_step"] == "empty_capture_required"

    model._baseline.extend([0.1] * model.min_baseline)
    assert coordinator.room_model_states()["kitchen"]["next_step"] is None


async def test_orphaned_uncalibrated_models_are_pruned_but_calibrated_kept(tmp_path):
    # demo_room-style leftovers (not configured, no links, never calibrated)
    # are dropped on load; a calibrated model for a removed room is kept.
    from custom_components.threadsense.core.model import RoomPresenceModel

    coordinator = _matter_coordinator(HomeAssistant(str(tmp_path)),
                                      _FakeMatterClient(),
                                      link_rooms="", room_areas=["kitchen"])
    orphan = RoomPresenceModel(room_id="demo_room")
    orphan._baseline.append(0.1)
    calibrated = RoomPresenceModel(room_id="removed_room")
    calibrated._baseline.extend([0.1] * calibrated.min_baseline)
    coordinator.room_models = {"demo_room": orphan, "removed_room": calibrated,
                               "kitchen": RoomPresenceModel(room_id="kitchen")}

    coordinator._prune_orphaned_models()

    assert "demo_room" not in coordinator.room_models
    assert "removed_room" in coordinator.room_models
    assert "kitchen" in coordinator.room_models


async def test_capture_session_waits_for_min_duration_and_link_updates(tmp_path):
    client = _FakeMatterClient()
    client.tables = {5: [_row()]}
    coordinator = _matter_coordinator(HomeAssistant(str(tmp_path)), client)
    await coordinator._async_update_data()  # seed link -> room mapping
    model = coordinator._model_for("kitchen")
    model.min_baseline = 3

    coordinator.request_baseline_capture("kitchen", "empty")
    session = coordinator._capture_sessions["kitchen"]
    assert session["kind"] == "empty"

    # A quiet mesh cannot feed a capture: re-polls of an unchanged table
    # report no_new_frame, so no eligible samples reach the buffer no
    # matter how often we poll.
    for _ in range(8):
        await coordinator._async_update_data()
    assert len(model._capture_buffer) == 0

    # Once the neighbor reports new frames, polls become eligible samples.
    client.tick = True
    for _ in range(12):
        await coordinator._async_update_data()
    assert len(model._capture_buffer) >= 3
    assert model.state == "capturing"

    # Past the minimum duration, with link coverage met, the capture commits.
    session["started"] = time.monotonic() - CAPTURE_MIN_SECONDS - 1
    await coordinator._async_update_data()
    assert model.state == "ready"
    assert len(model._baseline) >= 3
    assert "kitchen" not in coordinator._capture_sessions


async def test_capture_session_commits_partial_after_max_duration(tmp_path):
    client = _FakeMatterClient()
    client.tables = {5: [_row()]}
    client.tick = True
    coordinator = _matter_coordinator(HomeAssistant(str(tmp_path)), client)
    await coordinator._async_update_data()
    model = coordinator._model_for("kitchen")
    model.min_baseline = 3
    coordinator.request_baseline_capture("kitchen", "empty")
    session = coordinator._capture_sessions["kitchen"]
    for _ in range(12):
        await coordinator._async_update_data()
    assert len(model._capture_buffer) >= 3

    # Only 1 of 3 room links reported fresh values during the session:
    # below the 80% coverage requirement, so the max-duration commit is
    # flagged as partial. The silent links stay tracked (present but never
    # updating) — links dropped from ``coordinator.links`` entirely are
    # excluded from coverage instead.
    from custom_components.threadsense.core.samples import LinkState
    for dead in ("matter-5:deadbeef00", "matter-5:cafebabe00"):
        coordinator.links[dead] = LinkState(dead, 0, None, None, None, None,
                                            0.0, None, None, ("stale",))
        session["link_updates"][dead] = 0
    session["started"] = time.monotonic() - CAPTURE_MAX_SECONDS - 1
    await coordinator._async_update_data()
    assert model.state == "ready"
    assert "partial_coverage" in model.last_reason


async def test_capture_coverage_ignores_links_dropped_mid_session(tmp_path):
    # A link that vanishes during the session can never report again; it
    # must not hold the 80% coverage gate hostage until the max duration.
    client = _FakeMatterClient()
    client.tables = {5: [_row(ext=0x1111111111111111), _row(ext=0x2222222222222222)]}
    client.tick = True
    coordinator = _matter_coordinator(HomeAssistant(str(tmp_path)), client)
    await coordinator._async_update_data()
    model = coordinator._model_for("kitchen")
    model.min_baseline = 3
    coordinator.request_baseline_capture("kitchen", "empty")
    session = coordinator._capture_sessions["kitchen"]
    assert len(session["link_updates"]) == 2
    for _ in range(12):
        await coordinator._async_update_data()
    assert len(model._capture_buffer) >= 3

    # One link disappears entirely (node stopped reporting it).
    gone = next(iter(coordinator.links))
    del coordinator.links[gone]
    session["started"] = time.monotonic() - CAPTURE_MIN_SECONDS - 1
    await coordinator._async_update_data()

    # Coverage is now evaluated over the surviving link only: both links
    # ticked, so the capture commits at the minimum duration instead of
    # waiting for the unreachable vanished link.
    assert model.state == "ready"
    assert "partial_coverage" not in model.last_reason
    assert "kitchen" not in coordinator._capture_sessions


async def test_capture_request_and_abort_never_wipe_existing_reference(tmp_path):
    client = _FakeMatterClient()
    client.tables = {5: [_row()]}
    client.tick = True
    coordinator = _matter_coordinator(HomeAssistant(str(tmp_path)), client)
    await coordinator._async_update_data()
    model = coordinator._model_for("kitchen")
    model.min_baseline = 3
    model._baseline.extend([0.1] * 3)
    model.state = "ready"

    coordinator.request_baseline_capture("kitchen", "occupied")
    # Requesting a session must not clear the calibrated baseline.
    assert list(model._baseline) == [0.1] * 3
    for _ in range(12):
        await coordinator._async_update_data()
    assert len(model._capture_buffer) >= 3

    coordinator.abort_room_capture("kitchen")
    assert model.state == "ready"
    assert list(model._baseline) == [0.1] * 3
    assert len(model._occupied) == 0
    assert "kitchen" not in coordinator._capture_sessions
    assert model.last_reason == "capture_aborted"


async def test_refresh_profile_switches_during_capture_sessions(tmp_path):
    from custom_components.threadsense.coordinator import (
        MATTER_NODE_REFRESH_CAPTURE_INTERVAL, MATTER_NODE_REFRESH_MIN_INTERVAL,
        MATTER_REFRESH_PER_POLL, MATTER_REFRESH_PER_POLL_CAPTURE)

    coordinator = _matter_coordinator(HomeAssistant(str(tmp_path)),
                                      _FakeMatterClient())
    interval, per_poll = coordinator._refresh_profile()
    assert (interval, per_poll) == (MATTER_NODE_REFRESH_MIN_INTERVAL,
                                    MATTER_REFRESH_PER_POLL)

    coordinator._capture_sessions["kitchen"] = {"started": time.monotonic(),
                                                "kind": "empty",
                                                "link_updates": {}}
    interval, per_poll = coordinator._refresh_profile()
    assert (interval, per_poll) == (MATTER_NODE_REFRESH_CAPTURE_INTERVAL,
                                    MATTER_REFRESH_PER_POLL_CAPTURE)


async def test_orphaned_capturing_model_without_session_is_pruned(tmp_path):
    # demo_room-style leftovers restored as "capturing" have no live session
    # and can never collect links — they must not be protected forever.
    coordinator = _matter_coordinator(HomeAssistant(str(tmp_path)),
                                      _FakeMatterClient(),
                                      link_rooms="", room_areas=["kitchen"])
    orphan = coordinator._model_for("demo_room")
    orphan.request_capture("empty")
    orphan._capture_buffer.append(0.1)
    coordinator.room_models["kitchen"] = coordinator._model_for("kitchen")

    coordinator._prune_orphaned_models()

    assert "demo_room" not in coordinator.room_models
    # A capturing orphan WITH a live session is still protected.
    orphan2 = coordinator._model_for("demo_room2")
    orphan2.request_capture("empty")
    coordinator._capture_sessions["demo_room2"] = {
        "started": time.monotonic(), "kind": "empty", "link_updates": {}}
    coordinator._prune_orphaned_models()
    assert "demo_room2" in coordinator.room_models


async def test_capture_session_times_out_when_links_never_deliver_samples(tmp_path):
    # If a room's links die mid-session the buffer stalls below min_baseline;
    # past the max duration the session must end honestly, not hang forever.
    client = _FakeMatterClient()
    client.tables = {5: [_row()]}
    coordinator = _matter_coordinator(HomeAssistant(str(tmp_path)), client)
    await coordinator._async_update_data()
    model = coordinator._model_for("kitchen")
    model.min_baseline = 30
    coordinator.request_baseline_capture("kitchen", "empty")
    # Only 2 eligible samples arrive, then nothing more.
    await coordinator._async_update_data()
    await coordinator._async_update_data()

    coordinator._capture_sessions["kitchen"]["started"] = (
        time.monotonic() - CAPTURE_MAX_SECONDS - 1)
    await coordinator._async_update_data()

    assert model.state != "capturing"
    assert model.last_reason == "capture_timeout_insufficient_samples"
    assert "kitchen" not in coordinator._capture_sessions


async def test_poll_cycle_guard_returns_unavailable_instead_of_raising(tmp_path):
    # A bug anywhere in the update path must degrade to an honest
    # "unavailable" payload — never take every entity down with it.
    coordinator = _matter_coordinator(HomeAssistant(str(tmp_path)),
                                      _FakeMatterClient())

    async def _boom():
        raise RuntimeError("synthetic failure")

    coordinator._update_matter = _boom
    data = await coordinator._async_update_data()
    assert data["status"] == "source_unavailable"
    assert "Internal update error" in data["diagnostic"]


def test_neighbor_rows_caps_absurd_table_sizes():
    from custom_components.threadsense.collectors.matter import _MAX_STRUCT_ROWS
    rows = neighbor_rows([_row(ext=i) for i in range(_MAX_STRUCT_ROWS + 100)])
    assert len(rows) == _MAX_STRUCT_ROWS


async def test_matter_source_refuses_absurd_link_counts(tmp_path):
    # Three nodes each reporting a full (capped) neighbor table exceed the
    # per-poll link bound; the poll must degrade honestly, not track them.
    client = _FakeMatterClient()
    client.tables = {node_id: [_row(ext=i) for i in range(512)]
                     for node_id in (5, 6, 7)}
    coordinator = _matter_coordinator(HomeAssistant(str(tmp_path)), client)
    data = await coordinator._async_update_data()
    assert data["status"] == "insufficient_thread_diagnostics"
    assert "more than" in data["diagnostic"]
    assert coordinator.processor.tracked_links == 0
