# Experiments

All experiments must use the existing Thread installation only. Never add or relocate sensing hardware to make an experiment pass; mark the setup unsupported when current diagnostic access is insufficient.

## Synthetic test data

Unit tests construct deterministic `SignalSample`/`LinkState` values directly; fixtures under `fixtures/` are marked synthetic. They exercise code paths only — they do not model a particular radio or home accurately and cannot verify area localization, self-calibration or field performance. The integration itself has no simulated data source; only measured Thread diagnostics (Matter cache or neighbor feed) are accepted.

## Suggested real-world protocol (future collector required)

1. Leave the existing node placement unchanged. Record known area mapping, optional endpoint positions, hardware, firmware, channel and diagnostic cadence.
2. Collect several known-empty baseline windows across ordinary environmental conditions.
3. Label only anonymous area presence (empty/present) and optional movement checks used to assess sensing response. Do not label identity, occupant count or activity classes.
4. Hold out complete days and, where possible, rooms/layouts from tuning; report false-positive/hour, recall, unknown coverage and transition latency.
5. Include multiple occupancy conditions where practical, plus door/HVAC/pet/fan changes, channel/route changes and source outages.
6. Compare with voluntary room labels or independent sensors already present; these are references for evaluation, not required deployment hardware. Preserve measurement provenance and anonymize aggregate reports.
7. Test a bad baseline, false empty labels, sensor movement and rollback to confirm adaptation freezes safely.

Do not tune thresholds on the same intervals used to report performance.
