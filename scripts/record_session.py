#!/usr/bin/env python3
"""Record a ThreadSense ground-truth session against a live Home Assistant.

Requires the ``record_raw`` option enabled on the ThreadSense config entry
so the coordinator buffers raw per-link samples; at the end of the session
this script calls the ``threadsense.export_raw_samples`` service, downloads
the JSONL it wrote, and merges it with reference-label records polled from
the HA entities given via ``--ref``.

Reference labels
----------------
Each ``--ref ENTITY_ID=ROOM_ID`` pair names a Home Assistant entity whose
state is treated as the room's ground truth while recording (e.g. a PIR or
mmWave binary sensor: ``on``/``off``, or an occupancy sensor). States are
polled every ``--interval`` seconds and stored as ``{"kind": "ref", ...}``
records. Replay joins them to room scores by timestamp.

Authentication uses a long-lived access token from ``HA_TOKEN`` (or
``--token``); the URL defaults to ``HA_URL`` or ``http://localhost:8123``.
The token is only sent to the configured HA host.

Usage::

    HA_TOKEN=... python3 scripts/record_session.py \
        --ref binary_sensor.living_room_motion=living_room \
        --duration 3600 --output sessions/living_room.jsonl

Press Ctrl-C to finish early; the export still runs on exit.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any


def _request(base: str, token: str, method: str, path: str,
             payload: dict[str, Any] | None = None, timeout: float = 15.0) -> tuple[int, Any]:
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        base.rstrip("/") + path, data=data, method=method,
        headers={"Authorization": f"Bearer {token}",
                 "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read()
            return resp.status, json.loads(body) if body else None
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")[:400]
        raise SystemExit(f"HA API {method} {path} failed: HTTP {exc.code} {detail}")
    except urllib.error.URLError as exc:
        raise SystemExit(f"HA API {method} {path} failed: {exc.reason}")


def _entity_state(base: str, token: str, entity_id: str) -> dict[str, Any] | None:
    status, state = _request(base, token, "GET", f"/api/states/{entity_id}")
    return state if status == 200 and isinstance(state, dict) else None


def _export_session(base: str, token: str, entry_id: str | None) -> list[dict[str, Any]]:
    """Trigger the export service and download the JSONL it produced."""
    payload: dict[str, Any] = {"return_response": True}
    if entry_id:
        payload["entry_id"] = entry_id
    status, response = _request(
        base, token, "POST", "/api/services/threadsense/export_raw_samples",
        payload)
    files = (response or {}).get("files") or []
    if not files:
        errors = (response or {}).get("errors") or []
        detail = "; ".join(f"{e.get('entry_id')}: {e.get('error')}"
                           for e in errors if isinstance(e, dict))
        raise SystemExit(
            "export_raw_samples returned no files"
            + (f" ({detail})" if detail else "")
            + " — is the integration loaded and the record_raw option enabled?")
    target = files[0]
    # The export is written to every available target; try each URL in
    # order so one broken static route cannot block the download.
    urls = target.get("urls") or ([target["url"]] if target.get("url") else [])
    if not urls:
        raise SystemExit(
            f"export wrote {target.get('path')} but it is not web-accessible; "
            "copy that file from the HA host instead")
    # The download itself is a plain GET of the JSONL text; _request cannot
    # be used here because it parses the body as a single JSON document.
    text = None
    last_error: Exception | None = None
    for url in urls:
        req = urllib.request.Request(base.rstrip("/") + url,
                                     headers={"Authorization": f"Bearer {token}"})
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                text = resp.read().decode("utf-8")
            break
        except (urllib.error.URLError, urllib.error.HTTPError, OSError) as exc:
            last_error = exc
    if text is None:
        raise SystemExit(
            f"export download failed for all URLs ({last_error}); "
            f"copy {target.get('path')} from the HA host instead")
    records: list[dict[str, Any]] = []
    for line in text.splitlines():
        line = line.strip()
        if line:
            records.append(json.loads(line))
    return records


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--url", default=os.environ.get("HA_URL",
                        "http://localhost:8123"),
                        help="Home Assistant base URL (env HA_URL)")
    parser.add_argument("--token", default=os.environ.get("HA_TOKEN"),
                        help="long-lived access token (env HA_TOKEN)")
    parser.add_argument("--ref", action="append", default=[],
                        metavar="ENTITY_ID=ROOM_ID",
                        help="reference-label entity and its room; repeatable")
    parser.add_argument("--interval", type=float, default=5.0,
                        help="reference poll interval in seconds (default 5)")
    parser.add_argument("--duration", type=float, default=None,
                        help="record for N seconds, then export (default: until Ctrl-C)")
    parser.add_argument("--entry", default=None,
                        help="config entry id when multiple ThreadSense entries exist")
    parser.add_argument("--output", required=True, help="output JSONL path")
    args = parser.parse_args()

    if not args.token:
        raise SystemExit("provide --token or set HA_TOKEN")
    refs = []
    for item in args.ref:
        if "=" not in item:
            raise SystemExit(f"--ref expects ENTITY_ID=ROOM_ID, got {item!r}")
        entity, room = item.split("=", 1)
        refs.append((entity.strip(), room.strip()))
    if not refs:
        print("warning: no --ref entities; session will contain raw samples "
              "and ctx/sys context only", file=sys.stderr)

    base, token = args.url, args.token
    status, _ = _request(base, token, "GET", "/api/")
    print(f"connected to {base}")

    ref_records: list[dict[str, Any]] = []
    last_states: dict[str, str] = {}
    deadline = time.monotonic() + args.duration if args.duration else None
    print(f"recording reference labels every {args.interval}s "
          f"({len(refs)} entities); press Ctrl-C to finish")
    try:
        while deadline is None or time.monotonic() < deadline:
            now = datetime.now(timezone.utc).isoformat()
            for entity, room in refs:
                state = _entity_state(base, token, entity)
                if state is None:
                    continue
                value = str(state.get("state"))
                # Only record transitions plus a heartbeat every ~60 polls
                # would lose absolute coverage; store every poll but mark
                # unchanged states so replay can downsample if needed.
                record = {"t": now, "kind": "ref", "entity": entity,
                          "room": room, "state": value,
                          "changed": value != last_states.get(entity)}
                last_states[entity] = value
                ref_records.append(record)
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print("\nstopping…")

    print("exporting buffered raw samples…")
    exported = _export_session(base, token, args.entry)
    meta = next((r for r in exported if isinstance(r, dict) and "_meta" in r), None)
    records = [r for r in exported if r is not meta]
    all_records = records + ref_records
    all_records.sort(key=lambda r: str(r.get("t", "")))

    out_dir = os.path.dirname(os.path.abspath(args.output))
    os.makedirs(out_dir, exist_ok=True)
    with open(args.output, "w", encoding="utf-8") as handle:
        if meta is not None:
            handle.write(json.dumps(meta, separators=(",", ":")) + "\n")
        for record in all_records:
            handle.write(json.dumps(record, separators=(",", ":"),
                                    default=str) + "\n")
    n_samples = sum(1 for r in records if "kind" not in r)
    print(f"wrote {args.output}: {len(records)} integration records "
          f"({n_samples} raw samples) + {len(ref_records)} reference polls")
    if n_samples == 0:
        print("warning: no raw samples were exported — check that record_raw "
              "is enabled and the session was long enough", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
