"""Home Assistant-facing integration checks that do not need a live HA instance."""
import time
from ipaddress import IPv4Address
from types import SimpleNamespace

from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.util import dt as dt_util

from custom_components.threadsense.binary_sensor import ThreadSenseRoomOccupancy
from custom_components.threadsense.button import ThreadSenseBaselineButton
from custom_components.threadsense.config_flow import (
    ThreadSenseConfigFlow,
    ThreadSenseOptionsFlow,
)
from custom_components.threadsense.coordinator import (
    AWAY_ENTITY_DEBOUNCE_SECONDS,
    ThreadSenseCoordinator,
)
from custom_components.threadsense.core.model import MODEL_VERSION
from custom_components.threadsense.core.samples import RoomState
from custom_components.threadsense.sensor import ThreadSenseRoomStateSensor


def _entry(**overrides):
    data = {
        "name": "ThreadSense",
        "source": "matter_thread_diagnostics",
        "diagnostics_url": "",
        "link_rooms": "",
        "room_areas": [],
        "scan_interval": 5,
        "occupied_threshold": 0.55,
    }
    data.update(overrides.pop("data", {}))
    options = {}
    options.update(overrides.pop("options", {}))
    overrides.setdefault("entry_id", "entry1")
    return SimpleNamespace(
        title="ThreadSense",
        data=data,
        options=options,
        async_on_unload=lambda _callback: None,
        **overrides,
    )


def _coordinator(hass, entry):
    coordinator = ThreadSenseCoordinator(hass, entry)
    coordinator._models_loaded = True
    return coordinator


def _away_entity_confirmed(coordinator):
    """Fast-forward the away-entity debounce as if absence persisted."""
    coordinator._away_entity_absent_since = (
        time.monotonic() - AWAY_ENTITY_DEBOUNCE_SECONDS - 1)


