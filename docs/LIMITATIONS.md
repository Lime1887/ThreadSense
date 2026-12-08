# Limitations and safe interpretation

## Current implementation status

- The Matter collector reads Thread Network Diagnostics neighbor and route tables plus the cluster's scalar network attributes from Home Assistant's Matter attribute cache, so every Matter node that implements the cluster is an observer.
  The cache is passive — nothing subscribes to the diagnostics cluster — so the coordinator supplements it with bounded on-demand attribute reads (at most 6 nodes per poll, each node roughly every 30 s, all paths batched into one command per node, covering the neighbor and route tables plus TX/RX total counters) to keep values fresh.
  It has not been validated against a live Thread installation: many Matter devices do not implement the cluster, and reads can fail or be slow on sleepy or unreachable nodes (those polls simply contribute the last cached rows, or nothing when the node is offline).
- Link-target resolution is best-effort: a neighbor's `ExtAddress` is matched against each node's reported MAC (EUI-64 derived from MAC-48 where needed). Devices using randomized extended addresses, or nodes whose diagnostics lookup failed, stay `unknown_target`; links observed by nodes without an assigned room stay `unassigned_link`. `link_scope` therefore describes topology confidence, not verified physical location.
- The integration can also poll a user-supplied neighbor-diagnostics JSON feed; `tools/otbr_neighbor_feed.py` can produce that feed from `ot-ctl neighbor table`, but it only exposes the neighbor table of the host it runs on. The OTBR adapter remains diagnostic-only and never fabricates RSSI or CSI.
- Thread-only availability is conditional: existing endpoints must expose fresh neighbor RSSI/LQI diagnostics at useful cadence. A single border router sees only its own neighbors, so per-room coverage needs several diagnostic-capable observers; unsupported or sparse networks must stay unavailable.
- The HA integration supports area-based room selection with per-room models and `.storage` persistence; the Matter path maps observers through device areas automatically, while the feed path relies on manual link mapping. Neither path has been validated against a live Thread installation.
- The occupancy score is an unvalidated heuristic, not a calibrated probability. Rooms stay `unknown` until an explicit empty baseline (or the explicit auto-baseline commissioning option) exists; occupied reference calibration is optional.
  While the diagnostics source is unavailable (`source_unavailable`/`insufficient_thread_diagnostics`), room models receive no samples at all: `stale_after` cannot trip and `room_model_states()` keeps reporting the last model state (for example `calibrated`) even though the state sensors correctly show `unknown`.
  This is deliberate — a frozen model is not evidence of staleness — but diagnostics consumers should read the source status, not only the model state.
  Calibration sessions verify link coverage, not the declared room state: the integration cannot prove the room was actually empty or that a person moved through it — coverage only proves the devices reported fresh diagnostics during the session.
- The HA integration has component-level tests but has not been validated end-to-end in a live HA installation.

## Sensing constraints

- The product constraint is existing Thread network only: no added sensor, radio, beacon, gateway or dedicated sensing endpoint. Some existing networks will not expose suitable diagnostics and remain unsupported.
- Room mapping is not obtained from height or area metadata alone. It needs repeated existing-link observations with demonstrated area sensitivity; otherwise only network-level motion or unknown is valid.

- Thread devices and Matter entities do not generically expose per-packet CSI or a complete high-rate mesh link matrix to this integration. Some existing devices expose standardized per-neighbor diagnostic values.
- A border router forwards network traffic; availability of a REST interface depends on build/platform options. Network diagnostics, when exposed, are not automatically a suitable sensing stream.
- Ordinary RSSI is affected by multipath, body orientation, device placement, channel, power, doors, furniture, HVAC and other sources. It can indicate a change without identifying its cause.
- Some firmware report implausible RSSI values (observed -14/-17 dBm averages on real links); values at or above -25 dBm are dropped as artifacts rather than treated as measurements, which can leave a link without any usable signal.
- CSI and standardized WLAN sensing can provide richer measurements but need compatible radios, firmware and an accessible API. IEEE 802.11bf-2025 does not guarantee that a consumer router exposes data to Home Assistant.
- Room attribution needs several spatially useful links and a known layout. Room height alone cannot provide localization. Exact x/y/z tracking and multiple people separation are not supported goals.
- The only intended output is per-area presence. Person identity, count and activity classes are out of scope.

## Self-calibration risks

An adaptive model can learn the wrong baseline if it treats an occupied room as empty, absorbs a long-lived obstruction, or follows a bad sensor. Learning must be gated by data quality and conservative occupancy evidence, bounded in rate, versioned, reversible, and suspended after radio or geometry changes. Inferred outputs alone cannot validate model quality.

Keep established motion/presence sensors for decisions that affect safety, access or essential services. Use ThreadSense in shadow/evaluation mode until it is validated on the intended home and hardware.

## Privacy invariant

ThreadSense is intended to answer **whether an area is occupied**, never who is there. Do not build resident profiles, associate radio/device identities with people, or retain identity-like signatures. Local aggregate area states are the default. Raw RF traces must be transient unless the user explicitly starts a bounded research capture with a retention policy.
