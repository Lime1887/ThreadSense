# ThreadSense validation report — 2026-12-21

Scope: full analysis of one raw export (`threadsense_raw_…_fcf5accc.jsonl`, 100 000 rows, 2026-12-21 06:52–10:02 UTC), the matching config-entry diagnostics dump, and `history-26.csv` (~47 h of entity states, 2026-12-19 → 2026-12-21).
Method: deterministic pandas/sklearn analysis plus deterministic replay through the real pipeline (`scripts/replay.py`, warm-started from the exported `room_model_payloads`).
All numbers below are computed from the files; nothing is simulated or invented.
Motion/occupancy binary sensors are used as a *proxy* ground truth — they miss stationary people and can false-trigger, so all "accuracy" figures are lower bounds on disagreement, not proof of detection quality.

## 1. What the raw data actually contains

- 538 scan batches (~21 s apart), ~152 of 163 fresh links per batch; per-link cadence ~22 s median.
- **17.2 % of rows are `stale` replays** with `age_seconds` up to ~40 days; **27 % of fresh rows are `carried_evidence`/`no_new_frame`** (last-known RSSI, not a new measurement). Only 163 of 195 links produce fresh data.
- Intra-room links are ~15 dB stronger than inter-room links (−61 vs −76 dBm mean) — scope is real but does not isolate the sensing signal.
- LQI is a saturated 4-level enum; `link_quality_*`/`path_cost` are entirely empty; FER/MER are link-constant and uncorrelated with RSSI — **useless as presence features**.
- Packet-counter bursts (dominated by one chatty neighbor across ~11 routers) are common-mode and **decorrelated from RSSI variance** (corr ≈ 0) — device traffic contributes essentially nothing to the sensing signal.
- All rooms share a ~7 min RSSI periodicity; adjacent-room means correlate up to +0.67 — a large common-mode/environmental component that room-level inference must survive.
- Per-link HF fluctuation and slow drift correlate 0.97 — **no clean motion-vs-drift separation exists at link level**; variance is a single axis.
- Signal is diffuse: no single link dominates; top link shows ~3× median fluctuation rate. Per-link detrended variance normalized by own baseline is the most promising feature form.

## 2. What ThreadSense detects — hypothesis assessment

| Hypothesis | Verdict | Evidence |
|---|---|---|
| A. Presence without motion changes RF | **Not demonstrated** | Quiet-presence evidence is ambiguous: score decay 1–4 h after last motion is equally explained by motion-sensor timeouts and common-mode drift; HF/slow variance inseparable (r=0.97) |
| B. Motion via RF path changes | **Partially supported** | Scores rank motion-sensor occupancy well (AUC 0.61–0.90); fluctuations are motion/environment-induced, not traffic-induced; but precision is poor — scores stay high with sensors off |
| C. Device activity / network events | **Mostly ruled out as driver** | Traffic bursts decorrelate from RSSI variance; FER/MER carry no presence info; common-mode rejection exists for mesh-wide events |
| D. Mixture | **Most consistent with data** | Motion-correlated component + substantial common-mode/environmental component + boundary leakage; room attribution is the weak point |

**Central answer:** ThreadSense detects *changes in the RF environment that correlate with room activity*, dominated by motion-correlated path perturbations. It does not demonstrably detect stationary presence, and a significant share of its score variance is common-mode noise and boundary leakage rather than room-local evidence.

## 3. Measured performance (history, ~47 h, vs motion-sensor proxy)

Best-per-room threshold sweep, 20-min block bootstrap CIs:

| Room | AUC | Precision | Recall | F1 | FP/h | FN/h | Detection latency |
|---|---|---|---|---|---|---|---|
| schlafzimmer | 0.76 | low | high | 0.09–0.50 | 8–18 | <3 | 0–2 min |
| wohnzimmer | 0.75 | low | high | — | — | — | — |
| kuche | 0.87 | best | high | — | — | — | — |
| badezimmer | 0.72 | low | high | — | — | — | — |
| flur | 0.61 | low | high | — | — | — | — |

- Recall is high and latency 0–2 min — it rarely misses motion the sensors catch.
- **Precision is poor**: scores are frequently elevated while motion sensors read off (F1 as low as 0.09). Either quiet presence (unverifiable) or false positives — the data cannot fully separate these.
- Inter-room score correlations 0.29–0.61; kitchen occupancy raises *all other* rooms' scores +25 to +53 points — cross-room leakage is real.
- Scores are very noisy: hundreds of >30-point 5-min jumps; no single global threshold works (flur `clear` median ≈ 50).

## 4. Configuration findings (config-entry dump)