async def test_removed_simulator_source_reports_unavailable(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    entry = _entry(data={"source": "simulator"})
    coordinator = _coordinator(hass, entry)

    data = await coordinator._async_update_data()

    assert data["status"] == "source_unavailable"
    assert "not supported" in data["diagnostic"]


async def test_room_model_does_not_learn_without_declared_baseline(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    entry = _entry(data={"room_areas": ["kitchen"]})
    coordinator = _coordinator(hass, entry)
    raw = RoomState("kitchen", 0.9, "occupied", "heuristic", 3, 0.9, None, ())

    rooms = coordinator._apply_room_models({"kitchen": raw}, eligible=True)

    room = rooms["kitchen"]
    assert room.label == "unknown"
    assert room.probability is None


async def test_links_missing_from_polls_are_eventually_dropped(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    coordinator = _coordinator(hass, _entry())
    coordinator.links = {"seen": object(), "gone": object()}

    coordinator._note_poll_link_ids({"seen"})
    assert "gone" in coordinator.links
    coordinator._note_poll_link_ids({"seen"})
    assert "gone" not in coordinator.links
    assert "seen" in coordinator.links


def test_occupancy_binary_sensor_preserves_unknown():
    entry = _entry()
    for label, expected in (("unknown", None), ("clear", False), ("occupied", True)):
        room = RoomState("kitchen", None, label, "unavailable", 0, 0.0, None, ())
        coordinator = SimpleNamespace(
            data={"status": "measured", "rooms": {"kitchen": room}, "simulated": False},
            async_add_listener=lambda *_args, **_kwargs: None,
        )
        entity = ThreadSenseRoomOccupancy(coordinator, entry, "kitchen", "kitchen")
        assert entity.is_on is expected


async def test_weights_button_only_available_with_proposal(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    entry = _entry()
    coordinator = _coordinator(hass, entry)
    coordinator.last_update_success = True
    coordinator.room_models = {"kitchen": SimpleNamespace(pending_link_weights={})}
    button = ThreadSenseBaselineButton(coordinator, entry, "kitchen", "Kitchen", "weights")
    assert button.available is False
    coordinator.room_models["kitchen"] = SimpleNamespace(
        pending_link_weights={"kitchen|link1": 0.4})
    assert button.available is True
    # Other kinds stay available regardless of model state.
    assert ThreadSenseBaselineButton(
        coordinator, entry, "kitchen", "Kitchen", "abort").available is True


def test_room_state_sensor_is_enum_typed_for_current_ha():
    # HA requires sensors with `options` to use the enum device class;
    # without it entity setup fails with "missing the enum device class".
    entry = _entry()
    coordinator = SimpleNamespace(
        data={"status": "measured", "rooms": {}, "simulated": False},
        async_add_listener=lambda *_args, **_kwargs: None,
    )
    entity = ThreadSenseRoomStateSensor(coordinator, entry, "kitchen", "kitchen")
    assert entity._attr_device_class is not None
    assert entity._attr_device_class.value == "enum"
    assert entity.native_value == "unknown"


def _options_flow(entry):
    flow = ThreadSenseOptionsFlow()
    flow.hass = SimpleNamespace(
        data={},
        config_entries=SimpleNamespace(async_get_known_entry=lambda entry_id: entry)
    )
    flow.handler = entry.entry_id
    return flow


def test_options_flow_honors_cleared_values_over_stale_data():
    entry = _entry(
        options={"diagnostics_url": "", "auto_baseline": False, "rooms": {}},
        data={
            "diagnostics_url": "http://old.example/feed",
            "auto_baseline": True,
            "link_rooms": "node = kitchen",
            "room_areas": ["office"],
            "rooms": {"garage": {"links": ["node"]}},
        },
    )
    flow = _options_flow(entry)

    assert flow._value("diagnostics_url") == ""
    assert flow._value("auto_baseline") is False


async def test_options_flow_cleared_values_are_stored_as_options():
    entry = _entry(
        options={"diagnostics_url": "", "auto_baseline": False, "link_rooms": "",
                 "room_areas": [], "rooms": {}},
        data={
            "diagnostics_url": "http://old.example/feed",
            "auto_baseline": True,
            "link_rooms": "node = kitchen",
            "room_areas": ["office"],
            "source": "thread_neighbor_feed",
            "rooms": {"garage": {"links": ["node"]}},
        },
    )
    flow = _options_flow(entry)
    shown = await flow.async_step_init({
        "diagnostics_url": "",
        "link_rooms": "",
        "room_areas": [],
        "scan_interval": 5,
        "occupied_threshold": 0.55,
        "auto_baseline": False,
    })
    assert shown["type"] is FlowResultType.FORM
    assert shown["step_id"] == "calibration"
    created = await flow.async_step_calibration({})

    assert created["type"] is FlowResultType.CREATE_ENTRY
    assert created["data"]["link_rooms"] == ""
    assert created["data"]["room_areas"] == []


async def test_options_flow_shows_form_with_current_values():
    entry = _entry(data={"source": "matter_thread_diagnostics", "room_areas": ["kitchen"]})
    flow = _options_flow(entry)
    shown = await flow.async_step_init(None)
    assert shown["type"] is FlowResultType.FORM
    assert shown["step_id"] == "init"


async def test_options_flow_rejects_non_http_feed_url():
    entry = _entry(data={"source": "thread_neighbor_feed",
                         "diagnostics_url": "http://feed.local/feed.json"})
    flow = _options_flow(entry)
    shown = await flow.async_step_init({
        "diagnostics_url": "ftp://evil.example/feed",
        "link_rooms": "", "room_areas": [], "scan_interval": 5,
        "occupied_threshold": 0.55, "auto_baseline": False,
    })
    assert shown["type"] is FlowResultType.FORM
    assert shown["errors"]["base"] == "invalid_feed_url"

    shown = await flow.async_step_init({
        "diagnostics_url": "  http://feed.local/feed.json  ",
        "link_rooms": "", "room_areas": [], "scan_interval": 5,
        "occupied_threshold": 0.55, "auto_baseline": False,
    })
    assert shown["type"] is FlowResultType.FORM
    assert shown["step_id"] == "calibration"
    created = await flow.async_step_calibration({})
    assert created["type"] is FlowResultType.CREATE_ENTRY
    assert created["data"]["diagnostics_url"] == "http://feed.local/feed.json"


async def test_config_flow_details_without_pending_restarts_user_step():
    flow = ThreadSenseConfigFlow()
    flow.hass = SimpleNamespace(
        config_entries=SimpleNamespace(
            async_loaded_entries=lambda _d: [],
            async_entries=lambda domain: [],
            async_entry_for_domain_unique_id=lambda domain, unique_id: None,
            flow=SimpleNamespace(async_progress_by_handler=lambda *a, **k: []),
        ),
    )
    flow.handler = "threadsense"
    flow.flow_id = "flow-test"
    flow.context = {}
    result = await flow.async_step_details({"room_areas": []})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"


async def test_config_flow_details_step_creates_entry_with_rooms():
    flow = ThreadSenseConfigFlow()
    flow.hass = SimpleNamespace(
        config_entries=SimpleNamespace(
            async_loaded_entries=lambda _d: [{"entry_id": "matter1"}],
            async_entries=lambda domain: [],
            async_entry_for_domain_unique_id=lambda domain, unique_id: None,
            flow=SimpleNamespace(async_progress_by_handler=lambda *a, **k: []),
        ),
        data={},
    )
    flow.hass.data = {}
    flow.handler = "threadsense"
    flow.flow_id = "flow-test"
    flow.context = {}
    flow._pending_user = {"name": "ThreadSense", "source": "matter_thread_diagnostics"}
    # No devices in areas: preselection is empty, the user picks manually.
    shown = await flow.async_step_details({
        "room_areas": ["kitchen", "hall"], "link_rooms": "",
    })
    assert shown["type"] is FlowResultType.CREATE_ENTRY
    assert shown["data"]["room_areas"] == ["kitchen", "hall"]
    assert "diagnostics_url" not in shown["data"]


async def test_zeroconf_discovery_prefills_and_creates_feed_entry():
    flow = ThreadSenseConfigFlow()
    flow.hass = SimpleNamespace(
        config_entries=SimpleNamespace(
            async_entries=lambda domain: [],
            async_entry_for_domain_unique_id=lambda domain, unique_id: None,
            flow=SimpleNamespace(async_progress_by_handler=lambda *a, **k: []),
        ),
    )
    flow.handler = "threadsense"
    flow.flow_id = "flow-test"
    flow.context = {}
    discovery = SimpleNamespace(
        hostname="otbr.local.", ip_address=IPv4Address("192.168.1.20"), port=8080,
        properties={"path": "/feed.json"},
    )
    shown = await flow.async_step_zeroconf(discovery)
    assert shown["type"] is FlowResultType.FORM
    assert flow._discovered_feed == "http://otbr.local:8080/feed.json"

    # The user step only asks for name + source; rooms and URL come next.
    details = await flow.async_step_user({
        "name": "ThreadSense",
        "source": "thread_neighbor_feed",
    })
    assert details["type"] is FlowResultType.FORM
    assert details["step_id"] == "details"

    created = await flow.async_step_details({
        "room_areas": ["buero"],
        "diagnostics_url": "http://otbr.local:8080/feed.json",
        "link_rooms": "",
    })
    assert created["type"] is FlowResultType.CREATE_ENTRY
    assert created["data"]["source"] == "thread_neighbor_feed"
    assert created["data"]["diagnostics_url"] == "http://otbr.local:8080/feed.json"
    assert created["data"]["room_areas"] == ["buero"]


async def test_details_step_rejects_feed_without_url():
    flow = ThreadSenseConfigFlow()
    flow.hass = SimpleNamespace(
        config_entries=SimpleNamespace(
            async_entries=lambda domain: [],
            async_entry_for_domain_unique_id=lambda domain, unique_id: None,
            flow=SimpleNamespace(async_progress_by_handler=lambda *a, **k: []),
        ),
    )
    flow.handler = "threadsense"
    flow.flow_id = "flow-test"
    flow.context = {}
    flow._pending_user = {"name": "ThreadSense", "source": "thread_neighbor_feed"}
    shown = await flow.async_step_details({
        "room_areas": [], "diagnostics_url": "", "link_rooms": "",
    })
    assert shown["type"] is FlowResultType.FORM
    assert shown["errors"] == {"base": "missing_feed_url"}


async def test_config_flow_details_stores_stripped_feed_token():
    flow = ThreadSenseConfigFlow()
    flow.hass = SimpleNamespace(
        config_entries=SimpleNamespace(
            async_entries=lambda domain: [],
            async_entry_for_domain_unique_id=lambda domain, unique_id: None,
            flow=SimpleNamespace(async_progress_by_handler=lambda *a, **k: []),
        ),
    )
    flow.handler = "threadsense"
    flow.flow_id = "flow-test"
    flow.context = {}
    flow._pending_user = {"name": "ThreadSense", "source": "thread_neighbor_feed"}

    created = await flow.async_step_details({
        "room_areas": [],
        "diagnostics_url": "http://otbr.local:8080/feed.json",
        "feed_token": "  s3cret  ",
        "link_rooms": "",
    })
    assert created["type"] is FlowResultType.CREATE_ENTRY
    assert created["data"]["feed_token"] == "s3cret"

    flow2 = ThreadSenseConfigFlow()
    flow2.hass = flow.hass
    flow2.handler = "threadsense"
    flow2.flow_id = "flow-test2"
    flow2.context = {}
    flow2._pending_user = {"name": "ThreadSense", "source": "thread_neighbor_feed"}
    created2 = await flow2.async_step_details({
        "room_areas": [],
        "diagnostics_url": "http://otbr.local:8080/feed.json",
        "feed_token": "   ",
        "link_rooms": "",
    })
    assert "feed_token" not in created2["data"]


async def test_options_flow_stores_and_clears_feed_token():
    entry = _entry(data={"source": "thread_neighbor_feed",
                         "diagnostics_url": "http://feed.local/feed.json"})
    flow = _options_flow(entry)
    shown = await flow.async_step_init({
        "diagnostics_url": "http://feed.local/feed.json",
        "feed_token": "  tok  ",
        "link_rooms": "", "room_areas": [], "scan_interval": 5,
        "occupied_threshold": 0.55, "auto_baseline": False,
    })
    assert shown["type"] is FlowResultType.FORM
    assert shown["step_id"] == "calibration"
    created = await flow.async_step_calibration({})
    assert created["type"] is FlowResultType.CREATE_ENTRY
    assert created["data"]["feed_token"] == "tok"

    # Clearing stores an empty string so it shadows any setup-time value.
    shown = await flow.async_step_init({
        "diagnostics_url": "http://feed.local/feed.json",
        "feed_token": "",
        "link_rooms": "", "room_areas": [], "scan_interval": 5,
        "occupied_threshold": 0.55, "auto_baseline": False,
    })
    assert shown["type"] is FlowResultType.FORM
    assert shown["step_id"] == "calibration"
    created = await flow.async_step_calibration({})
    assert created["data"]["feed_token"] == ""


def test_discovered_feed_url_rejects_paths_that_change_the_host():
    from custom_components.threadsense.config_flow import discovered_feed_url

    # Userinfo, scheme-relative, backslash, query and whitespace tricks all
    # fall back to the default path on the advertising host.
    for evil in ("@192.168.1.1/admin", "//evil.example/x", "/x@evil", "\\\\evil/x",
                 "/feed.json?x=1", "/a b", "feed.json", "/a//b"):
        assert discovered_feed_url("otbr.local.", 8080, evil) == "http://otbr.local:8080/feed.json", evil


def test_discovered_feed_url_accepts_safe_paths_bytes_and_ipv6():
    from custom_components.threadsense.config_flow import discovered_feed_url

    assert discovered_feed_url("otbr.local.", 8080, "/api/feed.json") == "http://otbr.local:8080/api/feed.json"
    assert discovered_feed_url("otbr.local.", 8080, b"/feed.json") == "http://otbr.local:8080/feed.json"
    assert discovered_feed_url("otbr.local.", 8080, None) == "http://otbr.local:8080/feed.json"
    assert discovered_feed_url("fe80::1", 8080, "/feed.json") == "http://[fe80::1]:8080/feed.json"
    assert discovered_feed_url("otbr.local.", "not-a-port", "/feed.json") is None
    assert discovered_feed_url("192.168.1.20", 8080, "/feed.json") == "http://192.168.1.20:8080/feed.json"


def test_discovered_feed_url_rejects_unsafe_hosts_and_ports():
    from custom_components.threadsense.config_flow import discovered_feed_url

    for host in ("localhost", "127.0.0.1", "::1", "0.0.0.0", "169.254.169.254",
                 "::ffff:169.254.169.254", "::ffff:127.0.0.1",
                 "224.0.0.251", "evil.example.com", ".local", ""):
        assert discovered_feed_url(host, 8080, "/feed.json") is None, host
    for port in (0, 70000, -1):
        assert discovered_feed_url("otbr.local", port, "/feed.json") is None, port


async def test_discovery_aborts_when_the_resolved_address_is_unsafe():
    flow = ThreadSenseConfigFlow()
    flow.hass = SimpleNamespace(config_entries=SimpleNamespace(
        async_entries=lambda domain: [],
        async_entry_for_domain_unique_id=lambda domain, unique_id: None,
        flow=SimpleNamespace(async_progress_by_handler=lambda *a, **k: []),
    ))
    flow.handler, flow.flow_id, flow.context = "threadsense", "flow-test", {}
    # A harmless-looking .local name whose advertised address is loopback.
    discovery = SimpleNamespace(hostname="otbr.local.", ip_address=IPv4Address("127.0.0.1"),
                                port=8080, properties={"path": "/feed.json"})
    result = await flow.async_step_zeroconf(discovery)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "invalid_discovery_info"


async def test_manual_setup_wins_over_a_pending_discovery():
    aborted = []
    flow = ThreadSenseConfigFlow()
    flow.hass = SimpleNamespace(config_entries=SimpleNamespace(
        async_entries=lambda domain: [],
        async_entry_for_domain_unique_id=lambda domain, unique_id: None,
        # A discovery flow with the same unique id is already in progress.
        flow=SimpleNamespace(
            async_progress_by_handler=lambda *a, **k: [
                {"flow_id": "other", "context": {"unique_id": "threadsense_default"}}],
            async_abort=aborted.append),
    ))
    flow.handler, flow.flow_id, flow.context = "threadsense", "flow-test", {}
    # Previously this raised AbortFlow("already_in_progress").
    shown = await flow.async_step_user({"name": "ThreadSense",
                                        "source": "thread_neighbor_feed"})
    assert shown["type"] is FlowResultType.FORM
    assert shown["step_id"] == "details"


class _FakeStore:
    """In-memory stand-in for ``homeassistant.helpers.storage.Store``."""

    def __init__(self, data=None):
        self.data = data
        self.saved = None

    async def async_load(self):
        return self.data

    async def async_save(self, data):
        self.saved = data


def _stored_model(room_id="kitchen"):
    from custom_components.threadsense.core.model import RoomPresenceModel

    model = RoomPresenceModel(room_id=room_id)
    model.request_capture("empty")
    for _ in range(model.min_baseline):
        model.update(0.2, eligible=True)
    model.complete_capture()
    return {"version": 1, "models": {room_id: model.to_dict()}}


async def test_model_store_key_is_per_entry(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    first = ThreadSenseCoordinator(hass, _entry(entry_id="a"))
    second = ThreadSenseCoordinator(hass, _entry(entry_id="b"))
    assert first._model_store.key != second._model_store.key
    assert first._model_store.key.endswith(".a")


async def test_per_entry_store_wins_over_legacy_store(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    coordinator = ThreadSenseCoordinator(hass, _entry())
    coordinator._model_store = _FakeStore(_stored_model("kitchen"))
    coordinator._legacy_model_store = _FakeStore(_stored_model("legacy_room"))

    await coordinator._ensure_models_loaded()

    assert set(coordinator.room_models) == {"kitchen"}
    assert not coordinator._models_dirty


async def test_legacy_store_is_adopted_once_and_saved_per_entry(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    coordinator = ThreadSenseCoordinator(hass, _entry())
    coordinator._model_store = _FakeStore(None)
    coordinator._legacy_model_store = _FakeStore(_stored_model("kitchen"))

    await coordinator._ensure_models_loaded()
    assert coordinator.room_models["kitchen"].baseline_ready
    assert coordinator._models_dirty

    await coordinator._maybe_save_models()
    assert "kitchen" in coordinator._model_store.saved["models"]


async def test_stored_model_from_older_version_is_reset(tmp_path):
    # The room aggregate distribution changed (scope-weighted links), so a
    # baseline learned on the old scale must not keep producing scores.
    hass = HomeAssistant(str(tmp_path))
    coordinator = ThreadSenseCoordinator(hass, _entry(data={"room_areas": ["kitchen"]}))
    stored = _stored_model("kitchen")
    stored["models"]["kitchen"]["version"] = "room-presence-v3"
    coordinator._model_store = _FakeStore(stored)
    coordinator._legacy_model_store = _FakeStore(None)

    await coordinator._ensure_models_loaded()

    model = coordinator.room_models["kitchen"]
    assert model.state == "learning"
    assert model.last_reason == "model_version_changed_recalibrate"
    assert coordinator._models_dirty


async def test_baseline_capture_is_saved_without_waiting_for_a_poll(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    coordinator = _coordinator(hass, _entry())
    coordinator._model_store = _FakeStore(None)

    coordinator.request_baseline_capture("kitchen")
    await hass.async_block_till_done()

    assert coordinator._model_store.saved is not None
    # v6 persists committed calibration only: an in-progress capture is not
    # stored, so the saved model reports its honest pre-capture state.
    stored = coordinator._model_store.saved["models"]["kitchen"]
    assert stored["version"] == MODEL_VERSION
    assert stored["state"] == "learning"
    assert not coordinator._models_dirty


async def test_auto_baseline_never_captures_the_unassigned_bucket(tmp_path):
    # ``unassigned`` aggregates links that may belong to different rooms, so
    # learning an "empty" baseline for it would be meaningless.
    hass = HomeAssistant(str(tmp_path))
    coordinator = _coordinator(hass, _entry(data={"auto_baseline": True}))
    raw = RoomState("unassigned", 0.9, "occupied", "heuristic", 3, 0.9, None, ())

    coordinator._apply_room_models({"unassigned": raw}, eligible=True)

    assert coordinator.room_models["unassigned"].state == "learning"


async def test_room_context_includes_entities_via_device_area(tmp_path, monkeypatch):
    """Entities that only inherit their area from the device must appear."""
    from homeassistant.helpers import area_registry as ar
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er

    area = SimpleNamespace(area_id="kitchen", name="Kitchen")
    monkeypatch.setattr(ar, "async_get", lambda _h: SimpleNamespace(
        async_list_areas=lambda: [area],
        async_get_area=lambda aid: area if aid == "kitchen" else None))
    monkeypatch.setattr(dr, "async_get", lambda _h: SimpleNamespace())
    monkeypatch.setattr(dr, "async_entries_for_area",
                        lambda _reg, _a: [SimpleNamespace(id="dev1")])
    door = SimpleNamespace(area_id=None, device_id="dev1", platform="mqtt")
    other = SimpleNamespace(area_id=None, device_id="dev9", platform="mqtt")
    registry = SimpleNamespace(
        async_entities_for_area=lambda _a: [],
        entities={"binary_sensor.kitchen_door": door,
                  "binary_sensor.other_door": other},
        async_get=lambda _eid: door)
    monkeypatch.setattr(er, "async_get", lambda _h: registry)

    hass = HomeAssistant(str(tmp_path))
    hass.states.async_set("binary_sensor.kitchen_door", "on", {})
    hass.states.async_set("binary_sensor.other_door", "off", {})
    coordinator = _coordinator(hass, _entry(data={"room_areas": ["kitchen"]}))

    context = coordinator._room_context()

    entities = context["kitchen"]["entities"]
    assert entities["binary_sensor.kitchen_door"]["state"] == "on"
    assert "binary_sensor.other_door" not in entities


async def test_room_entity_attributes_do_not_raise(tmp_path):
    """Regression: _room_details referenced an undefined ``room`` variable,
    which made every state-attribute write raise NameError in production."""
    from custom_components.threadsense.sensor import (
        ThreadSenseRoomScoreSensor, ThreadSenseRoomStateSensor,
        ThreadSenseCalibrationSensor, _room_details)
    from custom_components.threadsense.binary_sensor import ThreadSenseRoomOccupancy

    hass = HomeAssistant(str(tmp_path))
    entry = _entry(data={"room_areas": ["kitchen"]})
    coordinator = _coordinator(hass, entry)
    coordinator.data = {"status": "measured", "rooms": {}, "links": {},
                        "link_rooms": {}, "room_links": {}, "simulated": False}

    for ent in (ThreadSenseRoomScoreSensor(coordinator, entry, "kitchen", "Kitchen"),
                ThreadSenseRoomStateSensor(coordinator, entry, "kitchen", "Kitchen"),
                ThreadSenseCalibrationSensor(coordinator, entry, "kitchen", "Kitchen"),
                ThreadSenseRoomOccupancy(coordinator, entry, "kitchen", "Kitchen")):
        attrs = ent.extra_state_attributes
        assert attrs["room"] == "kitchen"
        # Score/state/occupancy carry capture_status; calibration carries
        # the equivalent instruction/detail/last_capture_result keys.
        assert ("capture_status" in attrs) or ("instruction" in attrs)
    # And with a populated room carrying top_links.
    coordinator.data["rooms"]["kitchen"] = RoomState(
        "kitchen", 0.5, "clear", "heuristic", 2, 0.9, None, (),
        top_links=(("matter-5:1", 0.7),))
    details = _room_details(coordinator, coordinator.data, "kitchen")
    assert details["top_links"] == [{"link": "matter-5:1", "weight": 0.7}]


async def test_away_mode_extends_room_baselines_while_declared(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    entry = _entry(data={"room_areas": ["kitchen"]})
    coordinator = _coordinator(hass, entry)
    raw = RoomState("kitchen", 0.1, "clear", "heuristic", 3, 0.9, None, ())

    coordinator.start_away_mode()
    assert coordinator.away_mode is True
    for _ in range(30):
        coordinator._apply_room_models({"kitchen": raw}, eligible=True)

    model = coordinator.room_models["kitchen"]
    assert model.away_learning is True
    assert model.baseline_ready
    assert len(model._baseline) == 30
    assert coordinator.room_model_states()["kitchen"]["away_learning"] is True

    coordinator.stop_away_mode()
    assert coordinator.away_mode is False
    assert model.away_learning is False
    assert model.last_reason == "away_learning_stopped"


async def test_away_mode_never_learns_the_unassigned_bucket(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    coordinator = _coordinator(hass, _entry(data={"room_areas": ["kitchen"]}))
    coordinator.start_away_mode()
    raw = RoomState("unassigned", 0.1, "clear", "heuristic", 3, 0.9, None, ())

    for _ in range(5):
        coordinator._apply_room_models({"unassigned": raw}, eligible=True)

    model = coordinator.room_models["unassigned"]
    assert model.away_learning is False
    assert len(model._baseline) == 0


async def test_away_mode_skips_ineligible_samples(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    coordinator = _coordinator(hass, _entry(data={"room_areas": ["kitchen"]}))
    coordinator.start_away_mode()
    raw = RoomState("kitchen", None, "unknown", "unavailable", 0, 0.0, None, ())

    coordinator._apply_room_models({"kitchen": raw}, eligible=True)

    model = coordinator.room_models["kitchen"]
    # The mode flag is set (the declaration stands) but nothing is learned
    # from missing/low-quality input.
    assert model.away_learning is True
    assert len(model._baseline) == 0


async def test_away_switch_reflects_and_drives_coordinator_mode(tmp_path):
    from custom_components.threadsense.switch import ThreadSenseAwaySwitch

    hass = HomeAssistant(str(tmp_path))
    entry = _entry()
    coordinator = _coordinator(hass, entry)
    switch = ThreadSenseAwaySwitch(coordinator, entry)

    assert switch.is_on is False
    assert switch.unique_id == "entry1_away_mode"
    attrs = switch.extra_state_attributes
    assert attrs["rooms_learning"] == 0
    assert "empty" in attrs["instruction"]

    await switch.async_turn_on()
    assert coordinator.away_mode is True
    assert switch.is_on is True

    await switch.async_turn_off()
    assert coordinator.away_mode is False
    assert switch.is_on is False


async def test_away_entity_option_drives_away_mode(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    entry = _entry(options={"away_entity": "person.max"})
    coordinator = _coordinator(hass, entry)
    hass.states.async_set("person.max", "home")

    coordinator._sync_away_entity()
    assert coordinator.away_mode is False

    # Absence state switches the entity half on — but only after the
    # debounce window; a single poll must not activate away mode.
    hass.states.async_set("person.max", "not_home")
    coordinator._sync_away_entity()
    assert coordinator.away_mode is False
    _away_entity_confirmed(coordinator)
    coordinator._sync_away_entity()
    assert coordinator.away_mode is True
    assert coordinator._away_entity is True

    # Back home clears only the entity half.
    hass.states.async_set("person.max", "home")
    coordinator._sync_away_entity()
    assert coordinator.away_mode is False
    assert coordinator._away_entity is False

    # A manual declaration survives the entity reporting home: the entity
    # can add the declaration but never revoke a manual 'on'.
    coordinator.start_away_mode()
    hass.states.async_set("person.max", "not_home")
    coordinator._sync_away_entity()
    assert coordinator.away_mode is True
    hass.states.async_set("person.max", "home")
    coordinator._sync_away_entity()
    assert coordinator.away_mode is True
    coordinator.stop_away_mode()
    assert coordinator.away_mode is False

    # Unknown/unavailable states never change the flag.
    hass.states.async_set("person.max", "unavailable")
    coordinator._sync_away_entity()
    assert coordinator._away_entity is False
    assert coordinator.away_mode is False


async def test_away_entity_option_change_clears_stale_flag(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    entry = _entry(options={"away_entity": "person.max"})
    coordinator = _coordinator(hass, entry)
    hass.states.async_set("person.max", "not_home")
    coordinator._sync_away_entity()
    _away_entity_confirmed(coordinator)
    coordinator._sync_away_entity()
    assert coordinator.away_mode is True

    # Clearing the option must not leave the entity flag holding the mode on.
    entry.options = {}
    coordinator._sync_away_entity()
    assert coordinator.away_mode is False


async def test_away_entity_debounce_resets_on_presence_flap(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    entry = _entry(options={"away_entity": "person.max"})
    coordinator = _coordinator(hass, entry)

    # Repeated short absences never accumulate into an activation.
    for _ in range(3):
        hass.states.async_set("person.max", "not_home")
        coordinator._sync_away_entity()
        hass.states.async_set("person.max", "home")
        coordinator._sync_away_entity()
    assert coordinator.away_mode is False
    assert coordinator._away_entity is False

    # Unknown/unavailable breaks the streak as well.
    hass.states.async_set("person.max", "not_home")
    coordinator._sync_away_entity()
    hass.states.async_set("person.max", "unavailable")
    coordinator._sync_away_entity()
    hass.states.async_set("person.max", "not_home")
    coordinator._sync_away_entity()
    assert coordinator.away_mode is False
    _away_entity_confirmed(coordinator)
    coordinator._sync_away_entity()
    assert coordinator.away_mode is True


async def test_away_entity_binary_sensor_off_is_not_absence(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    entry = _entry(options={"away_entity": "binary_sensor.motion"})
    coordinator = _coordinator(hass, entry)
    hass.states.async_set("binary_sensor.motion", "off")

    coordinator._sync_away_entity()
    _away_entity_confirmed(coordinator)
    coordinator._sync_away_entity()

    # 'off' only means "no motion detected" — normal while people are home.
    assert coordinator._away_entity is False
    assert coordinator.away_mode is False


async def test_away_entity_zone_names_count_as_absence(tmp_path):
    """person/device_tracker zone states (e.g. 'Arbeit') are absences.

    Same rule as the calibration labeler: any valid state other than
    'home' means the person is not home.
    """
    hass = HomeAssistant(str(tmp_path))
    entry = _entry(options={"away_entity": "device_tracker.phone"})
    coordinator = _coordinator(hass, entry)
    hass.states.async_set("device_tracker.phone", "home")
    coordinator._sync_away_entity()
    assert coordinator.away_mode is False

    hass.states.async_set("device_tracker.phone", "Arbeit")
    coordinator._sync_away_entity()
    assert coordinator.away_mode is False
    _away_entity_confirmed(coordinator)
    coordinator._sync_away_entity()
    assert coordinator.away_mode is True

    # A person entity reporting a zone name behaves identically.
    entry2 = _entry(options={"away_entity": "person.max"})
    coordinator2 = _coordinator(hass, entry2)
    hass.states.async_set("person.max", "home")
    coordinator2._sync_away_entity()
    hass.states.async_set("person.max", "not_home")
    coordinator2._sync_away_entity()
    _away_entity_confirmed(coordinator2)
    coordinator2._sync_away_entity()
    assert coordinator2.away_mode is True


async def test_away_entity_switch_on_declares_after_debounce(tmp_path):
    """switch/input_boolean helpers declare absence with 'on'.

    The helper is an active declaration (an 'away_mode' toggle is on while
    away); its resting 'off' state must never start away learning.
    """
    hass = HomeAssistant(str(tmp_path))
    entry = _entry(options={"away_entity": "switch.nobody_home"})
    coordinator = _coordinator(hass, entry)
    hass.states.async_set("switch.nobody_home", "off")

    coordinator._sync_away_entity()
    _away_entity_confirmed(coordinator)
    coordinator._sync_away_entity()
    assert coordinator.away_mode is False

    hass.states.async_set("switch.nobody_home", "on")
    coordinator._sync_away_entity()
    assert coordinator.away_mode is False
    _away_entity_confirmed(coordinator)
    coordinator._sync_away_entity()
    assert coordinator.away_mode is True

    hass.states.async_set("switch.nobody_home", "off")
    coordinator._sync_away_entity()
    assert coordinator.away_mode is False


async def test_adaptive_baseline_option_extends_baseline_in_band(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    entry = _entry(options={"adaptive_baseline": True})
    coordinator = _coordinator(hass, entry)
    model = coordinator._model_for("kitchen")
    model.request_capture("empty")
    for _ in range(model.min_baseline):
        model.update(0.1, eligible=True)
    model.complete_capture()
    baseline_size = len(model._baseline)

    in_band = RoomState("kitchen", 0.105, "clear", "heuristic", 3, 0.9, None, ())
    for _ in range(10):
        coordinator._apply_room_models({"kitchen": in_band}, eligible=True)
    assert len(model._baseline) == baseline_size + 10

    # Occupied-scale samples are never absorbed into the empty baseline.
    high = RoomState("kitchen", 0.9, "occupied", "heuristic", 3, 0.9, None, ())
    for _ in range(10):
        coordinator._apply_room_models({"kitchen": high}, eligible=True)
    assert len(model._baseline) == baseline_size + 10


async def test_adaptive_baseline_off_by_default(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    coordinator = _coordinator(hass, _entry())
    model = coordinator._model_for("kitchen")
    model.request_capture("empty")
    for _ in range(model.min_baseline):
        model.update(0.1, eligible=True)
    model.complete_capture()
    baseline_size = len(model._baseline)

    raw = RoomState("kitchen", 0.105, "clear", "heuristic", 3, 0.9, None, ())
    for _ in range(10):
        coordinator._apply_room_models({"kitchen": raw}, eligible=True)
    assert len(model._baseline) == baseline_size


async def test_boundary_only_room_reports_low_confidence(tmp_path):
    # A room whose links all cross boundaries (flur/badezimmer-style) gets
    # a real score but only boundary evidence, so confidence drops to low.
    from custom_components.threadsense.core.model import RoomPresenceModel

    hass = HomeAssistant(str(tmp_path))
    entry = _entry(data={"room_areas": ["kitchen"]})
    coordinator = _coordinator(hass, entry)

    model = RoomPresenceModel("kitchen", min_baseline=4, baseline_window=8,
                              on_polls=0, off_hold_seconds=0)
    model.request_capture("empty")
    for _ in range(4):
        model.update(0.1, eligible=True)
    model.complete_capture()
    coordinator.room_models["kitchen"] = model

    coordinator._last_link_rooms = {"matter-1:a": "kitchen"}
    coordinator._link_signals = {"matter-1:a": {"link_scope": "inter_room"}}
    raw = RoomState("kitchen", 0.9, "occupied", "heuristic", 1, 0.9, None, ())

    rooms = coordinator._apply_room_models({"kitchen": raw}, eligible=True)
    assert rooms["kitchen"].probability is not None
    assert rooms["kitchen"].confidence == "low"
    assert "no_intra_room_links" in rooms["kitchen"].evidence

    coordinator._link_signals["matter-1:a"]["link_scope"] = "intra_room"
    rooms = coordinator._apply_room_models({"kitchen": raw}, eligible=True)
    assert rooms["kitchen"].confidence.startswith("heuristic_")


async def test_calibration_labeler_seed_discards_transition_artifacts(tmp_path):
    """States already current at startup are not transitions.

    A person seeded ``not_home`` plus an activity sensor already ``on`` must
    not look like motion during a declared absence: that would emit a
    phantom ``invalidate`` and block EMPTY labels for ``source_block``.
    """
    hass = HomeAssistant(str(tmp_path))
    entry = _entry(options={"calibration_sources": {
        "home_presence": ["person.max"],
        "alarm": "alarm.home",
        "room_activity": {"kitchen": ["binary_sensor.kitchen_motion"]},
    }})
    coordinator = _coordinator(hass, entry)
    hass.states.async_set("person.max", "not_home")
    hass.states.async_set("alarm.home", "disarmed")
    hass.states.async_set("binary_sensor.kitchen_motion", "on")

    await coordinator._ensure_calibration_labeler()

    labeler = coordinator._labeler
    assert labeler.drain_events() == []
    assert labeler._away_contradicted is False
    assert labeler._blocked_until is None
    # The seeded absence itself is still reflected: labels stay conservative.
    decision = labeler.label("kitchen", dt_util.utcnow())
    assert decision.reason in {"transition_guard", "away_pending"}


async def test_calibration_sample_recovers_from_backwards_clock(tmp_path, monkeypatch):
    """A wall-clock step backwards must not wedge a room's quarantine."""
    from datetime import datetime, timedelta, timezone

    hass = HomeAssistant(str(tmp_path))
    coordinator = _coordinator(hass, _entry())
    now = [datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)]
    monkeypatch.setattr(dt_util, "utcnow", lambda: now[0])

    coordinator._calibration_sample("kitchen", None, 0.5)
    buffer = coordinator._buffers["kitchen"]

    now[0] -= timedelta(minutes=5)
    coordinator._calibration_sample("kitchen", None, 0.5)
    assert coordinator._buffers["kitchen"] is not buffer

    now[0] += timedelta(minutes=10)
    coordinator._calibration_sample("kitchen", None, 0.5)


async def test_feed_capture_coverage_tracks_reported_links(tmp_path):
    """Feed captures have no update counter; coverage = rows still reported."""
    hass = HomeAssistant(str(tmp_path))
    entry = _entry(data={"source": "thread_neighbor_feed",
                         "diagnostics_url": "http://feed.local/feed.json",
                         "room_areas": ["kitchen"]})
    coordinator = _coordinator(hass, entry)
    coordinator._last_link_rooms = {"observer:tok": "kitchen"}
    coordinator.links["observer:tok"] = SimpleNamespace()

    session = coordinator._start_capture_session("kitchen", "empty")
    assert session["link_ids"] == {"observer:tok": True}
    assert session["link_updates"] == {}

    # Not yet reported during this session: uncovered.
    coordinator._link_signals["observer:tok"] = {"last_poll_ok": False}
    assert coordinator._capture_coverage("kitchen", session) == (0, 1)

    # Reported on one poll: covered for the rest of the session.
    coordinator._link_signals["observer:tok"] = {"last_poll_ok": True}
    assert coordinator._capture_coverage("kitchen", session) == (1, 1)
    coordinator._link_signals["observer:tok"] = {"last_poll_ok": False}
    assert coordinator._capture_coverage("kitchen", session) == (1, 1)

    # A link dropped mid-session can never report again: excluded entirely.
    coordinator.links.pop("observer:tok")
    assert coordinator._capture_coverage("kitchen", session) == (0, 0)


async def test_away_switch_off_silences_entity_until_presence_returns(tmp_path):
    """Manual 'off' must work when only the away entity holds the mode on.

    The switch shows the combined away state; turning it off suppresses the
    entity half until the entity reports a non-absence state again, so a
    stale ``not_home`` cannot silently re-arm away learning — while a real
    return followed by a new absence still declares away mode normally.
    """
    hass = HomeAssistant(str(tmp_path))
    entry = _entry(options={"away_entity": "person.max"})
    coordinator = _coordinator(hass, entry)
    hass.states.async_set("person.max", "not_home")
    coordinator._sync_away_entity()
    _away_entity_confirmed(coordinator)
    coordinator._sync_away_entity()
    assert coordinator.away_mode is True

    coordinator.stop_away_mode()
    assert coordinator.away_mode is False
    assert coordinator._away_entity_suppressed is True
    # The stale absence must not re-arm the mode on later polls.
    coordinator._sync_away_entity()
    _away_entity_confirmed(coordinator)
    coordinator._sync_away_entity()
    assert coordinator.away_mode is False

    # Presence lifts the suppression; a new absence streak works again.
    hass.states.async_set("person.max", "home")
    coordinator._sync_away_entity()
    assert coordinator._away_entity_suppressed is False
    hass.states.async_set("person.max", "not_home")
    coordinator._sync_away_entity()
    _away_entity_confirmed(coordinator)
    coordinator._sync_away_entity()
    assert coordinator.away_mode is True


async def test_raw_export_rotates_old_files(tmp_path, monkeypatch):
    """Only the newest few per-entry exports survive; other entries untouched."""
    import os

    import custom_components.threadsense.coordinator as coordinator_module
    from custom_components.threadsense.coordinator import RAW_EXPORT_KEEP_FILES

    hass = HomeAssistant(str(tmp_path))
    coordinator = _coordinator(hass, _entry(entry_id="rot1"))
    other = _coordinator(hass, _entry(entry_id="rot2"))
    config_dir = os.path.join(str(tmp_path), "exports")
    os.makedirs(config_dir, exist_ok=True)
    monkeypatch.setattr(coordinator_module, "EXPORT_DIR", config_dir)

    def _touch(name, mtime):
        path = os.path.join(config_dir, name)
        with open(path, "w") as handle:
            handle.write("{}\n")
        os.utime(path, (mtime, mtime))

    for i in range(RAW_EXPORT_KEEP_FILES + 2):
        _touch(f"threadsense_raw_rot1_2020010{i}T000000Z.jsonl",
               1_577_000_000 + i)
    _touch("threadsense_raw_rot2_20200101T000000Z.jsonl", 1_577_000_000)

    result = await coordinator.async_export_raw_samples()

    remaining = sorted(n for n in os.listdir(config_dir)
                       if n.startswith("threadsense_raw_rot1_"))
    assert len(remaining) == RAW_EXPORT_KEEP_FILES
    assert os.path.basename(result["path"]) in remaining
    # The other entry's export is not this coordinator's business.
    assert os.path.exists(
        os.path.join(config_dir, "threadsense_raw_rot2_20200101T000000Z.jsonl"))
    # Sanity: the coordinator's own method works for the second entry too.
    assert (await other.async_export_raw_samples())["records"] == 0


async def test_raw_export_writes_local_and_static_targets(tmp_path, monkeypatch):
    """With <config>/www present the export lands in both download targets."""
    import json
    import os

    import custom_components.threadsense.coordinator as coordinator_module

    hass = HomeAssistant(str(tmp_path))
    www = tmp_path / "www"
    www.mkdir()
    coordinator = _coordinator(hass, _entry(entry_id="dual1"))
    static_dir = tmp_path / "static_exports"
    monkeypatch.setattr(coordinator_module, "EXPORT_DIR", str(static_dir))

    result = await coordinator.async_export_raw_samples()

    assert any(u.startswith("/local/threadsense_exports/")
               for u in result["urls"])
    assert any(u.startswith("/threadsense_static/exports/")
               for u in result["urls"])
    local_dir = www / "threadsense_exports"
    local_names = set(os.listdir(local_dir))
    assert local_names == set(os.listdir(static_dir))
    assert len(local_names) == 1
    filename = local_names.pop()
    # Both copies are valid JSONL with the meta header first.
    for directory in (local_dir, static_dir):
        with open(directory / filename) as handle:
            meta = json.loads(handle.readline())
            assert meta["_meta"]["entry_id"] == "dual1"


async def test_raw_export_survives_one_broken_target(tmp_path, monkeypatch):
    """A failing export directory must not lose the other download URL."""
    import os

    import custom_components.threadsense.coordinator as coordinator_module

    hass = HomeAssistant(str(tmp_path))
    www = tmp_path / "www"
    www.mkdir()
    coordinator = _coordinator(hass, _entry(entry_id="dual2"))
    # A path that can never be created: a regular file blocks makedirs.
    blocker = tmp_path / "blocker"
    blocker.write_text("x")
    monkeypatch.setattr(coordinator_module, "EXPORT_DIR",
                        str(blocker / "exports"))

    result = await coordinator.async_export_raw_samples()

    assert result["warnings"], "broken target should be reported"
    assert result["urls"][0].startswith("/local/threadsense_exports/")
    assert (www / "threadsense_exports").is_dir()


async def test_registered_services_accept_service_call(tmp_path):
    """Regression: HA invokes handlers with a ServiceCall only.

    Registering ``_async_set_options``/``_async_export_raw_samples``
    directly broke both services with
    ``missing 1 required positional argument: 'call'``, and sync
    ``lambda`` wrappers returned unawaited coroutines — every service
    silently did nothing.
    """
    import custom_components.threadsense as threadsense
    from homeassistant.core import HassJobType

    hass = HomeAssistant(str(tmp_path))
    threadsense._async_register_services(hass)
    services = hass.services._services["threadsense"]
    # Every handler must be a coroutine-function job; a sync lambda would
    # be a callback job whose returned coroutine HA never awaits.
    for name, service in services.items():
        assert service.job.job_type is HassJobType.Coroutinefunction, name
    # No config entries: both handlers must still run without raising.
    # A bare HomeAssistant() has no config-entry registry; stub the lookup.
    hass.config_entries = SimpleNamespace(async_entries=lambda domain: [])
    await hass.services.async_call(
        "threadsense", "set_options", {"scan_interval": 10}, blocking=True)
    response = await hass.services.async_call(
        "threadsense", "export_raw_samples", {}, blocking=True,
        return_response=True)
    # A dict response proves the coroutine was actually awaited.
    assert response == {"files": [], "errors": []}
