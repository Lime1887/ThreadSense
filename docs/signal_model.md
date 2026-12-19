# Signal model

ThreadSense estimates whether an area is occupied from perturbations of existing Thread radio links.
It never identifies persons, counts occupants or classifies activity; outputs are anonymous area-level presence plus explicit `unknown`/`unavailable` states.

## Data sources

- **Matter ThreadNetworkDiagnostics** (cluster `0x0035`, endpoint 0): the `NeighborTable` attribute (`0x0007`) yields per-neighbor `extAddress`, `age`, `rloc16`, `linkFrameCounter`, `mleFrameCounter`, `lqi`, nullable `averageRssi`/`lastRssi`, error rates, `rxOnWhenIdle`, `fullThreadDevice`, `fullNetworkData`, `isChild`.
  `PathCost`, `LQIIn` and `LQIOut` exist only in the `RouteTable` (`0x0008`) and are deliberately not used as link features because path cost fluctuates with link quality — i.e. with presence itself.
- **OTBR REST feed** (`tools/otbr_neighbor_feed.py`, port 8081) provides the same neighbor diagnostics in OTBR/`ot-ctl` style for networks where the Matter path is unavailable.
- Both sources normalize into typed `NeighborRow`s and then into `SignalSample`s; parsers never invent measurements — missing values stay `None`.
- Error rates are send-side sliding means over roughly 128 frames/messages (OpenThread `OPENTHREAD_CONFIG_FRAME_TX_ERR_RATE_AVERAGING_WINDOW`), so they react slowly and are used only as a quality gate, never as a presence feature.

Sources: Matter cluster survey <https://matter-survey.org/cluster/0x0035>, OpenThread `otNeighborInfo` <https://openthread.io/reference/struct/ot-neighbor-info>, link-quality averaging config <https://openthread.io/reference/config/group/config-link-quality>, connectedhomeip OpenThread platform <https://github.com/project-chip/connectedhomeip/tree/master/src/platform/OpenThread>.

## Freshness and channel selection

- A neighbor-table row describes the link's state at its *last received frame*, not a per-poll sample.
  Features are computed only when `linkFrameCounter` or `mleFrameCounter` advances — both are evaluated independently so a firmware-static field cannot veto the other; counter decreases yield `counter_reset` (history cleared).
  When every reported counter is unchanged, a fresh `age_seconds` (younger than the poll gap) can still prove a new frame; when no counter is reported at all, `age_seconds` versus the poll gap is the freshness signal, and a missing age never fabricates freshness.
- When a poll re-reports an unchanged counter (`no_new_frame`), the link's last measured feature is carried forward with its original frame timestamp (`carried_evidence`) instead of contributing nothing; counter resets, signal-unit changes, topology changes and `forget()` clear the carried evidence.
- Each link uses exactly one measurement channel: `rssi_last` (fast, preferred) or `rssi_avg` (only when `last` is never reported).
  A channel switch clears learned state (`signal_unit_changed`).
- LQI (0..3 in the Matter mapping) is a coarse quality hint only — never a deviation channel.
  Links without any RSSI emit `no_rssi` and no feature.
- Sentinel values are dropped: exactly `0` dBm and OpenThread's invalid-RSSI marker `127` (`OT_RADIO_RSSI_INVALID`); `null` RSSI fields mean "not measured", not an error.
  Values at or above `RSSI_PLAUSIBLE_MAX_DBM` (-25 dBm) are also dropped: no Thread link measures that strong, and observed -14/-17 dBm averages are firmware artifacts, not measurements.
- Per-link state is bounded: links idle for `LINK_EXPIRY_SECONDS` are dropped and at most `MAX_TRACKED_LINKS` are tracked (LRU).

## Baseline and noise

- The **level** baseline is the median of admitted samples; the **noise** scale `sigma_noise` is estimated from diffs of consecutive new values (`1.4826 * MAD(diffs) / sqrt(2)`), floored by the baseline spread and a per-unit floor.
  Diff-based noise is robust against permanent level shifts because a jump contributes only one large diff.
