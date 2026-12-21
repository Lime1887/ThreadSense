# Self-calibration for Thread-only sensing

## What calibration can and cannot do

Calibration can learn the normal behavior of diagnostic links already present in the Thread network and detect changes that correlate with anonymous room-level movement. It cannot create measurements that devices do not expose, discover physical coordinates from network diagnostics, or prove its own predictions correct.

The repository now contains a neighbor-feed collector path, per-room models and `.storage` persistence, but they remain unvalidated research components. Do not describe the integration as self-calibrating or accurate until live-source verification and held-out evaluation are complete.

## Required information

| Information | Needed for | How to obtain it without new hardware |
|---|---|---|
| Fresh, repeated neighbor diagnostic records | Detect link changes | Read only supported attributes/interfaces from existing Thread-capable nodes |
| Stable pseudonymous observer and neighbor IDs | Compare the same direct link over time | Hash endpoint identifiers locally; redact raw addresses |
| Timestamps, age and cadence | Reject stale or too-sparse observations | Preserve source timestamps and diagnostic age; measure cadence before enabling sensing |
| RSSI/LQI/error semantics | Avoid mixing unlike measurements | Store field name, unit, observer and source version; never synthesize missing values |
| Thread network/topology change indicators | Freeze learning across route or partition changes | Use only diagnostics actually exposed by the active controller/devices |
| Home Assistant area assignment | Publish an area-level result | Associate existing devices with HA areas; no coordinates are inferred |
| Known-empty commissioning window | Establish initial baseline | User explicitly starts the window after ensuring the area is empty |
| Anonymous area checks | Test room sensitivity and leakage | Optional manual labels of empty/present or movement by area; never ask who is present |

Coordinates, room dimensions, exact ceiling height and antenna orientation are not requirements for network-level experiments. Optional placement notes can help explain area ambiguity. Area localization needs links whose measured responses distinguish areas; room names or node area membership alone do not provide that evidence.

## Lifecycle

1. **Capability discovery:** find accessible existing endpoints, supported diagnostic fields, real-value cadence and coverage. Unsupported or inaccessible data remain unavailable.
2. **Source validation:** verify timestamps, stable direct-link keys, freshness, resets, route changes and sufficient independent observations over time.
3. **User-declared empty baseline:** collect multiple high-quality empty windows. Exclude stale records, topology changes and anomalous periods. Use robust per-link statistics such as median and MAD, with minimum sample and dispersion checks.
4. **Anonymous area commissioning:** optionally perform room-by-room presence/movement checks. Estimate only area-level link sensitivity and cross-area leakage. Keep this separate from empty-baseline fitting.
   When both empty and occupied captures exist, per-link coverage weights are *proposed* from the captured evidence (bounded, versioned, reset on model version change): links that discriminated the two room states keep weight, dead or equally noisy links are damped.
   The proposal only takes effect through an explicit apply step, which resets the score references for recalibration under the new weight scale.
5. **Shadow evaluation:** compare against held-out manual room labels or sensors already present. The references are not required for ongoing operation, but they are required before claiming a validated detection rate.
6. **Guarded adaptation:** update only at a bounded rate when the source is fresh, coverage is sufficient, topology is stable and the state is unambiguous. Record why every update was accepted or rejected.
   The implemented paths are the **away-mode switch** (an explicit user or automation-driven declaration that the home is empty) and the **adaptive baseline** option (label-free, in-band-only absorption while calibrated): both fold eligible samples into the empty baseline bounded by the baseline window, gated by the same freshness/quality checks as captures.
   Away learning uses a wider robust band plus a sustained-shift streak so real level changes while declared-empty are still tracked; adaptive learning uses a tighter band with no streak promotion, so sustained occupancy can never silently re-center the reference.
   Both paths are drift-bounded: learned samples may move the empty baseline only a limited distance from the last trusted empty reference (the explicit empty capture, or the baseline stats when it first became ready).
   The bound is `max(0.10, 8·1.4826·anchor_MAD)` scaled by the anchor spread, then capped at 0.20 absolute and — when a usable occupied reference exists — at half the demonstrated empty→occupied gap, so it can never exceed what the calibration itself proved distinguishable (a noisy anchor can no longer inflate the bound past the whole evidence range).
   A sustained larger shift means the "empty" declaration was probably wrong — e.g. people were still home — so learning stops, the room is flagged `baseline_drift_suspect`, and the empty baseline must be recaptured with the room verified empty.
   The effective bound is exposed per room as `baseline_drift_limit` in the model eval diagnostics.
7. **Rollback and reset:** keep a versioned previous model and topology hash. Offer reset/recommissioning after route, firmware, channel, device or layout changes.

## Preventing self-confirming learning

