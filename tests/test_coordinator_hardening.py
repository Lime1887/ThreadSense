"""Deterministic hardening tests for ThreadSenseCoordinator.

Covers stale-link retirement, common-mode RF poll detection, room-model
state memoization, slim committed-window records, export fidelity fields
and filename uniqueness, and context-entity observability. All fixtures
are synthetic; the feed path is exercised through a fake HTTP session.
"""
import json
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from homeassistant.core import HomeAssistant

from custom_components.threadsense import coordinator as coordinator_module
from custom_components.threadsense.coordinator import (
    COMMON_MODE_POLL_CHANGED_FRACTION,
    COMMON_MODE_POLL_MIN_CHANGED,
    LINK_MISS_LIMIT,
    ThreadSenseCoordinator,
)
from custom_components.threadsense.core.calibration_buffer import (
    CommittedWindow,
    empty_bootstrap_satisfied,
)
from custom_components.threadsense.core.calibration_labels import EMPTY
from custom_components.threadsense.core.samples import RoomState, SignalSample

NOW = datetime(2026, 2, 1, 12, 0, 0, tzinfo=timezone.utc)


def _entry(**overrides):
    data = {
        "name": "ThreadSense",
        "source": "thread_neighbor_feed",
        "diagnostics_url": "http://feed.local/feed.json",
        "link_rooms": "",
        "room_areas": ["kitchen"],
        "scan_interval": 5,
        "occupied_threshold": 0.55,
    }
    data.update(overrides.pop("data", {}))
    options = {}
    options.update(overrides.pop("options", {}))
    overrides.setdefault("entry_id", "entry1")
    return SimpleNamespace(
        title="ThreadSense", data=data, options=options,
        async_on_unload=lambda _callback: None, **overrides)


def _coordinator(hass, entry=None):
    coordinator = ThreadSenseCoordinator(hass, entry or _entry())
    coordinator._models_loaded = True
    return coordinator


# -- fake neighbor feed ------------------------------------------------------


def _feed_payload(rows, observer="node-1"):
    return json.dumps([{"ObserverId": observer, "NeighborTable": rows}]).encode()


def _row(ext, last=-60.0, avg=-61.0, lqi=3, age=2.0):
    return {"ExtAddress": ext, "LastRssi": last, "AverageRssi": avg,
            "LQI": lqi, "Age": age}


def _feed(n_links=2, *, last=-60.0, avg=-61.0, age=2.0, observer="node-1",
          prefix=0):
    rows = [_row(prefix + i + 1, last=last, avg=avg, age=age)
            for i in range(n_links)]
    return _feed_payload(rows, observer)


class _FakeResponse:
    def __init__(self, body: bytes):
        self.status = 200
        self.request_info = SimpleNamespace(real_url="http://feed.local/feed.json")
        self._body = body
        self.content = SimpleNamespace(iter_chunked=self._iter_chunked)

    async def _iter_chunked(self, _n):
        yield self._body

    def raise_for_status(self):
        return None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _feed_coordinator(tmp_path, monkeypatch, bodies, **entry_kwargs):
    """Coordinator wired to a fake feed session serving ``bodies`` in order."""
    queue = list(bodies)

    def get(url, timeout=None, allow_redirects=True, headers=None):
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        return _FakeResponse(item)

    monkeypatch.setattr(coordinator_module, "async_get_clientsession",
                        lambda hass: SimpleNamespace(get=get))
    monkeypatch.setattr(coordinator_module, "EXPORT_DIR",
                        tmp_path / "exports")
    entry = _entry(**entry_kwargs)
    return _coordinator(HomeAssistant(str(tmp_path)), entry)


def _links(coordinator):
    return {link_id.split(":", 1)[1] for link_id in coordinator.links}


# -- task 1: stale-link immortality ------------------------------------------


def _mixed_fresh():
    """Two links: ext 1 live (-60 dBm), ext 2 distinguishable (-70 dBm)."""
    return _feed_payload([_row(1, last=-60.0, avg=-61.0, age=2.0),
                          _row(2, last=-70.0, avg=-71.0, age=2.0)])


def _mixed_stale():
    """Same two links, but ext 2's row reports a 5000 s-old frame."""
    return _feed_payload([_row(1, last=-60.0, avg=-61.0, age=2.0),
                          _row(2, last=-70.0, avg=-71.0, age=5000.0)])


