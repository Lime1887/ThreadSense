# Agent guide

This file is the repository entry point for coding agents. Read this and `docs/agents/README.md` before making changes. The `docs/agents/` files define role-specific work and repository invariants.

## Non-negotiable product invariant

ThreadSense estimates **whether an area is occupied**, never which person is present. Do not add person identity, resident profiles, person-device association, identity embeddings, named labels, per-person trajectories, occupant counting or activity classification. Keep outputs limited to anonymous area-level presence and explicit unknown/unavailable states.

## Hardware and sensing invariant

- The product must use only the user's existing Thread network and already-installed Thread-capable devices. Do not add a sensor, beacon, radio, gateway, dedicated sensing node or require node relocation.
- This constraint does not make every Thread network compatible. Read only measurements actually exposed by existing devices/controller. If fresh, repeated diagnostics are inaccessible or too sparse, report `source_unavailable` or `insufficient_thread_diagnostics` and stop sensing.
- Do not call Thread diagnostic RSSI/LQI a high-rate sensing stream, CSI, room coordinate or proof of presence. Distinguish direct-neighbor network diagnostics from room-level inference.
- Room output needs existing devices mapped to Home Assistant areas and enough measured evidence to distinguish those areas. Height, floor plans or area labels alone cannot localize movement.
- Do not recommend extra hardware as a remedy. Explain the compatibility limitation and leave output unavailable.

## Source truth and claims

- Inspect actual code before describing behavior. Only measured Thread diagnostics are accepted; there is no simulated data source.
- OTBR is diagnostic-only and must not emit synthetic or guessed RSSI/CSI.
- Never describe the current demo score as validated or calibrated probability.
- Distinguish implemented, planned and experimentally demonstrated features.
- Don't assume Thread/Matter/Home Assistant gives raw radio measurements. A source needs verified hardware, firmware, API and semantics.

## Learning and data safety

- Never train from the model's own prediction as if it were ground truth.
- Gate baseline adaptation on source quality, stable topology and explicit eligibility.
- Persist algorithm/model/schema versions and update reasons; preserve rollback/reset.
- Raw traces are transient by default. Don't add cloud transfer or persistent raw CSI without an explicit product decision, retention design and privacy review.
- Preserve unknown/unavailable as distinct from clear/unoccupied.

## Engineering expectations

- Keep the core independent from Home Assistant imports.
- Add deterministic tests for state transitions, gaps, drift, malformed inputs and multi-room cases.
- For user-requested testing, run targeted tests then the full suite and report commands/results honestly.
- Update docs and changelog when configuration, entities, persisted data, claims or compatibility changes.
- Never edit `CHANGELOG.md` directly: add a fragment file in `changelog.d/` (see `changelog.d/README.md`).
  A workflow folds fragments into the changelog after every push to `main`, so parallel changes never conflict over it.
- In Markdown docs, write one sentence per line (semantic line breaks).
  It renders the same, but edits to different sentences no longer conflict.
- Never invent device capabilities or cite a source for a claim it does not support.

## Role guides

- `docs/agents/ENGINEERING.md`
- `docs/agents/RESEARCH.md`
- `docs/agents/EVALUATION.md`