- Never treat a ThreadSense prediction as ground truth.
- Never label silence or missing samples as empty.
- Never use a motion timeout alone to establish that a room is empty; a stationary occupant may not perturb the observed links.
- During initial calibration, require the user to declare the target area empty. Later automatic adaptation must use conservative evidence and freeze when occupancy is ambiguous.
- Do not adapt on link age, routing churn, reboot recovery, stale RSSI averages or changes in diagnostic cadence as if they were body movement.
- Keep the last accepted baseline, model/schema version, topology hash, update time and eligibility reason. Bound update magnitude and support rollback.

## Readiness and failure behavior

Use explicit states such as `source_unavailable`, `insufficient_thread_diagnostics`, `validating_source`, `learning_empty_baseline`, `commissioning_rooms`, `shadow_validation`, `ready_for_experimental_motion`, `drift_detected`, `adaptation_paused` and `needs_recalibration`.

If diagnostics are stale, too sparse, unsupported or topologically unstable, publish `unknown`/unavailable with a reason. Do not silently produce `clear`, use simulator values, or suggest installing more hardware. A network with insufficient existing diagnostics is incompatible with this sensing approach.

## Evaluation before claims

Measure per-area presence precision/recall, false-state events per hour, transition latency, unknown coverage, adjacent-area leakage and stability across days. Include present-but-still periods, pets where relevant, doors, HVAC, route changes, endpoint outages and reboots. Split calibration and held-out evaluation by time. Do not produce activity or person identity classifications.

## Panel interface and reliability scoring

The ThreadSense sidebar panel provides visual feedback for calibration status and model reliability.

**Reliability scoring**

Each room displays a reliability percentage (0-100%) calculated from:

- **Baseline completeness** (40 points): proportion of required baseline samples collected
- **Occupied reference** (30 points): availability and completeness of occupied-state calibration
- **Reference quality** (20 points): separation between empty and occupied references; inverted or weak references score lower
- **Model state** (10 points): whether the model is ready, learning, or stale
- **Quality warnings** (-15 points penalty): inverted references, weak separation, or missing references reduce the score

Reliability levels: Excellent (80%+), Good (60%+), Fair (40%+), Poor (20%+), Unreliable (<20%).

**Decision explanations**

Each room card includes an expandable "Entscheidungs-Erklärung" (decision explanation) panel showing:

- Current measurement value and baseline statistics
- Decision boundary and score logit
- Reference status (usable/weak/inverted/missing) and separation metrics
- Candidate label and link coverage

This transparency helps users understand why a room shows a particular state and identify calibration issues.

**Score visualization**

- Circular gauge showing current score percentage
- Sparkline graph of last 20 score values for trend analysis
- Color-coded reliability bar with percentage

**Settings organization**

Settings are grouped into logical sections: Detection (threshold, interval), Baseline learning (auto/adaptive), Context (away entity, feed URL), and Room mapping.

## Self-calibration with delayed commit

ThreadSense can learn room baselines without manual captures when the user configures calibration sources in the options flow ("Calibration sources").
The design never treats missing motion as proof of emptiness: `empty` labels come only from proven whole-house absence or manual labels, and `unknown` is never learned.

### Where "empty" comes from — and why it takes time

There are exactly three paths that produce an `empty` label; everything else stays `unknown`.

1. **Away mode** (the away switch or the `away_entity` option): a manual declaration.
   The moment it is active, eligible samples feed `learn_empty` directly — this is the fastest path but trusts the declaration completely.
   The entity variant activates after a 30 s debounce; for `person`/`device_tracker` any valid state other than `home` counts as absence (zone names like `Arbeit` included), for `switch`/`input_boolean` helpers `on` declares absence (an `away_mode` toggle is on while away; its resting `off` never starts learning).
   Turning the away switch off also silences the entity half until the entity reports presence again, so a stale absence state cannot silently re-arm the mode; a manual 'on' still wins over everything.
   A `binary_sensor` can never declare absence: `off` only means "no detection", which is the normal state while people are home.
2. **Manual labels**: the capture buttons and the `threadsense.mark_room_empty` / `mark_room_occupied` services.
3. **Self-calibration** (the labeler below): `empty` only while the *whole house* is provably absent.

The self-calibration path is deliberately slow because every window must survive a quarantine before it is learned:

- the house must be absent for at least `away_min_duration` (20 min) before the label even reads `empty`;
- the window itself must span at least `min_window_empty` (10 min) — doubled to 20 min for the very first calibration when no baseline exists yet;
- the window then waits `quarantine_delay` (30 min) and must be confirmed by the return home within `confirm_tolerance` (15 min) — a contradiction (any motion while "away") invalidates it and blocks that source for `source_block` (24 h).

