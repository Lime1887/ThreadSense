"""Neighbor-feed HTTP fetch: size cap, redirects, link cap, bounded state. No real network."""
import json
from types import SimpleNamespace

from homeassistant.core import HomeAssistant

from custom_components.threadsense import coordinator as coordinator_module
from custom_components.threadsense.coordinator import (MAX_FEED_BYTES, MAX_FEED_LINKS,
                                                       ThreadSenseCoordinator)


def _feed(n_links=1, prefix="aa"):
    return [{"ObserverId": "node-1", "NeighborTable": [
        {"ExtAddress": f"{prefix}{i}", "LastRssi": -60, "AverageRssi": -61, "LQI": 3, "Age": 2}
        for i in range(n_links)]}]


class _FakeContent:
    """Streams the body in small chunks, like a real network response."""

    def __init__(self, body: bytes, chunk: int):
        self._body = body
        self._chunk = chunk
        self.bytes_read = 0

    async def iter_chunked(self, n):
        step = min(n, self._chunk)
        for start in range(0, len(self._body), step):
            piece = self._body[start:start + step]
            self.bytes_read += len(piece)
            yield piece


class _FakeResponse:
    def __init__(self, body: bytes, status=200, chunk=7):
        self.status = status
        self.request_info = SimpleNamespace(real_url="http://feed.local/feed.json")
        self.content = _FakeContent(body, chunk)

    def raise_for_status(self):
        return None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Calls(list):
    """List of allow_redirects flags that also records request headers."""

    def __init__(self):
        super().__init__()
        self.headers = []


def _feed_coordinator(tmp_path, monkeypatch, responses, entry_data=None):
    """``responses``: one body (bytes) / response, or a list served in order."""
    queue = list(responses) if isinstance(responses, list) else [responses]
    calls = _Calls()

    def get(url, timeout=None, allow_redirects=True, headers=None):
        calls.append(allow_redirects)
        calls.headers.append(headers)
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        return item if isinstance(item, _FakeResponse) else _FakeResponse(item)

    monkeypatch.setattr(coordinator_module, "async_get_clientsession",
                        lambda hass: SimpleNamespace(get=get))
    # Keep export files out of the real integration www tree during tests.
    monkeypatch.setattr(coordinator_module, "EXPORT_DIR",
                        tmp_path / "exports")
    data = {"source": "thread_neighbor_feed",
            "diagnostics_url": "http://feed.local/feed.json",
            "scan_interval": 5, "occupied_threshold": 0.55}
    data.update(entry_data or {})
    entry = SimpleNamespace(entry_id="entry1", title="ThreadSense",
                            data=data,
                            options={}, async_on_unload=lambda _cb: None)
    coordinator = ThreadSenseCoordinator(HomeAssistant(str(tmp_path)), entry)
    coordinator._models_loaded = True
    return coordinator, calls


async def test_feed_split_across_many_chunks_is_read_whole(tmp_path, monkeypatch):
    body = json.dumps(_feed(3)).encode()
    coordinator, calls = _feed_coordinator(tmp_path, monkeypatch, _FakeResponse(body, chunk=5))
    data = await coordinator._async_update_data()
    assert data["status"] == "measured"
    assert len(data["links"]) == 3
    assert calls == [False]  # redirects are never followed


async def test_oversized_feed_stops_reading_at_the_cap(tmp_path, monkeypatch):
    response = _FakeResponse(b" " * (MAX_FEED_BYTES * 3), chunk=64 * 1024)
    coordinator, _ = _feed_coordinator(tmp_path, monkeypatch, response)
    data = await coordinator._async_update_data()
    assert data["status"] == "source_unavailable"
    assert "exceeds" in data["diagnostic"]
    assert response.content.bytes_read <= MAX_FEED_BYTES + 64 * 1024


async def test_redirect_is_not_followed(tmp_path, monkeypatch):
    coordinator, _ = _feed_coordinator(tmp_path, monkeypatch, _FakeResponse(b"", status=302))
    data = await coordinator._async_update_data()
    assert data["status"] == "source_unavailable"


async def test_invalid_json_and_bad_encoding_report_unavailable(tmp_path, monkeypatch):
    for body in (b"not json", b"\xff\xfe\x00garbage"):
        coordinator, _ = _feed_coordinator(tmp_path, monkeypatch, body)
        data = await coordinator._async_update_data()
        assert data["status"] == "source_unavailable", body


async def test_feed_with_too_many_links_is_refused(tmp_path, monkeypatch):
    body = json.dumps(_feed(MAX_FEED_LINKS + 1)).encode()
    coordinator, _ = _feed_coordinator(tmp_path, monkeypatch, body)
    data = await coordinator._async_update_data()
    assert data["status"] == "source_unavailable"
    assert coordinator.processor.tracked_links == 0


async def test_malformed_feed_payload_reports_unavailable(tmp_path, monkeypatch):
    coordinator, _ = _feed_coordinator(tmp_path, monkeypatch, json.dumps(_feed()).encode())

    def boom(payload):
        raise ValueError("malformed")

    monkeypatch.setattr(coordinator_module, "parse_feed_payload", boom)
    data = await coordinator._async_update_data()
    assert data["status"] == "source_unavailable"
    assert "malformed" in data["diagnostic"]


