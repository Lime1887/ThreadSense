# ThreadSense setup guide

Complete walkthrough from zero to room-wise sensing.
For update/rollback/uninstall see [MAINTENANCE.md](MAINTENANCE.md).

## 1. Install the files

1. Stop or note that Home Assistant will be restarted.
2. Copy the **entire** folder `custom_components/threadsense` from this repository into `<ha_config>/custom_components/threadsense`.
   The folder must contain `manifest.json`, `config_flow.py`, `__init__.py`, `const.py`, `coordinator.py`, `sensor.py`, `binary_sensor.py`, `diagnostics.py`, `areas.py`, `strings.json`, `translations/`, `core/` and `collectors/`.
   Do not copy only single files — a partial copy causes `Invalid handler specified` or HTTP 500 errors.
3. Delete any `__pycache__` folders inside it.
4. Restart Home Assistant completely (not only "Reload custom integrations").

Verify: **Settings → Devices & services** shows *ThreadSense RF Shadow Sensing* version **0.6.0**.

## 2. Add the integration

The setup is two short steps — no simulator, only real measurements.

**Step 1 — name and data source:**

| Field | Meaning |
| --- | --- |
| Name | Display name of the config entry |
| Data source | `matter_thread_diagnostics` (recommended: reads what your Matter-over-Thread devices already report to Home Assistant) or `thread_neighbor_feed` (JSON endpoint with Thread diagnostics, e.g. from an OTBR host) |

If an OTBR feed exporter is running on your network it is discovered automatically via mDNS and the feed source is preselected with the URL filled in.

**Step 2 — rooms and source details:**