- A sample enters the baseline when it is in-band or while `baseline_learning` is active.
- A sustained out-of-band level that stays tightly clustered for `LINK_SHIFT_MIN_SECONDS` is accepted as a new static environment (`baseline_shift_accepted`); this is a heuristic — a motionless person can mimic it — so it is flagged for capture review.

## Per-link features

All features are computed only on new frames, only after the baseline is ready (`baseline_learning` suppresses them), and each is calibrated against the link's own empty-feature distribution (empirical upper-tail exceedance) before combination.

- **attenuation** — one-sided negative deviation in robust units; shadowing by a body on/near the link's line of sight (Radio Tomographic Imaging).
- **motion** — short-window robust spread relative to `sigma_noise`; multipath variance from movement (variance-based RTI, Wilson & Patwari).
- **enhancement** — one-sided positive deviation; ambiguous (constructive multipath) so deliberately weak.
- **persistence** — fraction of the recent window spent beyond `PERSISTENCE_SIGMA` on the attenuation side; separates sustained presence from jitter.
- **divergence** — `|lastRssi - averageRssi|` normalized per link against its own median/MAD; last-vs-average gap indicates recent link change.
- **traffic** — frame-counter arrival rate (`delta_counter / delta_seconds` between successive new-frame observations, one sticky counter channel per link) as a one-sided robust deviation against the link's own rate history; Thread mesh traffic plausibly bursts when bodies move near the link.
  `same`-counter polls are not stored, so quiet gaps surface as one honest low rate on the next advancing frame rather than diluting the cadence.

Combination is Fisher-style: `-2 * sum(ln p_i)` mapped through a Wilson–Hilferty chi-square approximation, so no single moderately unusual feature dominates.
Each link exposes all calibrated features on `LinkState.features` for provenance.

Sources: Wilson & Patwari, variance-based RTI <https://arxiv.org/pdf/0909.5417v2>, RTI overview <https://ieeexplore.ieee.org/document/5374407>.

## Path and room aggregation

- Directed links A→B and B→A measuring the same unordered endpoint pair are merged into one **path** (`group_link_paths`); the path feature is the mean of its directions because they are correlated measurements of one physical path.
- A path belongs to the rooms of *both* endpoints (resolved via ExtAddress → Matter node → HA area), so inter-room links feed both rooms; explicit `link_rooms` mappings override the automatic geometry.
- Rooms with fewer than `MIN_ROOM_PATHS` usable paths are breadth-damped (`BREADTH_DAMPING`) and reported with low confidence — one noisy link cannot produce a full score.
- **Common-mode rejection** subtracts the network-wide median raw evidence computed *without* the considered room's own paths (leave-room-out), gated by `COMMON_MODE_MIN_LINKS`/`COMMON_MODE_MIN_CENTER` so real signal is not erased.
- Raw evidence is weighted by frame age (`updated_at - feature_at`): full weight for `EVIDENCE_FRESH_SECONDS` (90 s), linear decay to `EVIDENCE_MAX_AGE_SECONDS` (600 s), then the link is omitted entirely — an expired link is not coverage, neither for room scoring nor for the common-mode pool.
  `feature_at` is the frame's receipt time (poll time minus the row's `age_seconds`), so decay measures the true age of the measurement; carried features keep that original stamp, so quiet links decay out instead of looking permanently fresh.
- Aggregation emits **evidence only**: `RoomState.label` is always `"evidence_only"` and `probability` is the aggregated score; the occupied/clear decision belongs solely to `RoomPresenceModel`.

## Room decision model

`RoomPresenceModel` (version `room-presence-v13`) turns the aggregate score into a calibrated label:

- The label, score, baseline percentile and `last_eval` are decided on the **median of the last `DECISION_WINDOW` (5) eligible raw aggregates**, so a single-poll spike cannot flip the label; baseline learning, occupied references, `adapt()` and the calibration buffer still see raw per-poll values, and the window is cleared on every recalibration path.
  `last_eval` exposes both `value` (decision median) and `raw_value` (latest poll).
