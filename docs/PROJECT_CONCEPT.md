# Project concept

## Goal

Explore whether changes in existing Thread neighbor diagnostics can support anonymous room-level presence in Home Assistant. The only product question is **whether an area is occupied**, never who is present. Person counting and activity classification are out of scope. ThreadSense treats this as a sensing research problem, rather than assuming Thread devices expose suitable measurements.

## Signal path

1. A collector emits timestamped measurements with provenance and quality flags.
2. Normalization validates units, link identity and timestamps.
3. Per-link robust baselines and change features estimate departures from the learned environment.
4. A floor topology and sensor geometry map affected links to candidate rooms.
5. A room-state estimator combines independent link evidence, topology and optional HA context sensors.
6. A conservative calibration manager learns only during high-confidence, explicitly eligible periods and can roll back or reset learned state.
7. HA exposes room-level presence, data quality, calibration state and evidence age.

The product constraint is **no additional hardware**: use only the existing Thread network and already-installed nodes. The real-source candidates are read-only Thread neighbor diagnostics from capable nodes (Matter Thread Network Diagnostics read from Home Assistant's Matter cache, or an externally supplied neighbor-diagnostics feed). This path needs capability checks because diagnostics can be absent, sparse, or limited to direct neighbors. If the existing installation does not expose sufficient observations, it is unsupported for this sensing approach.

## Required information and deployment inputs

| Input | Required? | Why | Useful initial representation |
|---|---|---|---|
| Existing Thread diagnostic capability | Required for this approach | Without repeated real measurements, there is no motion evidence | Capability and cadence scan of already-installed endpoints; unavailable remains unavailable |
| Fresh timestamps and stable link identity | Required | A comparable time series needs source timing and consistent direct-link keys | Source timestamp, diagnostic age, endpoint pair pseudonyms and missing-sample markers |
| Home Assistant areas | Required for area-labeled output | Diagnostics contain no physical room coordinate | Assign existing devices to areas; absent mapping limits output to network-level diagnostics |
| Room boundaries and adjacency | Helpful, not enough alone | Helps reason about cross-area leakage | Room names, adjacency, doors/openings; simple sketch if known |
| Existing device positions | Helpful for room interpretation | Area membership does not prove the RF path stays in that room | Optional approximate position/placement notes; no moving or adding devices required |
| Device height / orientation | Optional | Can explain propagation differences but cannot determine a room by itself | Record only if already known; no universal best height |
| Empty-room baseline | Required for initial change detection | Establishes normal background variation | User-declared empty windows across ordinary conditions |
| Anonymous area checks | Optional for whole-network evidence; needed to assess area mapping | Reveals sensitivity and leakage by area | Manual labels of empty/present/movement by area only |
| Independent reference | Required before performance claims | Self-learning cannot validate its own accuracy | Held-out manual room labels or sensors already present; not a deployment hardware requirement |
| Privacy / retention policy | Required | Network traces and habits are sensitive | Local aggregate processing, raw data discarded by default, reset/export controls |

Ceiling height is not a requirement. Exact coordinates are also not required for network-level experiments. For per-area output, area mapping plus repeated evidence that links distinguish those areas is essential; do not infer localization from height or geometry alone.

For Thread-only area labels, use Home Assistant areas associated with existing Thread devices as an initial manual map. Network diagnostic data itself has no physical coordinates. If areas are missing or links span adjacent spaces, output only network-level diagnostics or `unknown`.

## Motion event versus occupancy

The target output is area-level **presence: occupied, clear, or unknown**. Thread diagnostic evidence may initially support only experimental change evidence. A change event does not prove continuing presence, and a timeout does not prove vacancy; do not publish confident occupancy until stationary-presence behavior is independently validated.

## Intended users

Developers and researchers evaluating RF sensing in controlled environments. Output is advisory and must be compared with ground truth before any automation use.

## Non-goals for v0.1

- Claiming that Matter or Thread exposes raw CSI/RSSI to HA
- Person identity, individual tracking, counting, breathing detection, or guaranteed room localization
- Replacing safety-rated or established presence sensors
- Sending RF data to a cloud service

## Product target and claims

Release targets must be testable: room-level presence precision/recall, false occupancy per hour, transition delay, unknown coverage and performance after room/device changes. Output is anonymous area presence only; it must not infer or store who is present, how many people are present, or what they are doing.
