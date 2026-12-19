"""Security-hardening regression tests.

Covers the audit fixes: mutating services are admin-gated, the quality
sensor no longer exposes ``diagnostics_url``, an ``http://`` feed URL
combined with a feed token surfaces a cleartext warning, and raw export
files get TTL/purge hygiene on the unauthenticated static routes.
"""
from types import SimpleNamespace

import pytest
from homeassistant.core import Context, HomeAssistant, HassJobType
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ServiceValidationError, Unauthorized

import custom_components.threadsense as threadsense
import custom_components.threadsense.config_flow as config_flow_module
from custom_components.threadsense.config_flow import (
    ThreadSenseConfigFlow,
    ThreadSenseOptionsFlow,
    insecure_feed_token_url,
)
from custom_components.threadsense.sensor import ThreadSenseQualitySensor


def _hass(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    threadsense._async_register_services(hass)
    return hass


def _user_lookup(is_admin):
    async def _get_user(user_id):
        if user_id != "user-1":
            return None
        return SimpleNamespace(is_admin=is_admin)

    return _get_user


_ADMIN_CASES = [
    ("mark_room_empty", {"room_id": "kitchen", "duration": 5}),
    ("mark_room_occupied", {"room_id": "kitchen", "duration": 5}),
    ("teach_room", {"room_id": "kitchen", "label": "empty"}),
    ("set_options", {"scan_interval": 10}),
    ("export_raw_samples", {}),
    ("purge_raw_exports", {}),
]


async def test_all_mutating_services_are_coroutine_jobs(tmp_path):
    hass = _hass(tmp_path)
    services = hass.services._services["threadsense"]
    for name in ("mark_room_empty", "mark_room_occupied", "teach_room",
                 "set_options", "export_raw_samples", "purge_raw_exports"):
        assert name in services
        assert services[name].job.job_type is HassJobType.Coroutinefunction, name


@pytest.mark.parametrize("service,data", _ADMIN_CASES)
async def test_mutating_services_reject_non_admin_users(tmp_path, service, data):
    """A named non-admin user must not reach any mutating handler."""
    hass = _hass(tmp_path)
    hass.auth = SimpleNamespace(async_get_user=_user_lookup(False))
    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            "threadsense", service, data, blocking=True,
            context=Context(user_id="user-1"))


@pytest.mark.parametrize("service,data", _ADMIN_CASES)
async def test_mutating_services_allow_admin_users(tmp_path, service, data):
    """Admins pass the gate; handlers then run (or reject on merits)."""
    hass = _hass(tmp_path)
    hass.auth = SimpleNamespace(async_get_user=_user_lookup(True))
    # A bare HomeAssistant() has no config-entry registry; stub the lookup
    # like tests/test_integration.py does.
    hass.config_entries = SimpleNamespace(async_entries=lambda domain: [])
    context = Context(user_id="user-1")
    if service == "teach_room":
        # No coordinators know the room: the handler itself rejects with a
        # ServiceValidationError — proof the admin gate let it through.
        with pytest.raises(ServiceValidationError):
            await hass.services.async_call(
                "threadsense", service, data, blocking=True, context=context)
        return
    response = await hass.services.async_call(
        "threadsense", service, data, blocking=True, context=context,
        return_response=service == "export_raw_samples")
    if service == "export_raw_samples":
        assert response == {"files": [], "errors": []}


async def test_export_still_works_without_user_context(tmp_path):
    """Internal/service calls without a user id keep working (HA semantics)."""
    hass = _hass(tmp_path)
    hass.config_entries = SimpleNamespace(async_entries=lambda domain: [])
    response = await hass.services.async_call(
        "threadsense", "export_raw_samples", {}, blocking=True,
        return_response=True)
    assert response == {"files": [], "errors": []}


def _quality_sensor():
    entry = SimpleNamespace(
        entry_id="entry1",
        title="ThreadSense",
        data={"source": "thread_neighbor_feed",
              "diagnostics_url": "http://feed.local:8080/feed.json",
              "feed_token": "sekret"},
        options={},
    )
    coordinator = SimpleNamespace(
        data={"source": "thread_neighbor_feed", "status": "measured"},
        async_add_listener=lambda *_a, **_k: None,
    )
    return ThreadSenseQualitySensor(coordinator, entry)


def test_quality_sensor_hides_diagnostics_url():
    attrs = _quality_sensor().extra_state_attributes
    assert "diagnostics_url" not in attrs
    # Presence booleans stay: they do not disclose the endpoint.
    assert attrs["feed_token_set"] is True


