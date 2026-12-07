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
   A sustained larger shift means the "empty" declaration was probably wrong — e.g. people were still home — so learning stops, the room is flagged `baseline_drift_suspect`, and the empty baseline must be recaptured with the room verified empty.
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
