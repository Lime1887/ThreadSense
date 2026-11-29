"""Matter Thread Network Diagnostics collector. All neighbor data is synthetic."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from homeassistant.core import HomeAssistant

from custom_components.threadsense.collectors.matter import (
    NEIGHBOR_TABLE_PATH, MatterNeighborReader, MatterNodeSnapshot, neighbor_rows)
from custom_components.threadsense.coordinator import ThreadSenseCoordinator

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _row(ext=0x1122334455667788, last=-62, avg=-63, lqi=3, age=4, link_fc=100, mle_fc=10):
    # Raw Matter Server cache form: struct fields keyed by tag as strings.
    return {"0": ext, "1": age, "2": 0x1800, "3": link_fc, "4": mle_fc, "5": lqi,
            "6": avg, "7": last, "8": 0, "9": 0, "10": True, "11": True, "12": True, "13": False}


def test_neighbor_rows_maps_tags_and_sdk_names():
    rows = neighbor_rows([_row(), {"extAddress": 7, "lastRssi": -70, "lqi": 2},
                          {0: 9, 7: -71}])
    assert rows[0]["ExtAddress"] == 0x1122334455667788
    assert rows[0]["LastRssi"] == -62 and rows[0]["AverageRssi"] == -63
    assert rows[0]["LQI"] == 3 and rows[0]["Age"] == 4
    assert rows[1] == {"ExtAddress": 7, "LastRssi": -70, "LQI": 2}
    assert rows[2] == {"ExtAddress": 9, "LastRssi": -71}


def test_neighbor_rows_absent_attribute_is_none_and_invalid_rssi_is_missing():
    assert neighbor_rows(None) is None
    assert neighbor_rows({"not": "a list"}) is None
    assert neighbor_rows([]) == []
    rows = neighbor_rows([_row(last=127, avg=None)])  # OpenThread "invalid RSSI"
    assert rows[0]["LastRssi"] is None and rows[0]["AverageRssi"] is None


def test_out_of_range_lqi_is_missing_and_does_not_abort_other_nodes():
    reader = MatterNeighborReader()
    result = reader.poll([MatterNodeSnapshot(1, True, [_row(lqi=300, last=None, avg=None)]),
                          MatterNodeSnapshot(2, True, [_row(lqi=-1)]),
                          MatterNodeSnapshot(3, True, [_row(ext=5)])], now=T0)
    # Node 1's only measurement was invalid, node 2 keeps its RSSI without LQI.
    assert {s.link_id.split(":")[0] for s in result.samples} == {"matter-2", "matter-3"}
    assert all(s.lqi is None for s in result.samples if s.link_id.startswith("matter-2"))


def test_duplicate_neighbor_rows_do_not_look_changed_every_poll():
    reader = MatterNeighborReader()
    node = MatterNodeSnapshot(5, True, [_row(last=-60), _row(last=-70)])
    assert len(reader.poll([node], now=T0).samples) == 1
    again = reader.poll([node], now=T0 + timedelta(seconds=5))
    assert again.samples == []


def test_reader_emits_only_changed_rows_but_keeps_unchanged_links_observed():
    reader = MatterNeighborReader()
    node = MatterNodeSnapshot(5, True, [_row()])

    first = reader.poll([node], now=T0)
    assert len(first.samples) == 1
    assert first.samples[0].link_id.startswith("matter-5:")
    assert first.samples[0].rssi_dbm == -62

    same = reader.poll([node], now=T0 + timedelta(seconds=5))
    assert same.samples == []
    assert same.unchanged_links == 1
    assert same.observed_link_ids == {first.samples[0].link_id}

    changed = reader.poll([MatterNodeSnapshot(5, True, [_row(last=-68, link_fc=140)])],
                          now=T0 + timedelta(seconds=10))
    assert [s.rssi_dbm for s in changed.samples] == [-68]


def test_reader_ages_out_links_whose_row_never_changes():
    reader = MatterNeighborReader(stale_after=60)
    node = MatterNodeSnapshot(5, True, [_row()])
    reader.poll([node], now=T0)
    assert reader.poll([node], now=T0 + timedelta(seconds=30)).observed_link_ids
    assert not reader.poll([node], now=T0 + timedelta(seconds=90)).observed_link_ids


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

    def get_nodes(self):
        return [SimpleNamespace(node_id=node_id, available=True,
                                node_data=SimpleNamespace(attributes=(
                                    {NEIGHBOR_TABLE_PATH: table} if table is not None else {})))
                for node_id, table in self.tables.items()]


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


async def test_matter_source_maps_observer_to_room_and_holds_between_reports(tmp_path):
    client = _FakeMatterClient()
    client.tables = {5: [_row()]}
    coordinator = _matter_coordinator(HomeAssistant(str(tmp_path)), client, auto_baseline=True)

    # A few genuine reports so the link has a feature and capture has begun.
    for i in range(3):
        client.tables = {5: [_row(last=-62 - (i % 2), link_fc=100 + i)]}
        data = await coordinator._async_update_data()
    assert data["status"] == "measured"
    link = next(iter(data["links"]))
    assert data["link_rooms"][link] == "kitchen"
    model = coordinator.room_models["kitchen"]
    assert model.state == "capturing"
    remaining = model._capture_remaining
    assert model._ineligible_streak == 0

    # Polls with an unchanged cache neither drop the link nor feed the model
    # a sample, so waiting for the next Matter report is not "missing data".
    for _ in range(5):
        held = await coordinator._async_update_data()
    assert link in held["links"]
    assert held["rooms"] is data["rooms"]
    assert model._capture_remaining == remaining
    assert model._ineligible_streak == 0

    # A changed row is a new measurement and reaches the model.
    client.tables = {5: [_row(last=-62, link_fc=150)]}
    await coordinator._async_update_data()
    assert model._capture_remaining == remaining - 1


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
    # The cached neighbor table is unchanged, so no new sample arrives — but
    # a device moving HA area must still re-aggregate the links immediately.
    client = _FakeMatterClient()
    coordinator = _matter_coordinator(HomeAssistant(str(tmp_path)), client,
                                    link_rooms="", room_areas=["kitchen", "office"])
    observers = [_observer("matter-5", "kitchen")]
    coordinator._matter_observers = lambda *a, **k: observers

    client.tables = {5: [_row(last=-62, link_fc=100)]}
    await coordinator._async_update_data()
    client.tables = {5: [_row(last=-63, link_fc=140)]}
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
        calls.append((node_id, path))
        # The real client mutates the cached node in place; emulate that so
        # nodes fetched earlier in the same poll see the fresh table.
        client.tables[node_id][0].update(next(updates))

    client.refresh_attribute = refresh
    coordinator = _matter_coordinator(HomeAssistant(str(tmp_path)), client)

    first = await coordinator._async_update_data()
    assert calls == [(5, NEIGHBOR_TABLE_PATH)]
    assert first["table_refreshes"] == 1

    # Within the per-node interval the node is not refreshed again.
    second = await coordinator._async_update_data()
    assert calls == [(5, NEIGHBOR_TABLE_PATH)]
    assert second["diagnostic"].startswith("0 new")

    # Once due again, the refresh delivers a new measurement.
    coordinator._matter_refresh_at.clear()
    third = await coordinator._async_update_data()
    assert len(calls) == 2
    assert "1 new" in third["diagnostic"]


async def test_matter_table_refresh_failures_do_not_break_the_poll(tmp_path):
    client = _FakeMatterClient()
    client.tables = {5: [_row()]}

    async def boom(node_id, path):
        raise RuntimeError("device unreachable")

    client.refresh_attribute = boom
    data = await _matter_coordinator(HomeAssistant(str(tmp_path)), client)._async_update_data()
    assert data["status"] == "measured"
    assert data["table_refresh_failures"] == 1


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
