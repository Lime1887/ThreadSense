#!/usr/bin/env python3
"""Replay a recorded ThreadSense session through the sensing pipeline.

Reads a session JSONL produced by ``scripts/record_session.py`` (or the
``threadsense.export_raw_samples`` service), reconstructs the raw
``SignalSample`` stream, and runs it deterministically through
``LinkProcessor`` -> path grouping -> ``aggregate_links`` ->
``RoomPresenceModel``, emitting per-room score/label time series.

Reference labels come from ``kind: "ref"`` records (written by
``record_session.py --ref``); their state is forward-filled onto each poll
timestamp. States in ``--occupied-states`` count as occupied, states in
``--empty-states`` as clear; anything else (``unavailable``, ``unknown``,
...) is skipped for that room.

Calibration warm-start: when the export's ``_meta`` carries
``room_model_payloads`` (full ``RoomPresenceModel.to_dict()`` snapshots),
replay restores them via ``from_dict`` — a model whose persisted
``version`` differs from the current ``MODEL_VERSION`` recalibrates, which
mirrors a live upgrade. ``--fresh-models`` ignores the payloads.

Tuning overrides (for sweeps and ablations)::

    --link-tuning-json '{"deviation_floor": 4.0}'
    --aggregate-tuning-json '{"common_mode_min_links": 4}'
    --disable-feature attenuation      # repeatable; also: motion,
                                       # persistence, enhancement,
                                       # divergence
    --no-common-mode                   # disable leave-room-out rejection
    --ablate                           # run baseline + every single
                                       # feature/common-mode ablation and
                                       # print the AUC deltas

Known fidelity limits: link weights learned from captures and secondary
(extra) room assignments are not exported, so replay uses neutral weights
and the primary ``link_rooms`` mapping only; ``link_endpoints`` *is*
exported (added alongside this script) so A->B / B->A path grouping works.
``kind: "sys"`` records *are* honoured for ``away_mode`` — while the flag
is set, eligible samples feed ``learn_empty`` exactly like the live
coordinator — but ``common_mode`` carry-forward polls are not reproduced.
Exports recorded before that change replay with directed links as
singleton paths — breadth and corroboration will differ from live.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Iterable
from dataclasses import fields, replace
from datetime import UTC, datetime
from itertools import groupby
from typing import Any, overload

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from custom_components.threadsense.core.algorithm import (
    AggregateTuning,
    LinkProcessor,
    LinkTuning,
    aggregate_links,
)
from custom_components.threadsense.core.calibration_buffer import (
    BufferTuning,
    QuarantineBuffer,
    empty_bootstrap_satisfied,
    isolated_rooms,
)
from custom_components.threadsense.core.calibration_labels import (
    CalibrationLabeler,
    CalibrationSources,
)
from custom_components.threadsense.core.model import RoomPresenceModel
from custom_components.threadsense.core.samples import LinkState, SignalSample
from custom_components.threadsense.core.validation import compute_metrics, evaluate_room

DEFAULT_OCCUPIED_STATES = {"on", "occupied", "detected", "home", "person"}
DEFAULT_EMPTY_STATES = {"off", "clear", "none", "away", "unoccupied"}
ABLATION_FEATURES = ("attenuation", "motion", "persistence",
                     "enhancement", "divergence")

_SAMPLE_SKIP_KEYS = {"t", "link", "src", "room", "rssi", "lqi", "kind"}


def _parse_ts(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        ts = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    return ts


def load_session(path: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    meta: dict[str, Any] = {}
    records: list[dict[str, Any]] = []
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            record = json.loads(line)
            if "_meta" in record:
                meta = record["_meta"]
            else:
                records.append(record)
    return meta, records


def _record_to_sample(record: dict[str, Any]) -> SignalSample | None:
    ts = _parse_ts(record.get("t"))
    link = record.get("link")
    src = record.get("src")
    if ts is None or not isinstance(link, str) or not isinstance(src, str):
        return None
    rssi = record.get("rssi")
    lqi = record.get("lqi")
    if rssi is None and lqi is None:
        return None
    metadata = {k: v for k, v in record.items() if k not in _SAMPLE_SKIP_KEYS}
    # The parser flagged samples whose age exceeded its staleness bound;
    # the flag itself is not exported, so recompute it from age_seconds.
    age = metadata.get("age_seconds")
    flags = ("stale",) if isinstance(age, (int, float)) and age > 120 else ()
    try:
        return SignalSample(source_id=src, link_id=link, timestamp=ts,
                            rssi_dbm=rssi, lqi=lqi,
                            quality_flags=flags, metadata=metadata)
    except (TypeError, ValueError):
        return None


@overload
def _tuning(cls: type[LinkTuning], overrides: dict[str, Any] | None,
            disabled: frozenset[str] = frozenset()) -> LinkTuning: ...


@overload
def _tuning(cls: type[AggregateTuning], overrides: dict[str, Any] | None,
            disabled: frozenset[str] = frozenset()) -> AggregateTuning: ...


def _tuning(cls: type[LinkTuning | AggregateTuning],
            overrides: dict[str, Any] | None,
            disabled: frozenset[str] = frozenset()):
    base = (LinkTuning(disabled_features=disabled) if cls is LinkTuning
            else AggregateTuning())
    if not overrides:
        return base
    known = {f.name for f in fields(base)}
    bad = set(overrides) - known
    if bad:
        raise SystemExit(f"unknown {cls.__name__} fields: {sorted(bad)}")
    merged = {f.name: getattr(base, f.name) for f in fields(base)}
    merged.update(overrides)
    if cls is LinkTuning and disabled:
        merged["disabled_features"] = disabled
    return cls(**merged)


def _calibration_sources_from_dict(raw: dict[str, Any]) -> CalibrationSources:
    """Build CalibrationSources from the --calibration-sources JSON shape."""
    def room_map(key: str) -> dict[str, tuple[str, ...]]:
        out: dict[str, tuple[str, ...]] = {}
        source = raw.get(key)
        if isinstance(source, dict):
            for room, entities in source.items():
                if isinstance(entities, (list, tuple)):
                    cleaned = tuple(e for e in entities if isinstance(e, str))
                    if cleaned:
                        out[str(room)] = cleaned
        return out

    presence = raw.get("home_presence")
    alarm = raw.get("alarm")
    pet_rooms = raw.get("pet_access_rooms")
    return CalibrationSources(
        home_presence=tuple(e for e in presence if isinstance(e, str))
        if isinstance(presence, (list, tuple)) else (),
        alarm=alarm if isinstance(alarm, str) and alarm.strip() else None,
        room_activity=room_map("room_activity"),
        room_quiet_occupied=room_map("room_quiet_occupied"),
        room_doors=room_map("room_doors"),
        pets_present=bool(raw.get("pets_present", False)),
        pet_access_rooms=frozenset(str(r) for r in pet_rooms)
        if isinstance(pet_rooms, (list, tuple)) else frozenset())


def calibration_source_entity_ids(sources: CalibrationSources) -> set[str]:
    """Every entity id the labeler observes."""
    ids = set(sources.home_presence)
    if sources.alarm:
        ids.add(sources.alarm)
    for mapping in (sources.room_activity, sources.room_quiet_occupied,
                    sources.room_doors):
        for entities in mapping.values():
            ids.update(entities)
    return ids


def _buffer_tuning(overrides: dict[str, Any] | None) -> BufferTuning:
    base = BufferTuning()
    if not overrides:
        return base
    known = {f.name for f in fields(base)}
    bad = set(overrides) - known
    if bad:
        raise SystemExit(f"unknown BufferTuning fields: {sorted(bad)}")
    merged = {f.name: getattr(base, f.name) for f in fields(base)}
    merged.update(overrides)
    return BufferTuning(**merged)


def _calibration_setup(records: list[dict[str, Any]],
                       sources: CalibrationSources):
    """Return (labeler, observations, report) for one replay run.

    ``observations`` is the sorted list of ``(datetime, entity, state)`` drawn
    from records carrying ``entity``/``state``/``t`` (``kind: "ref"`` rows
    written by ``record_session.py --ref`` qualify; dedicated ``kind:
    "state"`` rows work too). Only entities configured as calibration
    sources are observed.
    """
    labeler = CalibrationLabeler(sources)
    source_ids = calibration_source_entity_ids(sources)
    observations: list[tuple[datetime, str, str]] = []
    for rec in records:
        entity = rec.get("entity")
        state = rec.get("state")
        ts = _parse_ts(rec.get("t"))
        if (isinstance(entity, str) and entity in source_ids
                and isinstance(state, str) and ts is not None):
            observations.append((ts, entity, state))
    observations.sort(key=lambda item: item[0])
    return labeler, observations, {"rooms": {}}


def _calibration_room_stats(report: dict[str, Any],
                            room_id: str) -> dict[str, Any]:
    return report["rooms"].setdefault(
        room_id, {"decisions": {}, "committed": {}, "rejected": {},
                  "bootstrap_satisfied": False})


def _calibration_poll(labeler, buffers, report, models, room_ids,
                      raw_rooms, ts, buffer_tuning, last_values):
    """One poll's worth of label -> buffer -> commit processing."""
    for room_id in room_ids:
        if room_id == "unassigned":
            continue
        model = models.get(room_id)
        if model is None or model.state == "capturing":
            continue
        raw = raw_rooms.get(room_id)
        value = raw.probability if raw is not None else None
        decision = labeler.label(room_id, ts)
        stats = _calibration_room_stats(report, room_id)
        stats["decisions"][decision.label] = (
            stats["decisions"].get(decision.label, 0) + 1)
        last_values[room_id] = value
        evidence = raw.link_evidence if raw is not None else None
        buffer = buffers.get(room_id)
        if buffer is None:
            buffer = buffers[room_id] = QuarantineBuffer(
                room_id, tuning=buffer_tuning)
        buffer.add(ts, decision, value, link_evidence=evidence or ())
    # Distribute drained labeler events, then commit ready windows.
    for event in labeler.drain_events():
        targets = (list(buffers) if event.room is None
                   else [event.room] if event.room in buffers else [])
        for rid in targets:
            if event.kind == "invalidate":
                buffers[rid].invalidate(event.label, event.reason or "invalidated")
            elif event.kind == "confirm":
                buffers[rid].confirm(event.label, event.at)
    if labeler.house_away:
        ranks: dict[str, float] = {}
        for rid, model in models.items():
            if rid == "unassigned" or not model.baseline_ready:
                continue
            value = last_values.get(rid)
            if value is None:
                continue
            from custom_components.threadsense.core.model import _rank
            ranks[rid] = _rank(list(model._baseline), float(value))
        for rid in isolated_rooms(ranks):
            buffer = buffers.get(rid)
            if buffer is not None:
                buffer.invalidate("empty", "isolated_room")
    for rid, buffer in list(buffers.items()):
        model = models.get(rid)
        if model is None or model.state == "capturing":
            continue
        boundary = (model.last_eval.get("decision_boundary")
                    if model.last_eval else None)
        try:
            windows = buffer.pop_ready(
                ts,
                empty_baseline=(list(model._baseline) if model._baseline else None),
                occupied_boundary=boundary,
                occupied_reference=(list(model._occupied)
                                    if model._occupied else None))
        except (TypeError, ValueError):
            continue
        stats = _calibration_room_stats(report, rid)
        stats["rejected"] = buffer.rejected
        stats["pending_windows"] = buffer.pending_windows
        windows_kept: list[Any] = []
        for window in windows:
            stats["committed"][window.label] = (
                stats["committed"].get(window.label, 0) + 1)
            if window.label == "empty":
                for value, links in zip(window.values, window.link_evidence):
                    model.learn_empty(value, link_evidence=links,
                                      source="auto_calibration")
            else:
                kind = "quiet" if window.label == "occupied_quiet" else "active"
                for value, links in zip(window.values, window.link_evidence):
                    model.learn_occupied(value, kind=kind, link_evidence=links)
            model.note_committed_window(window.label)
            windows_kept.append(window)
        stats["bootstrap_satisfied"] = empty_bootstrap_satisfied(windows_kept)
        stats["rejected"] = buffer.rejected