def test_insecure_feed_token_url_detection():
    assert insecure_feed_token_url("http://feed.local/feed.json", "tok")
    assert insecure_feed_token_url("http://feed.local/feed.json", "  tok  ")
    assert not insecure_feed_token_url("https://feed.local/feed.json", "tok")
    assert not insecure_feed_token_url("http://feed.local/feed.json", "")
    assert not insecure_feed_token_url("http://feed.local/feed.json", None)
    assert not insecure_feed_token_url("", "tok")
    assert not insecure_feed_token_url("not a url", "tok")


def _config_flow():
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
    return flow


def _warn_spy(monkeypatch):
    """Record only calls that actually produce the cleartext warning."""
    warnings = []
    real = config_flow_module.warn_insecure_feed_token

    def spy(hass, url, token):
        result = real(hass, url, token)
        if result:
            warnings.append((url, token))
        return result

    monkeypatch.setattr(config_flow_module, "warn_insecure_feed_token", spy)
    return warnings


async def test_config_flow_warns_on_http_feed_with_token(monkeypatch):
    """http+token still creates the entry but surfaces the warning."""
    warnings = _warn_spy(monkeypatch)
    flow = _config_flow()
    flow._pending_user = {"name": "ThreadSense",
                          "source": "thread_neighbor_feed"}
    created = await flow.async_step_details({
        "room_areas": [],
        "diagnostics_url": "http://feed.local:8080/feed.json",
        "feed_token": "s3cret",
        "link_rooms": "",
    })
    assert created["type"] is FlowResultType.CREATE_ENTRY
    assert created["data"]["feed_token"] == "s3cret"
    assert warnings == [("http://feed.local:8080/feed.json", "s3cret")]


async def test_config_flow_no_warning_for_https_or_open_feed(monkeypatch):
    warnings = _warn_spy(monkeypatch)
    flow = _config_flow()
    flow._pending_user = {"name": "ThreadSense",
                          "source": "thread_neighbor_feed"}
    created = await flow.async_step_details({
        "room_areas": [],
        "diagnostics_url": "https://feed.local/feed.json",
        "feed_token": "s3cret",
        "link_rooms": "",
    })
    assert created["type"] is FlowResultType.CREATE_ENTRY
    created2_flow = _config_flow()
    created2_flow._pending_user = {"name": "ThreadSense",
                                   "source": "thread_neighbor_feed"}
    created2 = await created2_flow.async_step_details({
        "room_areas": [],
        "diagnostics_url": "http://feed.local/feed.json",
        "link_rooms": "",
    })
    assert created2["type"] is FlowResultType.CREATE_ENTRY
    assert warnings == []


def _options_flow(entry):
    flow = ThreadSenseOptionsFlow()
    flow.hass = SimpleNamespace(
        data={},
        config_entries=SimpleNamespace(async_get_known_entry=lambda entry_id: entry),
    )
    flow.handler = entry.entry_id
    return flow


def _feed_entry(**overrides):
    data = {"source": "thread_neighbor_feed",
            "diagnostics_url": "http://feed.local/feed.json"}
    data.update(overrides.pop("data", {}))
    return SimpleNamespace(entry_id="entry1", title="ThreadSense",
                           data=data, options={}, **overrides)


async def test_options_flow_warns_on_http_feed_with_token(monkeypatch):
    warnings = _warn_spy(monkeypatch)
    flow = _options_flow(_feed_entry())
    shown = await flow.async_step_init({
        "diagnostics_url": "http://feed.local/feed.json",
        "feed_token": "tok",
        "link_rooms": "", "room_areas": [], "scan_interval": 5,
        "occupied_threshold": 0.55, "auto_baseline": False,
    })
    # Warning must not block the flow: it still advances to calibration.
    assert shown["type"] is FlowResultType.FORM
    assert shown["step_id"] == "calibration"
    assert warnings == [("http://feed.local/feed.json", "tok")]


def test_prune_raw_export_files_respects_age_and_pattern(tmp_path):
    import os
    import time

    from custom_components.threadsense import _prune_raw_export_files

    directory = tmp_path / "exports"
    directory.mkdir()
    fresh = directory / "threadsense_raw_e1_new.jsonl"
    fresh.write_text("{}\n")
    stale = directory / "threadsense_raw_e1_old.jsonl"
    stale.write_text("{}\n")
    old_time = time.time() - 7200
    os.utime(stale, (old_time, old_time))
    other = directory / "unrelated.json"
    other.write_text("{}")

    # TTL prune removes only the stale export file.
    assert _prune_raw_export_files([directory], 3600) == 1
    assert not stale.exists()
    assert fresh.exists()
    assert other.exists()

    # Full purge removes every export file regardless of age.
    assert _prune_raw_export_files([directory], None) == 1
    assert not fresh.exists()
    assert other.exists()
