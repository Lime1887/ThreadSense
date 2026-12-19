# ThreadSense maintenance guide

How to install, update, verify and remove the Home Assistant integration without harming the Home Assistant instance.
ThreadSense is an experimental custom integration; it only creates config-entry data, entities and diagnostics inside Home Assistant.
It never writes to other integrations, exposes ports, or transfers data off-box.

## What ThreadSense touches in Home Assistant

| Location | Content | Risk |
| --- | --- | --- |
| `custom_components/threadsense/` | Integration code (read-only at runtime) | Overwritten on update; keep a copy of the previous version for rollback |
| `.storage/core.config_entries` | One config entry per ThreadSense setup | Standard HA mechanism; remove via UI, do not edit by hand |
| `.storage/threadsense_room_models.<entry_id>` | Per-room presence-model baselines for one config entry (versioned, small) | Delete to reset that entry's learned baselines; removed automatically when the entry is deleted |
| `.storage/threadsense_room_models` | Legacy shared store from earlier releases | Read once to seed a new per-entry store, then unused; safe to delete after upgrading |
| `custom_components/threadsense/www/exports/threadsense_raw_<entry>_<timestamp>_<id>.jsonl` and `<config>/www/threadsense_exports/threadsense_raw_<entry>_<timestamp>_<id>.jsonl` | Optional raw-sample debug export (only when `record_raw` is enabled and `threadsense.export_raw_samples` is called); written to every available target and served read-only at `/threadsense_static/exports/` and `/local/threadsense_exports/` | Delete the files when done; they contain per-link RF measurements and are reachable on the LAN without login. Files older than 1 h are pruned on the next export, the panel purges them right after download via `threadsense.purge_raw_exports`, and all mutating services are admin-only. Note: a HACS update replaces the whole integration `www` tree, which also removes pending exports there (the `<config>/www` copy survives) |
| Entity registry / states | Sensors and binary sensors under the ThreadSense device | Removed automatically when the entry is deleted |
| Diagnostics | Redacted payload with per-link signal metrics (`signal_values_included: true`, `link_signals`) and room context entity states | RF values are the measured diagnostics only; no secrets are included |

The Matter source reads the attribute cache Home Assistant's Matter integration maintains and supplements it with bounded on-demand reads per poll (round-robin, each node roughly every 30 s, all refresh paths batched into one command per node) because the cache does not subscribe to the diagnostics cluster.
On-demand read results are consumed from the client's structured `endpoint.clusters` objects — the raw `node_data.attributes` dict is only updated by server subscriptions and would silently ignore every refresh.
Once per node (bounded to 4 per poll, retried after failures) the coordinator also calls `node_diagnostics` to learn each node's network type and MAC, which lets it resolve a neighbor row's `ExtAddress` to a concrete Matter node and HA area — exported per link as `target_node`/`target_room`/`link_scope` (`intra_room`, `inter_room`, `unassigned_target`, `unknown_target`).
General Diagnostics (reboot count, uptime, boot reason) and Wi-Fi Network Diagnostics (RSSI, channel, packet counters) cluster attributes are read from the cache as export context only; they describe a node's own interfaces and are never treated as Thread link measurements.
The `thread_neighbor_feed` source polls only the user-configured HTTP(S) URL; no OTBR connection is opened.

In `thread_neighbor_feed` mode the integration polls a user-configured HTTP(S) URL that returns a JSON array (or `{"nodes": [...]}`) of neighbor-diagnostics nodes.
Each node needs an observer id (`ObserverId`/`id`/`name`) and `NeighborTable` (or `neighbors`) rows with real measurement fields such as `LastRssi`/`AverageRssi`, `LQI`, `Age`, `ExtAddress`.
Rows without measured values are skipped; a feed with no measurements reports `insufficient_thread_diagnostics`, a failing endpoint `source_unavailable`.
Feed URLs and room mappings live only in the config entry — never commit them.

## Raw data export (debug, opt-in)