def replay_series(meta: dict[str, Any], records: list[dict[str, Any]], *,
                  link_tuning: LinkTuning | None = None,
                  aggregate_tuning: AggregateTuning | None = None,
                  fresh_models: bool = False,
                  occupied_states: set[str] | None = None,
                  empty_states: set[str] | None = None,
                  adaptive_baseline: bool | None = None,
                  calibration_sources: CalibrationSources | None = None,
                  buffer_tuning: BufferTuning | None = None,
                  calibration_report: dict[str, Any] | None = None
                  ) -> dict[str, dict[str, list[Any]]]:
    """Run the pipeline over a session; returns per-room score series.

    Each entry: ``{room, times, scores, labels}`` where ``scores`` are the
    room model's output probabilities (``None`` = unknown) and ``labels``
    are forward-filled reference labels (``None`` where no ref entity
    covers the room or its state is unmapped).
    """
    link_tuning = link_tuning or LinkTuning()
    aggregate_tuning = aggregate_tuning or AggregateTuning()
    occupied = occupied_states or DEFAULT_OCCUPIED_STATES
    empty = empty_states or DEFAULT_EMPTY_STATES
    adaptive = (meta.get("options", {}).get("adaptive_baseline")
                if adaptive_baseline is None else adaptive_baseline)
    auto_baseline = bool(meta.get("options", {}).get("auto_baseline", False))

    link_rooms: dict[str, str] = {str(k): str(v) for k, v in
                  (meta.get("link_rooms") or {}).items()}
    link_endpoints: dict[str, tuple[str, str] | None] = {
        str(k): (str(v[0]), str(v[1]))
        for k, v in (meta.get("link_endpoints") or {}).items()
        if isinstance(v, (list, tuple)) and len(v) == 2}

    # Reference labels: room -> [(epoch, label)] from kind:"ref" records.
    ref_labels: dict[str, list[tuple[float, int]]] = {}
    for rec in records:
        if rec.get("kind") != "ref":
            continue
        room = rec.get("room")
        ts = _parse_ts(rec.get("t"))
        state = str(rec.get("state", "")).lower()
        if not isinstance(room, str) or ts is None:
            continue
        if state in occupied:
            label = 1
        elif state in empty:
            label = 0
        else:
            continue
        ref_labels.setdefault(room, []).append((ts.timestamp(), label))
    for labels in ref_labels.values():
        labels.sort()

    # Room models: warm-start from exported payloads unless --fresh-models.
    models: dict[str, RoomPresenceModel] = {}
    payloads = meta.get("room_model_payloads") or {}
    if not fresh_models:
        for room_id, payload in payloads.items():
            if isinstance(payload, dict):
                try:
                    models[str(room_id)] = RoomPresenceModel.from_dict(payload)
                except (TypeError, ValueError, KeyError):
                    continue

    processor = LinkProcessor(tuning=link_tuning)
    links: dict[str, LinkState] = {}
    series: dict[str, dict[str, list[Any]]] = {}

    labeler = None
    buffers: dict[str, QuarantineBuffer] = {}
    observations: list[tuple[datetime, str, str]] = []
    last_values: dict[str, float | None] = {}
    report: dict[str, Any] = {"rooms": {}}
    obs_index = 0
    bt = buffer_tuning or BufferTuning()
    if calibration_sources is not None:
        labeler, observations, report = _calibration_setup(
            records, calibration_sources)
        if calibration_report is not None:
            calibration_report.update(report)
            report = calibration_report

    # Away-mode timeline from ``kind: "sys"`` records: the live coordinator
    # routes every eligible sample through ``learn_empty`` while away mode is
    # effective, which materially changes baseline growth — replay must
    # reproduce it or benchmarks diverge from live behaviour.
    away_marks: list[tuple[float, bool]] = []
    for rec in records:
        if rec.get("kind") != "sys":
            continue
        ts = _parse_ts(rec.get("t"))
        away = rec.get("away_mode")
        if ts is not None and isinstance(away, bool):
            away_marks.append((ts.timestamp(), away))
    away_marks.sort()
    away_index = 0
    away_now = False

    def model_for(room_id: str) -> RoomPresenceModel:
        model = models.get(room_id)
        if model is None:
            model = RoomPresenceModel(room_id)
            models[room_id] = model
        return model

    # Group consecutive sample records by poll timestamp.
    sample_records = sorted(
        (r for r in records if "kind" not in r),
        key=lambda r: str(r.get("t", "")))
    for _, group in groupby(sample_records, key=lambda r: str(r.get("t", ""))):
        batch = list(group)
        ts = _parse_ts(batch[0].get("t"))
        if ts is None:
            continue
        while (away_index < len(away_marks)
               and away_marks[away_index][0] <= ts.timestamp()):
            away_now = away_marks[away_index][1]
            away_index += 1
        if labeler is not None:
            while (obs_index < len(observations)
                   and observations[obs_index][0] <= ts):
                obs_ts, entity, state = observations[obs_index]
                labeler.observe(entity, state, obs_ts)
                obs_index += 1
        for record in batch:
            sample = _record_to_sample(record)
            if sample is not None:
                state = processor.add(sample)
                links[state.link_id] = state
        raw_rooms = aggregate_links(list(links.values()), link_rooms,
                                   link_endpoints=link_endpoints or None,
                                   tuning=aggregate_tuning)
        room_ids = set(raw_rooms) | set(ref_labels) | set(models)
        for room_id in room_ids:
            raw = raw_rooms.get(room_id)
            model = model_for(room_id)
            value = raw.probability if raw is not None else None
            quality = raw.data_quality if raw is not None else 0.0
            eligible = (value is not None
                        and quality >= model.quality_gate)
            # Mirror _apply_room_models: auto_baseline starts an empty
            # capture while the model is learning; complete_capture()
            # commits as soon as min_baseline eligible samples buffered
            # (live also gates on capture duration/coverage, which replay
            # cannot reconstruct — it commits earlier, which only shifts
            # when the baseline becomes ready, not what it contains).
            if (auto_baseline and room_id != "unassigned"
                    and model.state == "learning" and eligible):
                model.request_capture()
            out = model.update(
                value, eligible=eligible,
                link_evidence=(raw.link_evidence if raw is not None else None),
                quality=(raw.data_quality if raw is not None else None),
                now=ts)
            if model.state == "capturing":
                model.complete_capture()
            # Mirror _apply_room_models: away mode learns the empty
            # baseline from every eligible sample; otherwise adaptive
            # baseline absorbs only in-band samples. ``unassigned`` never
            # learns (cross-room aggregate).
            if away_now and room_id != "unassigned":
                model.begin_away_learning()
                if eligible:
                    model.learn_empty(
                        value,
                        link_evidence=(raw.link_evidence
                                       if raw is not None else None))
            elif room_id != "unassigned":
                model.end_away_learning()
                if eligible and adaptive:
                    model.adapt(
                        value,
                        link_evidence=(raw.link_evidence
                                       if raw is not None else None))
            entry = series.setdefault(
                room_id, {"times": [], "scores": [], "labels": []})
            entry["times"].append(ts.timestamp())
            entry["scores"].append(out.get("probability"))
            entry["labels"].append(_label_at(
                ref_labels.get(room_id) or [], ts.timestamp()))
        if labeler is not None:
            _calibration_poll(labeler, buffers, report, models, room_ids,
                              raw_rooms, ts, bt, last_values)
    return series