| Field | Meaning |
| --- | --- |
| Rooms (HA areas) | The Home Assistant areas ThreadSense monitors; each becomes a room with its own sensors. For Matter, areas containing Matter devices are preselected |
| Diagnostics feed URL | Required for `thread_neighbor_feed` only (http(s)://…) |
| Feed access token | Optional for `thread_neighbor_feed`: shared secret sent as `Authorization: Bearer` when the exporter runs with `--token` |
| Manual link mapping | Optional override, one `observer = room` assignment per line |

All fields can be changed later via the entry's **Configure** options page; changes reload the entry automatically.

## 3a. Matter source (`matter_thread_diagnostics`)

Requires the Home Assistant **Matter** integration with your Matter-over-Thread devices already commissioned.
No URL, bridge or extra hardware is needed.

- Matter devices may implement the optional **Thread Network Diagnostics** cluster (0x0035).
  Its `NeighborTable` attribute (0x0007) on endpoint 0 lists each direct Thread neighbor with `ExtAddress`, `Rloc16`, `Age`, `LinkFrameCounter`, `MleFrameCounter`, `LQI`, `AverageRssi`, `LastRssi`, `FrameErrorRate`, `MessageErrorRate` and device flags.
  `RouteTable` (0x0008) adds per-destination `PathCost` and directional LQI where the node supports it, and the cluster's scalar attributes (`Channel`, `RoutingRole`, `NetworkName`, `PanId`, `ExtendedPanId`, `MeshLocalPrefix`, `OverrunCount`) describe the network itself.
- Home Assistant's Matter integration keeps every node's attributes cached from the Matter Server subscription.
  ThreadSense reads that cache on each scan.
  The cache is passive and nothing subscribes to the Thread Network Diagnostics cluster, so the coordinator additionally issues bounded on-demand attribute reads per scan (round-robin, roughly every 30 s per node, ~6 nodes per poll, all paths batched into one read command per node covering neighbor and route tables plus activity counters) to keep the snapshot live — this is the only Matter traffic ThreadSense generates.
  All on-demand reads in one poll share a 20-second budget, so a slow or unreachable node can defer refreshes to later polls but can never stall the scan cycle.
- Every row present in a successfully read table is a measurement, including unchanged values — a quiet empty room legitimately reports the same numbers for hours.
  Value changes are tracked separately and shown in diagnostics as `seconds_since_change`, while `seconds_since_seen`/`last_poll_age_seconds` show whether the source is still being polled.
  Per-link `link_frame_counter_delta`/`mle_frame_counter_delta` (per-poll counter movement) and the reported `frame_error_rate`/`message_error_rate` are exported as diagnostics context only — they damp unreliable links' evidence but are not motion features themselves.
  Offline nodes are ignored; nodes without an HA area map their links to `unassigned` without blocking the rest.
- Each node is an observer named `matter-<node_id>`, so links look like `matter-5:<hash>`.
- Existing Home Assistant entities in a room's area (motion, door/window, light, switch states) are exported as read-only context in diagnostics to help interpret RF changes; they never train the room model by themselves.

### How rooms are fed (Matter)

The room assignment is automatic and follows your Home Assistant areas:

1. Pick the areas to monitor in the setup (or later via **Configure**).
2. Assign your Thread/Matter devices to those areas in Home Assistant (**Settings → Devices & services → device → Area**).
3. Each poll, ThreadSense resolves every observer `matter-<node>` to its HA device and that device's area.
   Links reported by a device in a monitored area feed that area's model.
4. A manual *link mapping* entry (e.g. `matter-5 = kitchen`) always wins over the automatic area mapping — use it only if a device sits in the wrong area.
5. Observers whose device has no area, an unmonitored area, or no HA device at all report under `unassigned`, so nothing is silently merged into a named room.

**Download diagnostics** on the ThreadSense entry: `matter.observers` lists each observer's HA device name, area and whether it exposes a neighbor table, and `matter.link_freshness` shows how often each row actually changes.
- No node with a neighbor table → `insufficient_thread_diagnostics`; Matter integration not loaded → `source_unavailable`.
- Unvalidated: many devices do not implement the cluster, and the report cadence depends on the device and Matter Server subscription.
  Check `link_freshness` before trusting any room output.

## 3. Feed contract for real Thread data

`thread_neighbor_feed` polls the configured URL and expects JSON in one of these shapes:

```json
[
  {
    "ObserverId": "thread-node-1",
    "NeighborTable": [
      {"ExtAddress": "0011223344556677", "LastRssi": -64, "AverageRssi": -70,
       "LQI": 180, "Age": 3, "FrameErrorRate": 0.02}
    ]
  }
]
```

- `{"nodes": [...]}` wrapper and `neighbors` as alias for `NeighborTable` are also accepted.
- Observer id falls back through `ObserverId` → `observer_id` → `id` → `name` → `observer`.
- Rows are the Matter Thread Network Diagnostics neighbor fields; rows without measured RSSI/LQI are skipped, rows older than ~120 s get a `stale` flag.
  Out-of-range or non-finite values (e.g. OpenThread's `127` invalid-RSSI marker or `NaN` literals) count as missing rather than failing the feed, and a neighbor listed twice collapses to one sample.
  Optional `LinkQualityIn`/`LinkQualityOut`/`PathCost` fields (as produced by the OTBR exporter) are carried into sample metadata for diagnostics.
- Link ids are derived as `<observer>:<sha256(ExtAddress)[:12]>` — opaque, stable, privacy-preserving.
- No measurements → `insufficient_thread_diagnostics`; endpoint down/invalid → `source_unavailable`.
  Nothing is ever synthesized.

The feed must be produced by your existing Thread stack (OTBR, Matter controller diagnostics export, or a small bridge you operate).
The feed source itself does not open OTBR or Matter connections; use the Matter source (§3a) to read Matter diagnostics directly.

**Ready-made producer for OTBR/OpenThread hosts:** `tools/otbr_neighbor_feed.py` runs `ot-ctl neighbor table` on the Thread host, pseudonymizes the neighbor addresses and serves the payload over HTTP:

```bash
# on the OTBR/Thread-router host (or via docker exec into the OTBR container)
python3 otbr_neighbor_feed.py --observer-id buero-node --serve 8080 \
    --host <lan-ip> --token-env THREADSENSE_FEED_TOKEN
# ThreadSense diagnostics_url: http://<that-host>:8080/feed.json
# ThreadSense feed access token: the same secret (omit --token for open feeds)
```

Run one exporter per Thread observer you want to sense with; the `--observer-id` becomes the left side of every link id for that node.
The tool only sees the neighbor table of the node it runs on — a single border router gives one observer view, not per-room coverage by itself.
For a Raspberry Pi OTBR setup (native or Docker, systemd) see [OTBR_RPI.md](OTBR_RPI.md).

## 4. Room-wise setup with the feed source

Feed observers are arbitrary ids, so the feed source cannot read device areas automatically.
Map them yourself:

1. Create the rooms as Home Assistant areas and select them in the setup.
2. In your feed, set each node's `ObserverId` to a stable, recognizable name — ideally the same name as the HA device (e.g. `buero-node`, `flur-node`).
3. In the *Manual link mapping* assign **observer names** to rooms — no hashes needed:

   ```
   buero-node = office
   flur-node = hallway
   ```

   - A bare observer name covers **all links that node reports**.
   - A full link id (`observer:hash`) assigns a single link; an `observer:` prefix assigns a subset.
   - Exact link ids win over observer/prefix matches.
4. Each selected area gets three entities named after the area: `<area> score` (0–100 %), `<area> state` (`unknown` / `clear` / `occupied`) and `<area> experimental motion`.
   Unmapped links report under `unassigned`; configured rooms without links stay `unknown` — never faked `clear`.
5. Tune detection with *Occupied threshold*: after the room model is calibrated, the room is `occupied` when its presence score exceeds it.
   Lower values detect subtler changes but raise false positives; the score is still an unvalidated heuristic.

## 5. Per-room virtual sensors: devices and calibration

Every room behaves like its own configurable presence sensor:

- **Rooms** are the Home Assistant areas selected in the setup or via **Configure**.
  For Matter they are fed automatically by the devices assigned to each area; for the feed source use the manual link mapping.
- The options page (**Configure**) holds the global settings: monitored areas, scan interval, occupied threshold and auto-baseline.
  Per-room threshold overrides from earlier versions are still honored if present in the config entry.
- Per room there are five buttons: **Capture empty baseline** (room empty), **Capture occupied baseline** (someone present), **Abort capture**, **Reset model** and **Apply link weights** (disabled until paired captures produced a weight proposal).
  Two-point calibration gives the model both reference distributions; with only the empty baseline it falls back to deviation scoring.
- Next to them sit the instant **Jetzt belegt** / **Jetzt frei** buttons (also the `threadsense.teach_room` service): declare the room's *current* state and the model commits the last ~15 minutes of already-collected eligible samples as that reference immediately — trusted like a capture but without the timed session.
  Use them only while the room really is in the declared state; fewer than 10 usable recent samples are rejected, and a running capture session blocks teaching until it finishes.
- A capture is a **measurement session**, not a single button press: pressing a capture button starts a timed session (minimum 10 minutes, maximum 60) during which the room must stay in the declared state — keep it empty for *empty*, and move around inside it for *occupied*.
  The session only commits once at least 80% of the room's links have reported a fresh diagnostics change during the session, proving the devices were actually heard; after 60 minutes it commits anyway and is flagged `partial_coverage` in diagnostics.
  Session progress (`capture_elapsed_seconds`, `capture_links_covered`/`capture_links_total`, `capture_samples`) is visible in sensor attributes, button attributes and diagnostics (`room_models`).
  While any session runs, node diagnostics refresh faster (every ~15 s, 12 nodes per poll) so sleepy devices are more likely to be heard inside the session window; normal operation stays at ~30 s / 6 nodes per poll.
- A completed capture **replaces** its reference: the newest session becomes the baseline (or occupied reference) outright rather than appending to the old one.
  **Abort capture** discards only the session buffer — an existing calibration is never destroyed by a stray press, and **Reset model** remains the explicit full wipe.
- A room stays `unknown` until an empty baseline is captured, either explicitly with the button or through *Auto baseline capture* (options).
  Auto capture is only a commissioning shortcut: enable it while the room is actually empty, because the first eligible samples become the baseline.
  The `unassigned` bucket never auto-captures: it mixes links that may belong to different rooms, so its baseline would be meaningless.
- Occupied calibration is optional but recommended: declare the room occupied and move around in it for the session duration.
  It never replaces the empty baseline and is stored separately (`occupied_reference` in diagnostics).
- Model state is visible in entity attributes (`model_state`: `learning` / `capturing` / `ready` / `stale`) and diagnostics (`room_models`, `model_version` = `room-presence-v9`).
- Room aggregation weights links by measured scope (same-room links count fully, inter-room links half, unresolved-target links a quarter) and scores a room by the mean evidence of its five strongest links — a noisy-OR over dozens of mesh links saturated near 1.0 even when quiet, so motion could never lift the score.
  The top-links mean is then damped unless at least a quarter of the room's weighted link evidence is also elevated (`weak_link_corroboration` in evidence when it is not): a single noisy link can no longer dominate a room score, while a body shadow that perturbs many links at once still passes through undamped.
  An inter-room link's RF path crosses both endpoint rooms, so it also weakly evidences its resolved target room at a quarter weight — this is the only signal available to rooms whose observers see no same-room links at all (e.g. a hallway).
  A room with links but zero same-room links is flagged `no_intra_room_links` in its evidence and reports `confidence: low`: its score is boundary-only and should be read with that limitation.
  Once **both** an empty and an occupied capture exist, the model *proposes* per-link weights from the captured evidence (`pending_link_weights` in diagnostics): links that actually moved between the two room states keep full weight, links dead or equally noisy in both captures are damped toward 0.2.
  Weights are never applied implicitly — the **Apply link weights** button (or `apply_pending_link_weights` on the coordinator) is the explicit opt-in.
  Applying resets the score references because the weight scale changed (`link_weights_updated_recalibrate`), so re-run both captures afterwards — the calibration sensors then show **Recalibration needed** until you do; the proposal can also return a link set to neutral weights.
  Single-link motion in a large mesh is intentionally weak evidence; the aggregate responds when several links are perturbed together, which is how a body shadow actually appears.
  Per-link evidence combines a sustained baseline deviation, short-term spread excess, a persistence channel (the fraction of the recent samples spent beyond ~2 robust units — a small steady shadow accumulates evidence even when no single poll is extreme), and the |LastRssi − AverageRssi| divergence (the device's own mean smooths fast fading, so a large gap is recent-frame evidence even before a baseline exists); links reporting high frame/message error rates (percent 0–100) have their evidence damped accordingly.
  The winning channel is named in the link flags (`feature_deviation`, `feature_spread`, `feature_persistence`, `feature_divergence`), so a score spike can be traced to its cause in diagnostics without re-running the math.
  Noise floors and change scales are per measurement unit: RSSI uses the dB-tuned constants, LQI gets its own scale so a 0–3 LQI range is neither flattened nor saturated.
  A link whose route identity (`path_cost`, `rloc16`, `is_child`) changes has its baseline discarded and re-learns (`topology_changed` flag) instead of scoring the transition, since the old statistics describe a different radio path.
  Before room aggregation, the network-wide median raw link evidence is subtracted as common mode when at least 8 links report and the common level is clearly above noise (`common_mode_rejected` in evidence): disturbances that lift most links simultaneously — interference, mesh-wide drift — are not room-local information, while a body shadow that perturbs only some links keeps its residual.
  When the number of links reporting evidence drifts far from what the empty baseline was learned on (outside a 0.5–2× ratio), the score's evidence carries `link_coverage_changed`: the mix of links changed, so the aggregate is not directly comparable — recalibration is the honest fix.
  When the empty and occupied references overlap (e.g. a capture recorded under the wrong room state), the model flags `weak_reference_separation` in its evidence instead of silently scoring near the midpoint.
  Scores combine a margin-above-boundary logit with the value's percentile inside the empty reference (and the occupied reference's midpoint when it is usable), and the `occupied`/`clear` label only flips after 3 consecutive polls agree — single-poll flicker is suppressed at the cost of one poll interval.
  When the model version changes, stored baselines are reset to `learning` (`model_version_changed_recalibrate`) because the score distribution changed — re-run the captures after upgrading.
- The **`<area> calibration`** sensor is the commissioning display: its state is a plain-language status and its attributes carry `instruction` (what to do right now), `detail` (live session progress) and `last_capture_result` (finished / partial coverage / aborted / reset).
  Put it on a dashboard card next to the capture buttons — it explains every step and reports the outcome.
- The integration also registers a **ThreadSense sidebar page** (`panel_custom`, icon `mdi:access-point-network`) that gathers all of this in one guided view: a plain-language explanation of what "belegt" means (area-level presence only — never who, how many people, or what they do; a motionless person can read as free), per-room status badges, live capture progress, the capture/abort/weights/reset buttons in context, the away-mode switch and the data-quality summary.
  The page only reads existing entities; if panel registration fails (e.g. `panel_custom` unavailable) the integration still works normally.
  An **Einstellungen** card on the same page edits the occupancy threshold, the automatic-threshold switch, scan interval, auto-baseline, adaptive baseline, away entity, diagnostics feed URL, feed access token and link→room mapping in place via the `threadsense.set_options` service — saving reloads the config entry, so entities are briefly unavailable; the room-area selection itself stays in the HA integration options.
  **UI overview:** a header summarizes how many rooms read belegt/frei/unbekannt plus the data quality and last update.
  Each room card shows a semicircle score gauge, a score-trend chart colored by the presence label of each sample with the occupancy threshold marked, an occupancy timeline strip, a decision-space meter (baseline band, decision boundary, current value), metric tiles (evidence value, baseline median, boundary, link coverage, median change interval, reference separation), a reliability bar with factor breakdown, live capture progress bars, evidence chips, top-link weight bars and the capture/abort/weights/reset actions.
  The **Raum-Details** button opens a full per-room view: enlarged score chart with a time axis, the occupancy timeline, the decision meter, all metric tiles, a radial **network graph** (room center, one node per Thread observer, edge width = summed link weight — structural only, Thread diagnostics carry no positions), the complete top-link list, a calibration card (model state, self-calibration light, empty/occupied reference progress) and the reliability breakdown.
  Both the score chart and the decision meter can be opened in a large modal view (⤢ button, Esc or backdrop click to close).
  Trend data comes from a client-side ring buffer in the panel (~30 minutes at the default scan interval) seeded once from the score sensor's `history` attribute — nothing is persisted.
  Rooms that need attention (running capture, missing calibration) sort above calibrated ones.
  Settings are organized into logical sections (Detection, Baseline learning, Context, Room mapping).
- **Lovelace dashboard cards:** the same `www/` static route also serves `card.js`, which registers three custom cards — add it once as a Lovelace resource (`url: /threadsense_static/card.js`, `type: module`) and pick the card type in the card picker.
  `threadsense-summary` shows the occupied/clear/unknown counts, the data quality and one status row per room.
  `threadsense-room` shows a single room (config `room`: room id or any ThreadSense entity id) with presence badge, score bar, calibration status and optional action buttons (`actions`, `teach`, `show_score`).
  `threadsense-calibration` is the commissioning view for one room: status, plain-language instruction, empty/occupied reference progress, live capture progress and all capture/teach buttons.
  The cards read the same entities as the sidebar and call the same services; model reset still requires confirmation.
  Like the panel they report area-level presence only — never identity.
- **Eligibility gates:** only fresh, sufficiently high-quality samples train or score the model; stale/low-quality input freezes learning and eventually marks the room `stale` (honest `unknown`, recovers automatically).
  Links missing from consecutive feed polls are dropped after a short grace period instead of contributing stale evidence.
- The **Away mode** switch is the everyday counterpart of the capture buttons: while it is on, every room keeps extending its empty baseline from fresh, eligible samples instead of only scoring against the frozen reference.
  Turn it on only when the whole home is actually empty, and off when someone is back.
  The **away entity** option automates the declaration: point it at a `person`/`device_tracker` reporting `not_home`/`away`, or a dedicated `switch`/`input_boolean` helper that is `off` while nobody is home — the absence must persist for about 30 seconds before away mode switches on, so brief tracker flaps cannot trigger it, and any presence state switches the entity half off immediately (unknown/unavailable states change nothing, and the entity can only add the declaration, never revoke a manual 'on'; conversely, switching the away switch off silences the entity half until it reports presence again, so a stale absence cannot re-arm the mode by itself).
  `binary_sensor` entities are not accepted: their `off` state only means "no detection" (e.g. no motion), which is the normal state while people are home — it is not evidence of an empty home.
  The baseline is never replaced wholesale this way: in-band samples are absorbed immediately, while a sustained run of out-of-band samples is accepted as a genuine new empty level — brief occupancy during a wrongly-declared window is rejected, but real changes (moved furniture, new obstruction) are still learned.
  Away learning also accumulates per-link empty evidence, which improves the link-weight proposals; the `unassigned` bucket and any running capture session are exempt, and the learned baseline persists across restarts.
- The **adaptive baseline** option is the label-free counterpart for normal operation: once calibrated, samples already inside the robust band keep refining the empty baseline, so slow environmental drift (season, new furniture, moved router) does not accumulate into false occupancy.
  The band is deliberately tighter than away learning and has no sustained-shift promotion — without an explicit "home empty" declaration, out-of-band samples (likely occupancy) are simply skipped, so the reference cannot silently walk toward an occupied room.
  Adaptive learning never runs while away mode is active (the declared window already learns with its wider band) and never trains from the model's own predictions — only fresh measured aggregates are admitted.
- The empty reference is **frozen between captures and outside away mode** (unless adaptive baseline is enabled): no scored value ever enters the baseline unchecked, so occupied periods cannot silently rewrite it — recalibrate with a fresh capture or an away window instead.
  The model never trains from its own label.

## 6. Verify

- Entities exist per selected area and show attributes `room`, `label`, `confidence`, `basis: unvalidated heuristic`, `simulated`, `source_status`.
- `<area> state` reads `unknown` until links feed the room **and** an empty baseline exists; `clear`/`occupied` follow the configured threshold.
  `<area> experimental motion` stays unavailable while the room state is `unknown` — that is the designed honest state, not `off`.
- Matter mode with a reachable cache: `source_status: measured`; without data the entities stay `unknown`/`unavailable` — that is the designed honest state.
- **Download diagnostics** on the entry returns a redacted payload (no signal values, no URLs with credentials).

## 7. Troubleshooting

| Symptom | Cause / fix |
| --- | --- |
| `Invalid handler specified` or HTTP 500 on the config flow | Incomplete/stale copy in `custom_components/threadsense` or old `__pycache__`. Re-copy the whole folder, delete `__pycache__`, full restart. Check version shows 0.6.0. |
| `source_unavailable` after upgrading from ≤0.5.0 | The old `simulator` source was removed; open **Configure** and pick Matter or feed. |
| Room entities not in an HA area | Room id must match the area name (normalized) or area id exactly; assignment is best-effort. |
| Matter room stays `unknown` | Check that the Thread devices are assigned to the area (**device → Area**) and that `matter.observers` in diagnostics lists a device and area for them. |
| Feed entities `unknown` | Feed reachable but no measured rows → `insufficient_thread_diagnostics`; check the URL payload shape. |
| Options changes seem ignored | Options reload the entry automatically; check **Settings → Devices & services → ThreadSense** for a reload error. |

If the config flow still fails after a clean reinstall, copy the traceback from **Settings → System → Logs**.