def test_valid_feed_url_requires_a_parseable_http_url():
    from custom_components.threadsense.config_flow import valid_feed_url
    assert valid_feed_url("http://feed.local/feed.json")
    assert valid_feed_url("https://192.168.1.10:8080/feed")
    for bad in ("", "http://", "https://?x", "ftp://host/x", None, 42):
        assert not valid_feed_url(bad), bad


async def test_invalid_feed_url_reports_unavailable_without_request(tmp_path, monkeypatch):
    coordinator, calls = _feed_coordinator(tmp_path, monkeypatch,
                                           _FakeResponse(b"{}", chunk=5))
    coordinator.entry.data["diagnostics_url"] = "http://"
    data = await coordinator._async_update_data()
    assert data["status"] == "source_unavailable"
    assert calls == []  # no HTTP request is attempted for a malformed URL


async def test_feed_token_is_sent_as_bearer_header(tmp_path, monkeypatch):
    body = json.dumps(_feed()).encode()
    coordinator, calls = _feed_coordinator(
        tmp_path, monkeypatch, body, entry_data={"feed_token": "  s3cret  "})
    data = await coordinator._async_update_data()
    assert data["status"] == "measured"
    assert calls.headers == [{"Authorization": "Bearer s3cret"}]
    # The token travels in the header only — never inside the feed URL.
    assert data["feed_url"] == "http://feed.local/feed.json"


async def test_feed_without_token_sends_no_auth_header(tmp_path, monkeypatch):
    body = json.dumps(_feed()).encode()
    coordinator, calls = _feed_coordinator(tmp_path, monkeypatch, body)
    await coordinator._async_update_data()
    assert calls.headers == [None]


async def test_feed_token_option_overrides_stale_data(tmp_path, monkeypatch):
    body = json.dumps(_feed()).encode()
    coordinator, calls = _feed_coordinator(
        tmp_path, monkeypatch, body, entry_data={"feed_token": "old"})
    coordinator.entry.options = {"feed_token": "new"}
    await coordinator._async_update_data()
    assert calls.headers == [{"Authorization": "Bearer new"}]


async def test_raw_recording_buffers_samples_only_when_enabled(tmp_path, monkeypatch):
    body = json.dumps(_feed(2)).encode()
    coordinator, _ = _feed_coordinator(tmp_path, monkeypatch, body,
                                     entry_data={"record_raw": True})
    await coordinator._async_update_data()
    samples = [r for r in coordinator._raw_records if "kind" not in r]
    assert len(samples) == 2  # one record per neighbor row


async def test_raw_recording_off_by_default(tmp_path, monkeypatch):
    body = json.dumps(_feed(2)).encode()
    coordinator, _ = _feed_coordinator(tmp_path, monkeypatch, body)
    await coordinator._async_update_data()
    assert len(coordinator._raw_records) == 0


async def test_raw_export_writes_jsonl_with_meta(tmp_path, monkeypatch):
    body = json.dumps(_feed(2)).encode()
    coordinator, _ = _feed_coordinator(tmp_path, monkeypatch, body,
                                     entry_data={"record_raw": True})
    await coordinator._async_update_data()
    result = await coordinator.async_export_raw_samples()
    assert result["records"] == len(coordinator._raw_records) > 0
    from pathlib import Path
    lines = Path(result["path"]).read_text(encoding="utf-8").splitlines()
    meta = json.loads(lines[0])["_meta"]
    assert meta["kind"] == "threadsense_raw_export"
    assert meta["model_version"]
    assert meta["options"]["record_raw"] is True
    assert "sample" in meta["record_kinds"]
    records = [json.loads(line) for line in lines[1:]]
    assert len(records) == result["records"]
    samples = [r for r in records if "kind" not in r]
    assert len(samples) == 2
    assert all(r["link"].startswith("node-1:") for r in samples)
    assert all("rssi" in r and "lqi" in r and "t" in r for r in samples)
    # Context lines mark themselves with a kind; sys carries away-mode flags.
    kinds = {r.get("kind") for r in records if "kind" in r}
    assert "sys" in kinds
    sys_rec = next(r for r in records if r.get("kind") == "sys")
    assert "away_mode" in sys_rec


async def test_raw_export_uses_dedicated_download_url(tmp_path, monkeypatch):
    body = json.dumps(_feed(1)).encode()
    coordinator, _ = _feed_coordinator(tmp_path, monkeypatch, body,
                                     entry_data={"record_raw": True})
    await coordinator._async_update_data()
    result = await coordinator.async_export_raw_samples()
    # Served through the same static route as panel.js — the only HTTP path
    # guaranteed present on every HA release.
    assert result["url"].startswith("/threadsense_static/exports/threadsense_raw_")
    assert result["path"].startswith(str(tmp_path / "exports"))


async def test_churning_link_ids_do_not_grow_state_without_bound(tmp_path, monkeypatch):
    # Every poll invents brand-new neighbor ids.
    bodies = [json.dumps(_feed(20, prefix=f"p{poll}-")).encode() for poll in range(30)]
    coordinator, _ = _feed_coordinator(tmp_path, monkeypatch, bodies)
    for _ in range(30):
        await coordinator._async_update_data()
    # Only links still inside the miss grace period are kept (LINK_MISS_LIMIT polls).
    assert coordinator.processor.tracked_links <= 20 * coordinator_module.LINK_MISS_LIMIT
    assert len(coordinator.links) <= 20 * coordinator_module.LINK_MISS_LIMIT