def _label_at(labels: Iterable[tuple[float, int]], t: float) -> int | None:
    """Latest reference label at or before ``t`` (forward fill)."""
    result = None
    for ts, label in labels:
        if ts > t:
            break
        result = label
    return result


def _auc_for_room(entry: dict[str, list[Any]]) -> float | None:
    pairs = [(s, l) for s, l in zip(entry["scores"], entry["labels"])
             if s is not None and l is not None]
    if not pairs:
        return None
    try:
        metrics = compute_metrics([s for s, _ in pairs],
                                  [l for _, l in pairs])
    except ValueError:
        return None
    return metrics.auc


def evaluate_series(series: dict[str, dict[str, list[Any]]], *, bootstrap: int = 0) -> list[dict[str, Any]]:
    """Run evaluate_room per room; returns result dicts sorted by room."""
    results: list[dict[str, Any]] = []
    for room_id in sorted(series):
        entry = series[room_id]
        aligned = [(t, s, l) for t, s, l in
                   zip(entry["times"], entry["scores"], entry["labels"])
                   if l is not None]
        if not aligned:
            results.append({"room_id": room_id, "metrics": None,
                            "note": "no reference labels"})
            continue
        times = [a[0] for a in aligned]
        scores = [a[1] for a in aligned]
        labels = [a[2] for a in aligned]
        results.append(evaluate_room(room_id, scores, labels,
                                     timestamps=times,
                                     bootstrap_replicates=bootstrap))
    return results


