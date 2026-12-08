"""Regression tests for scripts/record_session.py export download."""
import importlib.util
import json
import urllib.request
from pathlib import Path

_TOOL_PATH = Path(__file__).resolve().parents[1] / "scripts" / "record_session.py"
_spec = importlib.util.spec_from_file_location("record_session", _TOOL_PATH)
record_session = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(record_session)


class _FakeResponse:
    def __init__(self, body: bytes):
        self._body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self) -> bytes:
        return self._body


def test_export_session_downloads_jsonl_without_json_preflight(monkeypatch):
    """The /local export is JSONL; a JSON-parsing GET would crash on it."""
    calls = []

    def fake_request(base, token, method, path, payload=None, timeout=15.0):
        calls.append((method, path))
        return 200, {"files": [{"path": "/config/www/x.jsonl",
                                "url": "/local/x.jsonl"}]}

    body = (json.dumps({"t": "2026-01-01T00:00:00+00:00", "link": "a:1"}) + "\n"
            + json.dumps({"t": "2026-01-01T00:00:05+00:00", "link": "a:2"})
            + "\n").encode()
    monkeypatch.setattr(record_session, "_request", fake_request)
    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda req, timeout=60: _FakeResponse(body))

    records = record_session._export_session("http://ha:8123", "tok", None)

    assert records == [
        {"t": "2026-01-01T00:00:00+00:00", "link": "a:1"},
        {"t": "2026-01-01T00:00:05+00:00", "link": "a:2"},
    ]
    # Only the service call may go through _request; the file itself must be
    # fetched as raw text, never parsed as one JSON document.
    assert calls == [("POST", "/api/services/threadsense/export_raw_samples")]