- `ready` means only "≥30 baseline samples + fresh polls" — **not** detection quality. All five calibrated rooms have weak occupied references (separation 0.61–1.23 vs required 2.0; only küche "usable" at 2.16); zero committed empty self-calibration windows ever (`bootstrap_satisfied: false` everywhere → all lights "maturing"); three rooms carry `baseline_drift_suspect`.
- **Away mode was manually ON for the entire recorded window** (`away_manual: true` in every `sys` record) — every eligible sample fed `learn_empty`, bypassing the quarantine/contamination checks of the self-calibration labeler (which has never committed an empty window).
- **Drift bound was effectively disabled for noisy anchors**: `max(0.10, 8·1.4826·anchor_MAD)` → wohnzimmer bound ≈0.69 > whole score range. Baselines had silently drifted 0.12–0.16 from anchors in four rooms.
- flur & badezimmer are `ready`/"Calibrated" with **zero intra-room links** (pure boundary leakage; only `low` confidence mitigates).
- schranksimmer is a ghost room: 120-sample all-zero baseline, drift flag, stale state, **zero mapped links**, live entities.
- Link weights are inert: scope priors do all the work; AUC-learned weights exist only as an unapplied proposal for küche.

## 5. Implemented changes

1. **Tightened drift bound** (`core/model.py`): bound is now `min(max(0.10, 8·1.4826·anchor_MAD), 0.20)` and, with a usable occupied reference, additionally `≤ 0.5 × (occupied_median − anchor_median)`. Drift detection can no longer disable itself on noisy anchors nor exceed half the demonstrated separation. Effective bound exposed as `baseline_drift_limit` in `last_eval` diagnostics.
2. **Replay fidelity** (`scripts/replay.py`): `kind:"sys"` records' `away_mode` is now honoured — eligible samples feed `learn_empty`/`adapt` exactly like the live coordinator. Previously replay silently skipped all away learning, so recorded sessions with away mode on diverged from live scores (this export is exactly such a session).
3. Tests: 3 new unit tests covering the cap, the gap-scaled bound and the diagnostics field. Docs: `docs/CALIBRATION.md` updated; changelog fragment added.

No schema or `MODEL_VERSION` change: persisted calibrations remain valid; only the *admission* of learned samples tightened.

## 6. Benchmark: old vs new model on identical replay data

Same replay code (with away-mode simulation), same warm-started models, same 3.2 h window; only the drift-bound constants differ. Ground truth = motion-sensor occupancy forward-filled (proxy).

| Room | AUC old | AUC new | AP old | AP new |
|---|---|---|---|---|
| schlafzimmer | 0.491 | **0.830** | 0.149 | 0.709 |
| flur | 0.616 | **0.726** | 0.044 | 0.058 |
| kuche | 0.896 | 0.877 | 0.645 | 0.605 |
| wohnzimmer | 0.586 | 0.628 | 0.046 | 0.045 |
| badezimmer | 0.723 | 0.740 | 0.112 | 0.094 |
| **mean** | **0.662** | **0.760** | — | — |

Mechanism is understood: the loose bound let away-learning absorb occupancy-scale samples into the empty baseline (away was on while people were home), depressing scores exactly during occupied periods. The tightened bound rejects those samples, flags the room, and preserves baseline integrity.
Caveats: single 3.2 h window, motion-sensor proxy ground truth, replay cannot reproduce capture duration/coverage gates or common-mode carry-forward — treat as directional evidence, not a validated accuracy figure.

## 7. Evaluated but NOT implemented (with justification)

- **Quiet-presence HMM/semi-Markov/survival model**: the data shows no separable quiet-presence signature (HF vs slow variance r=0.97 per link; score decay after motion is ambiguous). Adding a temporal state model on top of an unproven feature axis would be unjustified complexity. The existing `occupied_quiet` calibration kind is retained for future evidence.
- **Dynamic per-link reweighting beyond AUC proposals**: link weights already exist (AUC-based, opt-in apply). The RF analysis shows variance is diffuse across ~163 links with no dominant subset; dynamic reweighting adds complexity without demonstrated benefit.
- **Room-graph / multi-room probabilistic model**: cross-room leakage is real (+25–53 pts), but the common-mode rejection already exists; a full graph model is unjustified until per-room evidence quality improves (boundary-only rooms first).
- **Unknown-target link attribution**: unknown links correlate diffusely (max |corr| 0.87 but shared/common-mode); no reliable attribution without more evidence.
- **Device-activity suppression**: traffic is already decorrelated from the sensing features; FER/MER confirmed useless — nothing to suppress.
- **Multi-person detection**: impossible with direct-neighbor diagnostics — documented as a hard limit, not implemented.

## 8. Remaining limitations

- Detection quality is unproven everywhere: all occupied references weak except küche; self-calibration has never committed an empty window.
- flur/badezimmer measure only boundary leakage — recommendation: require intra-room link evidence before `ready`, or remap devices.
- schranksimmer ghost calibration should be cleaned up (zero links, stale baseline).
- Scores remain noisy; precision vs motion sensors is poor — quiet presence vs false positives is unresolved without better ground truth (manual room labels over days).
- Replay still cannot reproduce capture duration/coverage gates or common-mode carry-forward polls.

## 9. Recommended next real-world test

1. Turn OFF away mode except for genuine absences; recapture empty baselines in all rooms (drift flags will demand it anyway).
2. Run a labelled session: manual room labels (empty/occupied-quiet/occupied-active) for several hours per room over multiple days — this is the only way to answer the quiet-presence question.
3. Re-export raw data and re-run `scripts/replay.py` (now away-aware) for an honest old/new comparison at scale.
4. Consider remapping Thread devices so flur/badezimmer get intra-room links, or accept them as `low`-confidence boundary sensors.