def _tuning_from_args(args) -> tuple[LinkTuning, AggregateTuning]:
    link_over = json.loads(args.link_tuning_json) if args.link_tuning_json else {}
    agg_over = json.loads(args.aggregate_tuning_json) if args.aggregate_tuning_json else {}
    disabled = frozenset(args.disable_feature or ())
    link = _tuning(LinkTuning, link_over, disabled)
    agg = _tuning(AggregateTuning, agg_over)
    if args.no_common_mode:
        agg = replace(agg, common_mode=False)
    return link, agg


def _ablate(meta: dict[str, Any], records: list[dict[str, Any]], args) -> int:
    """Baseline vs. each single-feature/common-mode ablation (AUC deltas)."""
    variants: list[tuple[str, LinkTuning, AggregateTuning]] = []
    base_link, base_agg = _tuning_from_args(args)
    variants.append(("baseline", base_link, base_agg))
    for feature in ABLATION_FEATURES:
        variants.append((f"-feature:{feature}",
                         replace(base_link, disabled_features=
                                 base_link.disabled_features | {feature}),
                         base_agg))
    variants.append(("-common-mode", base_link,
                     replace(base_agg, common_mode=False)))

    table = {}
    for name, link_t, agg_t in variants:
        series = replay_series(meta, records, link_tuning=link_t,
                               aggregate_tuning=agg_t,
                               fresh_models=args.fresh_models,
                               adaptive_baseline=args.adaptive_baseline)
        aucs = {room: _auc_for_room(entry)
                for room, entry in series.items()}
        aucs = {r: a for r, a in aucs.items() if a is not None}
        table[name] = aucs
        mean = sum(aucs.values()) / len(aucs) if aucs else float("nan")
        print(f"{name:24s} rooms={len(aucs):3d} mean_auc={mean:.4f}")

    print("\nAUC delta vs baseline (per room):")
    base = table["baseline"]
    header = f"{'variant':24s}" + "".join(f"{r[:14]:>15s}" for r in sorted(base))
    print(header)
    for name, _lt, _at in variants[1:]:
        row = f"{name:24s}"
        for room in sorted(base):
            delta = table[name].get(room)
            base_auc = base[room]
            row += (f"{delta - base_auc:+15.4f}" if delta is not None
                    else f"{'—':>15s}")
        print(row)
    return 0