Realistically the first committed empty window needs roughly one hour of uninterrupted, contradiction-free absence.
On top of that, `empty_bootstrap_satisfied` requires committed empty windows on **two different calendar days** before an automatically learned baseline may reach `ready` — one evening is never enough.
If no calibration sources are configured, the labeler has no inputs at all and every room stays `unknown`; only the manual paths (1 and 2) then produce labels.

A room reading `clear`/`frei` in the UI is *not* a learned emptiness — it only means "no occupied evidence above threshold".
`unknown` is the honest state whenever neither positive occupancy nor positive absence evidence exists.

### Principles

- Absence of motion is never evidence for empty.
- Labels are asymmetric: `occupied` needs positive evidence, `empty` needs positive evidence of whole-house absence or a manual label.
- `unknown` is the default and is never learned.
- A window is learned only after future evidence confirms its label (quarantine with delayed commit).
- The labeler never learns from ThreadSense's own outputs, including fused area-occupancy entities.

### Sources

The labeler (`core/calibration_labels.py`) is house-wide because absence validity depends on sensors across the whole home.
Configured sources are home-presence entities (`person.*`, `device_tracker.*`), an optional alarm panel, per-room activity sensors, per-room quiet-occupancy sources (TV, bed, seat, PC), per-room door sensors, a pets-present flag and pet-access rooms.
`validate_label_source` rejects `threadsense` entities (`self_reference`) and `area_occupancy` fused entities (`fused_source`) in the options flow.

### Label rules (first match wins)

| # | Condition | Result |
|---|---|---|
| 1 | Active manual label (`at` < expiry) | (label, `manual`) |
| 2 | Inside `transition_guard` after a relevant state change | `unknown`, `transition_guard` |
| 3 | House absent and source blocked (`at` < block end) | `unknown`, `source_blocked` |
| 4 | House absent and contradicted | `unknown`, `away_contradicted` |
| 5 | House absent for less than `away_min_duration` | `unknown`, `away_pending` |
| 6 | House absent, pets present, room in `pet_access_rooms` | `unknown`, `pet_access` |
| 7 | House absent | `empty`, `house_away` |
| 8 | Room activity sensor `on`, or `off` within `activity_hold` (90 s) | `occupied_active`, `room_active` |
| 9 | Room quiet-occupancy source active | `occupied_quiet`, `room_quiet_source` |
| 10 | Room armed (closed doors + prior motion, wasp-in-a-box) | `occupied_quiet`, `closed_room_motion` |
| 11 | Otherwise, including unknown rooms | `unknown`, `no_evidence` |

A contradicted absence (any motion while away) invalidates pending empty windows and blocks that source for `source_block` (24 h); a confirmed return validates them.
The wasp-in-a-box rule arms a room only when motion occurs while all its doors are closed, and a door opening followed by any house motion confirms quiet occupancy.
An activity sensor that drops out stays `occupied_active` for `activity_hold` (90 s) so brief dropouts do not fragment occupied windows below `min_window_occupied`; the hold also suspends the activity-`off` transition guard during its window, but never other guards (presence, alarm, doors).
Because the hold is shorter than `min_window_occupied`, an isolated motion pulse still cannot form a committable window — only repeated motion keeps the label alive long enough to learn from.

### Quarantine buffer

Each room has a `QuarantineBuffer` (`core/calibration_buffer.py`) that accumulates labelled samples.
`unknown` closes the open window without being stored; windows are homogeneous in label and reason; samples older than `max_gap` close a window.
Windows become committable only after `quarantine_delay` (30 min) and must pass confirmation (future `confirm` event within `confirm_tolerance`), trimming, minimum length and, for empty windows, contamination checks against the existing empty baseline and occupied references.
Rejected windows are counted per reason in diagnostics (`rejected`).
Committed windows feed the existing `learn_empty` / `learn_occupied` paths sample by sample; buffers are transient and restart with Home Assistant.

### Known limits

- While anyone is home, no room is learned as automatically empty; quiet occupants in rooms without quiet sources or door sensors stay `unknown` by design.
- A forgotten phone or unexpected guest can contradict absence and blocks the source for 24 h.
- Pets are handled only via the explicit `pets_present` / `pet_access_rooms` settings; unmodelled pet motion in other rooms can contaminate windows until rejected by quarantine checks.
- `pet_access_rooms` is an area selector, so it can only name rooms backed by Home Assistant areas; rooms that exist only via the `link_rooms` text mapping cannot be pet-protected through the options flow.
- Rooms without quiet-occupancy sources or door sensors cannot distinguish quiet presence from empty and rely on manual captures.
- The calibration status light reports `maturing`, `ready`, or `quiet_indistinguishable` (quiet-vs-empty AUC below 0.6 with at least 30 quiet samples) in `capture_status`.
