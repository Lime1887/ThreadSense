#!/usr/bin/env python3
"""Offline sanity check of ThreadSense score history against motion sensors.

Usage:
    python3 tools/evaluate_history.py history.csv [more.csv ...]

The binary_sensor.* entities are covariates, NOT ground truth: they only
report movement, so a person sitting still reads as "clear". Use the output
to inspect score dynamics (saturation, lag, cross-room leakage) — never to
train or validate presence labels.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import sys
from collections import defaultdict

SCORE_PREFIX = "sensor.threadsense_"
SCORE_SUFFIX = "_score"
# States that are not numbers; binary sensors map on->1, off->0.
NON_NUMERIC = {"unknown", "unavailable", "none", ""}
MOTION_TAIL = dt.timedelta(seconds=120)
SAMPLE_STEP = dt.timedelta(seconds=60)
OCCUPIED_CUTOFF = 55.0


def _parse_ts(text: str) -> dt.datetime:
    return dt.datetime.fromisoformat(text.replace("Z", "+00:00"))


def _parse_state(text: str):
    state = text.strip().lower()
    if state in NON_NUMERIC:
        return None
    if state == "on":
        return 1.0
    if state == "off":
        return 0.0
    try:
        return float(state)
    except ValueError:
        return None


def _load(path: str):
    series = defaultdict(list)
    with open(path, newline="") as handle:
        for row in csv.DictReader(handle):
            entity = row.get("entity_id", "").strip()
            ts = _parse_ts(row["last_changed"])
            value = _parse_state(row.get("state", ""))
            series[entity].append((ts, value))
    for entity in series:
        series[entity].sort()
    return series


def _value_at(series, t):
    value = None
    for ts, val in series:
        if ts <= t:
            value = val
        else:
            break
    return value


def _room_of(entity: str) -> str | None:
    if entity.startswith(SCORE_PREFIX) and entity.endswith(SCORE_SUFFIX):
        return entity[len(SCORE_PREFIX):-len(SCORE_SUFFIX)]
    return None


def _motion_windows(series) -> list[tuple[dt.datetime, dt.datetime]]:
    windows = []
    start = None
    for ts, value in series:
        if value == 1.0 and start is None:
            start = ts
        elif value == 0.0 and start is not None:
            windows.append((start, ts))
            start = None
    if start is not None and series:
        windows.append((start, series[-1][0] + MOTION_TAIL))
    return windows


def _in_windows(t, windows) -> bool:
    return any(a <= t <= b + MOTION_TAIL for a, b in windows)


def _median(values):
    values = sorted(values)
    return values[len(values) // 2] if values else None


def evaluate(path: str) -> int:
    series = _load(path)
    scores = {room: sorted(points) for entity, points in series.items()
              if (room := _room_of(entity))}
    motions = {}
    for entity, points in series.items():
        if not entity.startswith("binary_sensor."):
            continue
        for room in scores:
            if room in entity:
                motions.setdefault(room, []).append(points)
    if not scores:
        print(f"{path}: no {SCORE_PREFIX}*{SCORE_SUFFIX} entities found")
        return 1
    printed = False
    for room in sorted(scores):
        points = scores[room]
        if not points:
            continue
        start, end = points[0][0], points[-1][0]
        windows = []
        for points_motion in motions.get(room, []):
            windows.extend(_motion_windows(sorted(points_motion)))
        on, off = [], []
        t = start
        while t <= end:
            value = _value_at(points, t)
            if value is not None:
                (on if _in_windows(t, windows) else off).append(value)
            t += SAMPLE_STEP
        if not on and not off:
            print(f"{room}: score has no numeric states (all unknown/unavailable)")
            continue
        printed = True
        def pct(part, whole):
            return f"{100 * part / whole:.0f}%" if whole else "-"
        print(f"{room}: samples={len(on) + len(off)} "
              f"motion_min~{sum((b - a).total_seconds() for a, b in windows) / 60:.0f}")
        print(f"  score>55 during motion(+{int(MOTION_TAIL.total_seconds())}s): "
              f"{pct(sum(s > OCCUPIED_CUTOFF for s in on), len(on))} "
              f"(n={len(on)}, median={_median(on)})")
        print(f"  score>55 without recent motion: "
              f"{pct(sum(s > OCCUPIED_CUTOFF for s in off), len(off))} "
              f"(n={len(off)}, median={_median(off)}, p90={_median(sorted(off)[int(0.9 * (len(off) - 1)):]) if off else None})")
    if not printed:
        print(f"{path}: score series contain no numeric states")
        return 1
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("csv_files", nargs="+", help="HA history CSV export(s)")
    args = parser.parse_args(argv)
    status = 0
    for path in args.csv_files:
        try:
            status |= evaluate(path)
        except (OSError, KeyError, ValueError) as err:
            print(f"{path}: {err}", file=sys.stderr)
            status = 1
    return status


if __name__ == "__main__":
    sys.exit(main())