For offline analysis of the detection model, ThreadSense can buffer the raw per-link measurements it consumes.
Enable **Raw data recording** in the integration options (or the panel's *Rohdatenaufzeichnung* checkbox, or `threadsense.set_options` with `record_raw: true`).
While enabled, every poll appends records to a bounded in-memory ring buffer (`RAW_EXPORT_MAX_RECORDS` = 100 000 records, roughly the last 1–2 hours at typical Matter polling rates):

- one record per measured link — timestamp, link id, resolved room, RSSI/LQI, RSSI averages, link age, error rates, route metrics and frame counters;
- one `ctx` record per room with the states of the HA entities assigned to its area (motion detectors, mmWave/radar sensors, lights — assign those entities to the room's HA area so they are picked up);
- one `sys` record per poll with the effective away-mode flags.

Nothing is written to disk or sent anywhere while recording.

To export, call the `threadsense.export_raw_samples` service (Developer Tools → Actions; it also returns the result when called with `return_response`) or use the **Rohdaten herunterladen** button in the sidebar panel's settings card, which calls the service and downloads the file directly.
The file is written as `threadsense_raw_<entry_id>_<utc-timestamp>.jsonl` to every available target: `<config>/www/threadsense_exports/` (served at `/local/threadsense_exports/<file>` whenever the `www` directory exists) and `custom_components/threadsense/www/exports/` (served at `/threadsense_static/exports/<file>` through the same static route as `panel.js`).
The service response contains the ordered `urls` list — the panel tries each until one downloads — plus `warnings` for targets that failed and an `errors` list for entries that failed entirely.
Like `/local/`, that path is reachable on the LAN without login, so delete exports when the analysis is done.

The first line is a `_meta` object (model version, effective options, link→room map, room states, model summaries, record-kind legend); each following line is one record — raw link samples have no `kind` field, context lines carry `kind: "ctx"` or `"sys"`.
Delete the file when the analysis is done — it contains the same RF measurements the integration already handles, just as a time series.

## Install

1. Copy `custom_components/threadsense` to `<ha_config>/custom_components/threadsense`.
2. Restart Home Assistant (or reload custom integrations in developer tools).
3. **Settings → Devices & services → Add integration → ThreadSense**.
4. If the flow fails with `Invalid handler specified`, the component folder is incomplete or an old version is cached — see Troubleshooting.

## Room-wise testing

Entities are created per configured room, never per person.

- During setup or via **Configure** on the entry, pick the Home Assistant **areas** to monitor; each becomes a room.
- For the Matter source, links are assigned automatically: every observer `matter-<node>` resolves to its HA device and that device's area.
  Devices in unmonitored areas or without an area report under `unassigned`, so evidence is never silently merged.
- For the feed source, set *Manual link mapping* with one `observer = room_id` pair per line, e.g. `otbr-1 = living_room`.
- An explicit mapping entry always wins over the automatic device-area mapping.
- Changing the monitored areas, mapping or the feed URL/scan interval reloads the entry automatically; new rooms appear as new entities.
  Old entities of removed rooms disappear on reload.
- For real Thread data choose the *Matter* source (`matter_thread_diagnostics`) when the Home Assistant Matter integration holds your Thread devices; see [SETUP §3a](SETUP.md).
  Otherwise choose the *Thread neighbor feed* source and point *Diagnostics feed URL* at an endpoint exposing the neighbor table JSON described above.
  This works for any house: rooms come from your own mapping, links are opaque hashed neighbor ids.
- A ready-made feed producer ships in the repo: `tools/otbr_neighbor_feed.py` converts `ot-ctl neighbor table` output into the feed contract and can serve it over HTTP (`--serve PORT`).
  It advertises itself via mDNS by default, so Home Assistant discovers the feed automatically; disable with `--no-advertise`.
  Run it on every Thread host whose neighbor table you want to use as an observer; it pseudonymizes neighbor addresses before they leave the host.
  One border router alone only provides that router's view — per-room coverage needs several observers (or the Matter source, where each diagnostics-capable Matter node is an observer).

## Update

1. Back up `<ha_config>/.storage/core.config_entries` (optional but recommended).
2. Stop Home Assistant or reload custom integrations.
3. Replace `custom_components/threadsense` with the new version.
4. Restart Home Assistant.
   Config entries, options and entity unique IDs are preserved.
5. Verify: the entry loads, entities show `source_status` attributes, and **Download diagnostics** returns a redacted payload.

Entity unique IDs are stable (`<entry_id>_room_<room>_score`, `<entry_id>_room_<room>_occupancy`).
Renaming a room in the mapping creates new entities; delete stale ones via the UI if desired.

## Rollback

Copy the previous `custom_components/threadsense` version back and restart.
No config-entry migration is needed for patch-level changes; if `VERSION` in `config_flow.py` increases, follow the migration notes in `CHANGELOG.md`.

## Uninstall / reset

1. **Settings → Devices & services → ThreadSense → entry menu → Delete**.
   This removes entities and the config entry.
2. Optionally delete `<ha_config>/custom_components/threadsense`.
3. Restart Home Assistant.
   No other state remains.

## Troubleshooting

- `Invalid handler specified` / flow fails to load: the folder `custom_components/threadsense` is missing `manifest.json` or `config_flow.py`, or a stale `__pycache__` from an older version is present.
  Delete `__pycache__` directories and restart.
- Entities stay `unavailable`/`unknown`: expected for unsupported or removed data sources (`source_unavailable`), for rooms without measured links, and until an empty baseline is captured.
  Unknown is a valid state, not a bug.
- After editing options nothing changes: options reload the entry automatically; check **Settings → Devices & services → ThreadSense** for reload errors.

## Repository checks before shipping a change

```bash
python -m pytest tests -q          # core, rooms, OTBR parser, packaging guards
python -m compileall custom_components
```

`tests/test_packaging.py` fails if integration code imports the repository-root `collectors`/`processing`/`models` packages — those paths do not exist inside Home Assistant and are the historical cause of the config-flow load failure.