def _dead_link(coordinator):
    """The link whose neighbor row carries the -70 dBm marker."""
    return next(l for l, entry in coordinator._link_signals.items()
                if entry.get("last_rssi_dbm") == -70.0)


async def test_stale_links_are_retired_after_miss_limit(tmp_path, monkeypatch):
    """A link whose rows stay ``stale`` must be forgotten like a missed one."""
    coordinator = _feed_coordinator(
        tmp_path, monkeypatch, [_mixed_fresh(), _mixed_stale(), _mixed_stale()])

    data = await coordinator._async_update_data()
    assert data["status"] == "measured"
    assert len(coordinator.links) == 2
    dead_link = _dead_link(coordinator)
    live_link = next(l for l in coordinator.links if l != dead_link)

    # First stale poll: still within the LINK_MISS_LIMIT grace window —
    # the last fresh LinkState keeps decaying like a briefly-missed link.
    await coordinator._async_update_data()
    assert dead_link in coordinator.links
    assert dead_link in coordinator._link_signals

    # Second consecutive stale poll -> retired from every tracking structure.
    data = await coordinator._async_update_data()
    assert dead_link not in coordinator.links
    assert dead_link not in coordinator._link_signals
    assert dead_link not in coordinator._link_counter_prev
    assert dead_link not in coordinator._link_misses
    assert dead_link not in data["links"]
    # The fresh link is completely unaffected.
    assert live_link in coordinator.links
    assert live_link in coordinator._link_signals
    assert data["data_quality"] == 1.0


async def test_stale_link_recovers_on_next_fresh_row(tmp_path, monkeypatch):
    """A sleepy device that reports fresh again simply re-forms its link."""
    bodies = [_feed(1, age=2.0), _feed(1, age=5000.0),
              _feed(1, age=5000.0), _feed(1, age=2.0)]
    coordinator = _feed_coordinator(tmp_path, monkeypatch, bodies)
    await coordinator._async_update_data()
    link_id = next(iter(coordinator.links))
    await coordinator._async_update_data()
    await coordinator._async_update_data()
    assert link_id not in coordinator.links
    await coordinator._async_update_data()
    assert link_id in coordinator.links


async def test_fresh_links_never_accumulate_stale_misses(tmp_path, monkeypatch):
    """Only the stale-flagged link misses; fresh links keep miss count 0."""
    coordinator = _feed_coordinator(
        tmp_path, monkeypatch,
        [_mixed_fresh(), _mixed_stale(), _mixed_stale()])
    await coordinator._async_update_data()
    dead_link = _dead_link(coordinator)
    other = next(l for l in coordinator.links if l != dead_link)
    await coordinator._async_update_data()
    await coordinator._async_update_data()
    assert dead_link not in coordinator.links
    assert other in coordinator.links
    assert coordinator._link_misses.get(other, 0) == 0
    assert LINK_MISS_LIMIT == 2


# -- task 2: export fidelity --------------------------------------------------


async def test_raw_records_export_flags_and_attribution(tmp_path, monkeypatch):
    coordinator = _feed_coordinator(
        tmp_path, monkeypatch, [_feed(2)],
        data={"record_raw": True})
    await coordinator._async_update_data()
    samples = [r for r in coordinator._raw_records if "kind" not in r]
    assert len(samples) == 2
    for record in samples:
        assert isinstance(record["flags"], list) and record["flags"]
        assert "thread_diagnostic" in record["flags"]
        assert "target_room" in record and "link_scope" in record
        assert record["room"] == "kitchen"


async def test_raw_export_meta_carries_weights_identity_and_context(tmp_path,
                                                                  monkeypatch):
    coordinator = _feed_coordinator(
        tmp_path, monkeypatch, [_feed(1)], data={"record_raw": True})
    await coordinator._async_update_data()
    # Simulate capture-learned link weights on the room model.
    model = coordinator.room_models["kitchen"]
    model._link_weights["node-1:deadbeef"] = 0.4
    result = await coordinator.async_export_raw_samples()
    meta = json.loads(
        open(result["path"], encoding="utf-8").readline())["_meta"]
    assert meta["learned_link_weights"]["kitchen"] == {"node-1:deadbeef": 0.4}
    assert "node_identity" in meta
    assert "context_entities" in meta
    assert meta["record_kinds"]["sample"].find("flags") >= 0


