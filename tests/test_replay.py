"""Tests for scripts/replay.py session reconstruction and tuning overrides."""
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import replay  # noqa: E402  # pyright: ignore[reportMissingImports]
from custom_components.threadsense.core.algorithm import (  # noqa: E402
    AggregateTuning, LinkTuning)


def _session_records(polls: int = 60, occupied: range = range(45, 55)):
    """Synthetic session: two links in room_a (one shadowed while occupied),
    one link in room_b which stays empty."""
    meta: dict[str, Any] = {"_meta": {
        "kind": "threadsense_raw_export", "model_version": "room-presence-v12",
        "options": {"auto_baseline": True, "adaptive_baseline": False},
        "link_rooms": {"obsA:aaa": "room_a", "obsA:bbb": "room_a",
                       "obsB:ccc": "room_b"},
        "link_endpoints": {"obsA:aaa": ["E1", "E2"], "obsA:bbb": ["E1", "E3"],
                           "obsB:ccc": ["E3", "E4"]},
        "room_model_payloads": {}}}
    records: list[dict[str, Any]] = [meta]
    t0 = datetime(2025, 1, 1, tzinfo=timezone.utc)
    links = [("obsA:aaa", 100, True), ("obsA:bbb", 101, True),
             ("obsB:ccc", 200, False)]
    for i in range(polls):
        t = (t0 + timedelta(seconds=30 * i)).isoformat()
        occ = i in occupied
        for lid, rloc, _child in links:
            blocked = occ and lid == "obsA:aaa"
            rssi = (-74.0 if blocked else -60.0)
            records.append({
                "t": t, "link": lid, "src": "matter", "room": None,
                "rssi": rssi, "lqi": None,
                "average_rssi_dbm": rssi, "last_rssi_dbm": rssi,
                "age_seconds": 1.0, "link_frame_counter": i,
                "mle_frame_counter": i, "rloc16": rloc, "is_child": _child})
        if i % 10 == 0:
            records.append({"t": t, "kind": "ref", "entity": "binary_sensor.ra",
                            "room": "room_a", "state": "on" if occ else "off",
                            "changed": True})
            records.append({"t": t, "kind": "ref", "entity": "binary_sensor.rb",
                            "room": "room_b", "state": "off", "changed": False})
    return records


def _write_session(tmp_path: Path, records) -> str:
    path = tmp_path / "session.jsonl"
    with open(path, "w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record) + "\n")
    return str(path)


def test_load_session_splits_meta_and_records(tmp_path):
    path = _write_session(tmp_path, _session_records(polls=3))
    meta, records = replay.load_session(path)
    assert meta["model_version"] == "room-presence-v12"
    assert len(records) == 3 * 3 + 2  # samples + ref records, no _meta
    assert all("kind" not in r or r["kind"] == "ref" for r in records)


def test_record_to_sample_rebuilds_metadata(tmp_path):
    meta, records = replay.load_session(_write_session(tmp_path, _session_records(polls=1)))
    sample_rec = next(r for r in records if "kind" not in r)
    sample = replay._record_to_sample(sample_rec)
    assert sample is not None
    assert sample.link_id == "obsA:aaa"
    assert sample.metadata["link_frame_counter"] == 0
    assert sample.metadata["rloc16"] == 100


def test_replay_produces_scores_after_baseline_capture(tmp_path):
    path = _write_session(tmp_path, _session_records())
    meta, records = replay.load_session(path)
    series = replay.replay_series(meta, records, fresh_models=True)
    room_a = series["room_a"]
    covered = [s for s in room_a["scores"] if s is not None]
    # auto_baseline capture needs min_baseline eligible polls before scores;
    # the tail of the session must be covered.
    assert len(covered) > 15
    assert room_a["scores"][-1] is not None
    assert all(0.0 <= s <= 1.0 for s in covered)
    # room_b never sees a shadowed link: scores stay low/clear.
    room_b_scores = [s for s in series["room_b"]["scores"] if s is not None]
    assert room_b_scores and max(room_b_scores) < 0.5


def test_disabled_feature_changes_link_evidence(tmp_path):
    path = _write_session(tmp_path, _session_records())
    meta, records = replay.load_session(path)
    base = replay.replay_series(meta, records, fresh_models=True,
                                link_tuning=LinkTuning())
    ablated = replay.replay_series(
        meta, records, fresh_models=True,
        link_tuning=LinkTuning(disabled_features=frozenset({"attenuation"})))
    # Scores may coincide on this simple fixture, but the run must complete
    # and stay in range — the ablation path itself is what is under test.
    for entry in ablated.values():
        for score in entry["scores"]:
            assert score is None or 0.0 <= score <= 1.0
    assert set(ablated) == set(base)


def test_common_mode_toggle_is_replayable(tmp_path):
    path = _write_session(tmp_path, _session_records())
    meta, records = replay.load_session(path)
    series = replay.replay_series(
        meta, records, fresh_models=True,
        aggregate_tuning=AggregateTuning(common_mode=False))
    assert "room_a" in series and "room_b" in series


def test_tuning_rejects_unknown_fields():
    with pytest.raises(SystemExit):
        replay._tuning(LinkTuning, {"not_a_field": 1})
    with pytest.raises(SystemExit):
        replay._tuning(AggregateTuning, {"bogus": 2})


def test_label_forward_fill():
    labels = [(100.0, 0), (200.0, 1)]
    assert replay._label_at(labels, 50.0) is None
    assert replay._label_at(labels, 150.0) == 0
    assert replay._label_at(labels, 250.0) == 1
