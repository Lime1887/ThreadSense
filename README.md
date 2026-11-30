# ThreadSense

An experimental Home Assistant custom integration and Python research core for anonymous, room-level **Thread presence sensing**. The intended answer is whether an area is occupied, never who is present. It is a development scaffold, not a validated occupancy product.

## Important scope

Thread, Matter and Home Assistant do not inherently expose a high-rate radio stream to this integration. Some existing Thread nodes may expose direct-neighbor RSSI/LQI/error diagnostics through OpenThread or the Matter Thread Network Diagnostics cluster. This is an opportunistic, compatibility-gated source, not CSI or a universal capability. The integration only accepts measured diagnostics — there is no simulated data source; unsupported setups report unavailable.

The current occupancy score is a transparent heuristic for experimentation. It is not a validated area-presence result, identity system, safety sensor or alarm input.

## Thread-only target and current limits

The target is area presence sensing from the Thread network and Thread-capable devices already present; the project must not require additional hardware. This is conditional: existing nodes must expose repeated, fresh direct-neighbor diagnostics through a supported local interface. Such data are coarse network diagnostics, not a guaranteed sensing stream. If they are absent or sparse, ThreadSense must report unavailable. Room-level estimates also need existing devices mapped to Home Assistant areas and measured evidence that distinguishes areas; height and exact coordinates are optional metadata, not substitutes for evidence.

Self-calibration is implemented only as a guarded, unvalidated lifecycle: user-declared empty/occupied captures, conservative adaptation, persisted model versions and reset paths. An experimental Matter collector reads Thread neighbor diagnostics from Home Assistant's Matter integration, but it has not been validated on a live network, and held-out accuracy claims are still missing. See [Thread-only feasibility](docs/THREAD_ONLY_FEASIBILITY.md), [deployment](docs/DEPLOYMENT.md), [calibration](docs/CALIBRATION.md) and [architecture](docs/ARCHITECTURE.md).

The product output is anonymous per-area presence (`occupied`, `clear`, `unknown`), with no person identity, counting or activity classification. The integration implements experimental inference over measured Thread neighbor diagnostics — read from Home Assistant's Matter integration or an externally supplied feed; it is not a validated occupancy product, and rooms remain `unknown` until an explicit empty baseline exists. See the [Thread-only feasibility review](docs/THREAD_ONLY_FEASIBILITY.md) and [technical weakness analysis](docs/TECHNICAL_REVIEW_RF_MOTION.md).

## Repository layout

- `custom_components/threadsense/`: Home Assistant config flow, coordinator, entities and diagnostics
- `processing/`, `models/`: dependency-free algorithmic core and normalized data types
- `collectors/`: compatibility shims for the self-contained integration core
- `collectors/thread_diagnostics.py`: parser for protocol-field records.
- `custom_components/threadsense/collectors/matter.py`: reads Thread Network Diagnostics neighbor tables from Home Assistant's Matter integration cache (experimental, unvalidated).
- `fixtures/`: small synthetic fixture examples
- `docs/`: project design, deployment, calibration, privacy, acceptance, research and roadmap
- `docs/agents/`: instructions for coding agents and research/evaluation agents
- `tests/`: algorithm and collector checks

## Install in Home Assistant

Copy `custom_components/threadsense` into the Home Assistant configuration directory's `custom_components/threadsense` folder, restart Home Assistant, then open **Settings → Devices & services → Add integration** and select **ThreadSense**. The setup asks only for a name, the data source and the rooms (Home Assistant areas) to monitor.

For the *Matter* source (`matter_thread_diagnostics`), ThreadSense reads the neighbor diagnostics your Matter-over-Thread devices already report to Home Assistant. Room assignment is automatic: each observer `matter-<node>` resolves to its HA device and that device's area, so assign your Thread devices to the monitored areas (**device → Area**) and each room is fed by its own devices. Observers without a monitored area report under `unassigned`; a manual *link mapping* (`matter-5 = kitchen`) overrides the automatic mapping when needed. The entry's diagnostics list each observer's device name, area and whether it exposes a neighbor table.

Alternatively use the *Thread neighbor feed* source with a JSON endpoint exposing neighbor diagnostics — `tools/otbr_neighbor_feed.py` turns `ot-ctl neighbor table` into that feed on an OTBR/Thread host. Feed observers are arbitrary ids, so map them to rooms with the optional *Manual link mapping* (`observer = room_id` per line). Each room gets score, state and occupancy entities, entities are placed into matching HA areas, and unmapped links report under `unassigned`. Rooms stay `unknown` until you capture an empty baseline (or enable the auto-baseline commissioning option while the room is empty); the Away mode switch then keeps the baseline learning during declared-empty periods. See [docs/SETUP.md](docs/SETUP.md) and [docs/MAINTENANCE.md](docs/MAINTENANCE.md) for details.

Because this is an experimental custom integration and has not been validated against a live HA instance, treat it as a development build. The repository includes basic HACS metadata, but it is not published in the HACS default store.

## Run core tests

Python 3.11+ is required. Install the test extra and run `pytest`. The integration modules additionally require Home Assistant at runtime.

## Professional project documents

- [Setup guide](docs/SETUP.md)
- [Deployment checklist](docs/DEPLOYMENT.md)
- [Calibration lifecycle](docs/CALIBRATION.md)
- [Testing and acceptance gates](docs/TESTING_AND_ACCEPTANCE.md)
- [Privacy and threat model](docs/PRIVACY.md)
- [Agent guide](AGENTS.md)
- [Architecture decision records](docs/decisions/README.md)
- [Research evidence matrix](docs/research/README.md)
- [RF motion technical review and weakness analysis](docs/TECHNICAL_REVIEW_RF_MOTION.md)
- [Thread-only feasibility and coverage gates](docs/THREAD_ONLY_FEASIBILITY.md)

## License

MIT; see `LICENSE`.