async def test_raw_export_filenames_are_unique(tmp_path, monkeypatch):
    coordinator = _feed_coordinator(tmp_path, monkeypatch, [_feed(1)])
    first = await coordinator.async_export_raw_samples()
    second = await coordinator.async_export_raw_samples()
    assert first["path"] != second["path"]
    assert first["url"] != second["url"]
    assert os.path.exists(first["path"]) and os.path.exists(second["path"])


# -- task 3: room_model_states memoization ------------------------------------


async def test_room_model_states_computes_once_per_poll(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    coordinator = _coordinator(hass)
    coordinator._model_for("kitchen")
    calls = []
    original = coordinator._calibration_room_info

    def spy(room_id, model):
        calls.append(room_id)
        return original(room_id, model)

    coordinator._calibration_room_info = spy
    first = coordinator.room_model_states()
    second = coordinator.room_model_states()
    assert first == second
    assert calls == ["kitchen"]  # heavy work ran once, not twice

    # A coordinator-level mutation invalidates: the next call recomputes.
    coordinator.request_baseline_capture("kitchen")
    coordinator.room_model_states()
    assert calls == ["kitchen", "kitchen"]


async def test_room_model_states_invalidated_each_poll(tmp_path, monkeypatch):
    coordinator = _feed_coordinator(tmp_path, monkeypatch, [_feed(1)])
    await coordinator._async_update_data()
    calls = []
    original = coordinator._calibration_room_info
    coordinator._calibration_room_info = (
        lambda rid, m: calls.append(rid) or original(rid, m))
    coordinator.room_model_states()
    await coordinator._async_update_data()
    coordinator.room_model_states()
    assert len(calls) >= 2  # once per poll, not once per entity read


# -- task 4: slim committed windows -------------------------------------------


def _window(label=EMPTY, start=NOW, values=(0.1, 0.2, 0.3)):
    links = tuple((("node-1:aa", v),) for v in values)
    return CommittedWindow(label, "test", start, start + timedelta(minutes=5),
                           tuple(values), links)


async def test_committed_windows_store_slim_bootstrap_records(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    coordinator = _coordinator(hass)
    model = coordinator._model_for("kitchen")
    coordinator._commit_window("kitchen", model, _window())
    stored = coordinator._committed_windows["kitchen"][-1]
    # Bootstrap only needs label + start date; sample tuples are dropped.
    assert stored.label == EMPTY
    assert stored.start == NOW
    assert stored.values == ()
    assert stored.link_evidence == ()


async def test_empty_bootstrap_still_satisfied_with_slim_records(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    coordinator = _coordinator(hass)
    model = coordinator._model_for("kitchen")
    day1 = NOW
    day2 = NOW + timedelta(days=1)
    coordinator._commit_window("kitchen", model, _window(start=day1))
    coordinator._commit_window(
        "kitchen", model,
        _window(label="occupied_active", start=day2))
    coordinator._commit_window("kitchen", model, _window(start=day2))
    windows = coordinator._committed_windows["kitchen"]
    assert empty_bootstrap_satisfied(windows) is True
    assert all(w.values == () for w in windows)


# -- task 6: context entity observability --------------------------------------


async def test_context_entity_counts_cover_rooms_without_entities(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    coordinator = _coordinator(hass, _entry(data={"room_areas": ["kitchen", "office"]}))
    counts = coordinator._context_entity_counts({})
    assert counts == {"kitchen": 0, "office": 0}
    counts = coordinator._context_entity_counts(
        {"kitchen": {"entities": {"binary_sensor.a": {}, "sensor.b": {}}}})
    assert counts == {"kitchen": 2, "office": 0}


async def test_diagnostics_report_context_entity_counts(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    coordinator = _coordinator(hass, _entry())
    diag = await coordinator.async_get_config_entry_diagnostics()
    assert diag["context_entities"] == {"kitchen": 0}
    assert diag["common_mode"] is None


# -- task 7: common-mode RF events ---------------------------------------------


def _signal(link_id, observer="node-1"):
    return SignalSample(source_id="test", link_id=link_id,
                        timestamp=NOW, rssi_dbm=-60.0, lqi=3,
                        metadata={"last_rssi_dbm": -60.0,
                                  "average_rssi_dbm": -61.0})


def _signals_entry(rssi=-60.0):
    return {"rssi_dbm": rssi, "lqi": 3,
            "last_rssi_dbm": rssi, "average_rssi_dbm": rssi - 1.0}


def _seed_signals(coordinator, links):
    for link_id in links:
        coordinator._link_signals[link_id] = _signals_entry()


def _changed_sample(link_id, observer="node-1"):
    return SignalSample(source_id="test", link_id=link_id, timestamp=NOW,
                        rssi_dbm=-50.0, lqi=3,
                        metadata={"last_rssi_dbm": -50.0,
                                  "average_rssi_dbm": -51.0})


async def test_common_mode_detector_fires_on_synchronized_sweep(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    coordinator = _coordinator(hass)
    links = [f"node-{o}:{i}" for o in (1, 2) for i in range(5)]
    _seed_signals(coordinator, links)
    samples = [_changed_sample(link) for link in links]
    info = coordinator._detect_common_mode_poll(samples)
    assert info is not None
    assert info["changed_links"] == len(links) >= COMMON_MODE_POLL_MIN_CHANGED
    assert info["observed_links"] == len(links)


async def test_common_mode_detector_ignores_minor_activity(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    coordinator = _coordinator(hass)
    links = [f"node-{o}:{i}" for o in (1, 2) for i in range(5)]
    _seed_signals(coordinator, links)
    changed = links[:3]
    samples = [_changed_sample(l) if l in changed else _signal(l)
               for l in links]
    assert coordinator._detect_common_mode_poll(samples) is None


async def test_common_mode_detector_rejects_single_observer_sweep(tmp_path):
    """A sweep confined to one observer's neighborhood is not mesh-wide."""
    hass = HomeAssistant(str(tmp_path))
    coordinator = _coordinator(hass)
    # 8 changed links on node-1, 4 untouched on node-2: the count and
    # fraction (8/12 >= 0.6) pass, only the multi-observer guard rejects.
    links = [f"node-1:{i}" for i in range(8)] + [f"node-2:{i}" for i in range(4)]
    _seed_signals(coordinator, links)
    swept = {l for l in links if l.startswith("node-1:")}
    samples = [_changed_sample(l) if l in swept else _signal(l) for l in links]
    assert len(swept) >= COMMON_MODE_POLL_MIN_CHANGED
    assert len(swept) / len(links) >= COMMON_MODE_POLL_CHANGED_FRACTION
    assert coordinator._detect_common_mode_poll(samples) is None


async def test_common_mode_detector_allows_single_observer_mesh(tmp_path):
    """With only one observer there is no second observer to require."""
    hass = HomeAssistant(str(tmp_path))
    coordinator = _coordinator(hass)
    links = [f"node-1:{i}" for i in range(10)]
    _seed_signals(coordinator, links)
    samples = [_changed_sample(l) for l in links]
    assert coordinator._detect_common_mode_poll(samples) is not None


async def test_common_mode_poll_carries_room_labels_forward(tmp_path,
                                                             monkeypatch):
    coordinator = _feed_coordinator(
        tmp_path, monkeypatch,
        [_feed(10, last=-60.0, avg=-61.0),
         _feed(10, last=-50.0, avg=-51.0),
         _feed(10, last=-50.0, avg=-51.0)])
    await coordinator._async_update_data()
    # Pretend the room was confidently clear before the sweep.
    coordinator._last_room_outputs["kitchen"] = RoomState(
        "kitchen", 0.1, "clear", "heuristic", 5, 0.9, None,
        ("room_presence_model",), (("node-1:1", 0.4),))

    data = await coordinator._async_update_data()
    assert data["common_mode"] is not None
    assert data["common_mode"]["changed_links"] == 10
    room = data["rooms"]["kitchen"]
    assert room.label == "clear"
    assert room.probability == 0.1
    assert room.confidence == "low"
    assert "common_mode_poll" in room.evidence

    # Next poll with no new changes: normal scoring resumes.
    data = await coordinator._async_update_data()
    assert data["common_mode"] is None
    assert "common_mode_poll" not in data["rooms"]["kitchen"].evidence


async def test_common_mode_poll_skips_calibration_learning(tmp_path,
                                                           monkeypatch):
    """Sweep polls must not feed the self-calibration quarantine."""
    coordinator = _feed_coordinator(
        tmp_path, monkeypatch,
        [_feed(10, last=-60.0, avg=-61.0),
         _feed(10, last=-50.0, avg=-51.0)])
    await coordinator._async_update_data()
    buffer = coordinator._buffer_for("kitchen")
    before = buffer.stored_samples
    await coordinator._async_update_data()
    assert buffer.stored_samples == before
    assert coordinator._last_common_mode is not None