- **Honest labels:** an `occupied` candidate is suppressed to `unknown` when the calibration cannot support the claim — below score 0.8 with no occupied reference, below 0.9 with only a weakly separated one or a drift-suspect baseline (`occupied_label_suppressed_no_reference` / `occupied_label_suppressed_weak_reference` / `occupied_label_suppressed_baseline_drift` in `evidence`).
- The empty state is modeled as **null-inflated**: the share of exact zeros `p0` plus the distribution of positive values; the score is a likelihood ratio between empty and occupied references when both exist, else an exceedance probability under the empty distribution.
  `likelihood_empty`/`likelihood_occupied` are exposed so downstream fusion (e.g. area occupancy detection) can use the sensor as a Bayesian input.
- Link weights come from per-path **AUC** (Mann–Whitney between empty and occupied captures), not MAD on mostly-zero data.
- The inverted-reference margin is an additive offset in robust units, not a multiplicative fudge factor.
- The decision threshold shifts the boundary in robust units; with `threshold=None` (the `auto_threshold` option, on by default) the boundary is instead a precision-weighted midpoint between the empty baseline center and the occupied reference center — derived per room from its own captures.
  Without a usable occupied reference auto degrades to the fixed 0.55 behavior, and a per-room `rooms.<id>.threshold` override always wins.
- Hysteresis is asymmetric: `on_polls` fast turn-on, `off_hold_seconds` slow turn-off; `hysteresis_polls` is still accepted on load for older persisted models.
- `adapt()` admits only in-band samples and sizes its band from the **anchor** baseline spread, not the running (self-truncating) one; a drift bound (`MAX_BASELINE_DRIFT_ABS`/`BASELINE_DRIFT_SIGMAS`) flags `baseline_drift_suspect` instead of absorbing occupancy.
- Any change to score semantics bumps `MODEL_VERSION`; `from_dict` then returns a recalibrating model (`model_version_changed_recalibrate`) so stale baselines are discarded deliberately.

## Validation and replay

- `core/validation.py` computes coverage-aware metrics (None scores are uncovered, never zero), rank-based AUC, Youden-J threshold selection on a temporal train split, event metrics (entry latency, exit hold, false alarms per empty hour) and block-bootstrap confidence intervals.
- `scripts/record_session.py` records raw samples plus reference labels from user-chosen HA entities into one JSONL session; `scripts/replay.py` replays it deterministically through the whole pipeline with per-room metrics, JSON tuning overrides and `--ablate` for single-feature/common-mode AUC deltas.
- Exports carry `link_endpoints` and `room_model_payloads` so replay reproduces path grouping and can warm-start calibrated models; sessions recorded before that change replay with directed links as singleton paths.
- Per-link sample records additionally carry `flags` (the LinkState flags computed for that sample, including `stale`/`no_new_frame`/`topology_changed`), `target_room`/`link_scope` (resolved link-target attribution) and `room` (effective aggregation room); `_meta.learned_link_weights` exposes the models' adopted link weights. Replay treats every non-sample key as metadata and recomputes `stale` itself from `age_seconds`, so older exports remain replayable.
- Neighbor rows flagged `stale` (frame age beyond 120 s) count as misses toward link retirement exactly like absent rows; a link whose cached row persists but never reports fresh frames is forgotten after `LINK_MISS_LIMIT` consecutive stale polls instead of staying immortal.
- A poll that changes RSSI/LQI on at least 8 links covering 60% of observed links across ≥2 observers is treated as a mesh-wide RF event (channel change, router refresh): room outputs carry the previous poll's labels with confidence dropped to `low` and `common_mode_poll` evidence, and no model learning or calibration commits run for that poll. `_meta.common_mode` in exports records the detector's counts.

## Known limits

- A person stationary off every link's line of sight is essentially invisible to shadowing; only motion-induced variance may hint at them.
  ThreadSense is a weak auxiliary sensor, not a standalone presence proof.
- The effective sampling rate equals the mesh's own frame traffic: sleepy end devices and quiet links update slowly, and `no_new_frame` polls only re-report the last frame's feature (carried and decayed), never a new measurement.
- Attribute polling itself generates mesh traffic; diagnostics should stay on the configured scan interval.
- OTBR-wide diagnostics are often unreliable (`ResponseTimeout` reports); the Matter neighbor-table path is preferred and OTBR is diagnostic-only.
- Common-mode disturbances (interference, mesh-wide drift) are rejected statistically, not proven — borderline cases remain possible.