def _print_calibration_report(report: dict[str, Any],
                              before: dict[str, dict[str, list[Any]]],
                              after: dict[str, dict[str, list[Any]]]) -> None:
    """Print self-calibration stats: unknown share, commits, rejects, AUC."""
    print("\nself-calibration:")
    rooms = sorted(set(report.get("rooms", {})) | set(after))
    print(f"{'room':<28s} {'unk%':>6s} {'commits':>40s} "
          f"{'auc_before':>10s} {'auc_after':>9s}")
    for room in rooms:
        stats = report.get("rooms", {}).get(room, {})
        decisions = stats.get("decisions") or {}
        total = sum(decisions.values())
        unknown_share = (decisions.get("unknown", 0) / total
                         if total else float("nan"))
        commits = ", ".join(f"{label}:{n}" for label, n in
                            sorted((stats.get("committed") or {}).items()))
        commits = commits or "—"
        auc_b = _auc_for_room(before[room]) if room in before else None
        auc_a = _auc_for_room(after[room]) if room in after else None
        print(f"{room:<28s} {unknown_share:6.1%} {commits:>40s} "
              f"{f'{auc_b:.3f}' if auc_b is not None else '—':>10s} "
              f"{f'{auc_a:.3f}' if auc_a is not None else '—':>9s}")
        rejected = stats.get("rejected") or {}
        if rejected:
            detail = ", ".join(f"{reason}:{n}" for reason, n in
                               sorted(rejected.items()))
            print(f"{'':28s} rejected: {detail}")


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("session", help="session JSONL from record_session.py")
    parser.add_argument("--link-tuning-json", default=None,
                        help="JSON object overriding LinkTuning fields")
    parser.add_argument("--aggregate-tuning-json", default=None,
                        help="JSON object overriding AggregateTuning fields")
    parser.add_argument("--disable-feature", action="append", default=None,
                        help="ablate one link feature (repeatable)")
    parser.add_argument("--no-common-mode", action="store_true",
                        help="disable leave-room-out common-mode rejection")
    parser.add_argument("--fresh-models", action="store_true",
                        help="ignore exported room_model_payloads")
    parser.add_argument("--adaptive-baseline", action=argparse.BooleanOptionalAction,
                        default=None,
                        help="override the recorded adaptive_baseline option")
    parser.add_argument("--bootstrap", type=int, default=200,
                        help="block-bootstrap replicates for AUC CIs (0=off)")
    parser.add_argument("--occupied-states", default=None,
                        help="comma-separated states counting as occupied")
    parser.add_argument("--empty-states", default=None,
                        help="comma-separated states counting as clear")
    parser.add_argument("--ablate", action="store_true",
                        help="run the single-feature/common-mode ablation")
    parser.add_argument("--calibration-sources", default=None,
                        help="JSON file with CalibrationSources; feeds recorded "
                             "entity/state timelines into the labeler and "
                             "reports self-calibration stats")
    parser.add_argument("--buffer-tuning-json", default=None,
                        help="JSON object overriding BufferTuning fields")
    parser.add_argument("--json", default=None, help="write full results JSON")
    args = parser.parse_args()

    occupied = ({s.strip().lower() for s in args.occupied_states.split(",")}
                if args.occupied_states else None)
    empty = ({s.strip().lower() for s in args.empty_states.split(",")}
             if args.empty_states else None)

    meta, records = load_session(args.session)
    if not records:
        raise SystemExit(f"{args.session} contains no records")
    if args.ablate:
        return _ablate(meta, records, args)

    link_t, agg_t = _tuning_from_args(args)
    cal_sources = None
    if args.calibration_sources:
        with open(args.calibration_sources, encoding="utf-8") as handle:
            cal_sources = _calibration_sources_from_dict(json.load(handle))
    buffer_over = (json.loads(args.buffer_tuning_json)
                   if args.buffer_tuning_json else None)
    cal_report: dict[str, Any] = {}
    series = replay_series(meta, records, link_tuning=link_t,
                           aggregate_tuning=agg_t,
                           fresh_models=args.fresh_models,
                           occupied_states=occupied, empty_states=empty,
                           adaptive_baseline=args.adaptive_baseline,
                           calibration_sources=cal_sources,
                           buffer_tuning=_buffer_tuning(buffer_over),
                           calibration_report=cal_report)
    results = evaluate_series(series, bootstrap=args.bootstrap)

    if cal_sources is not None:
        # AUC "before" = manual captures only (no self-calibration pass).
        before = replay_series(meta, records, link_tuning=link_t,
                               aggregate_tuning=agg_t,
                               fresh_models=args.fresh_models,
                               occupied_states=occupied, empty_states=empty,
                               adaptive_baseline=args.adaptive_baseline)
        _print_calibration_report(cal_report, before, series)

    print(f"{'room':<28s} {'cov':>5s} {'n':>5s} {'auc':>7s} {'acc':>6s} "
          f"{'bacc':>6s} {'thr':>6s} {'lat_s':>7s} {'hold_s':>7s} {'fa/h':>6s}")
    for res in results:
        if res.get("metrics") is None:
            print(f"{res['room_id']:<28s} {'—':>5s} {'—':>5s} {'—':>7s} "
                  f"{'—':>6s} {'—':>6s} {'—':>6s} {'—':>7s} {'—':>7s} {'—':>6s}  "
                  f"({res.get('note', '')})")
            continue
        m = res["metrics"]
        ev = res.get("events") or {}
        lat = ev.get("mean_detection_latency_seconds")
        hold = ev.get("mean_hold_seconds")
        fa = ev.get("false_alarms_per_hour")
        auc = f"{m.auc:.3f}" if m.auc is not None else "—"
        bacc = f"{m.balanced_accuracy:.3f}" if m.balanced_accuracy is not None else "—"
        print(f"{res['room_id']:<28s} {m.coverage:5.2f} {m.n_samples:5d} "
              f"{auc:>7s} {m.accuracy:6.3f} {bacc:>6s} "
              f"{res['threshold']:6.3f} "
              f"{f'{lat:.0f}' if lat is not None else '—':>7s} "
              f"{f'{hold:.0f}' if hold is not None else '—':>7s} "
              f"{f'{fa:.1f}' if fa is not None else '—':>6s}")

    if args.json:
        with open(args.json, "w", encoding="utf-8") as handle:
            json.dump({"meta_model_version": meta.get("model_version"),
                       "results": results}, handle, indent=2, default=str)
        print(f"wrote {args.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
