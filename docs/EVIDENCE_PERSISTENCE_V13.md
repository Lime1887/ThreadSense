# Evidence persistence and decision smoothing (room-presence-v13)

Status: implemented concept for the next model iteration.
Motivation: measured field data (HA history export, 2026-12-08) showed room
scores flickering between ~0 and ~99 within minutes and `occupied` labels
that did not match reference motion sensors.

## Root cause

The Matter reader emits one sample per neighbor-table row on every poll.
`LinkProcessor.add()` computes features only when a frame counter advances;
for every other row it returns a `LinkState` with `feature=None`, and the
coordinator overwrites `self.links[link_id]` with that stateless result.

`_link_evidence_raws()` keeps only the newest `LinkState` per link, so a
link contributes evidence **only during the single poll in which its frame
counter advanced**.
With ~19 of 180 neighbor rows changing per poll, each room's aggregate is
computed over a tiny, constantly rotating subset of links: evidence appears
and disappears poll by poll, which produces exactly the observed
sample-to-sample score jumps of up to ~90 points.

A second, smaller defect: firmware artifacts such as
`average_rssi_dbm = -14` (physically implausible for Thread) enter the
`rssi_avg` channel and the divergence feature as if they were measurements.

## Design

### 1. Per-link evidence carry-forward (`core/algorithm.py`, `core/samples.py`)

- `LinkProcessor` remembers the last computed combined feature together
  with the timestamp of the new frame that produced it
  (`_evidence[link] = (feature, features, frame_stamp)`).
- When a poll reports `no_new_frame`, the returned `LinkState` carries the
  remembered feature and its original frame timestamp instead of `None`,
  flagged `carried_evidence`. The feature is evidence about the last
  *measured* frame, not a new measurement — the flag keeps that honest.
- Carried evidence is dropped on `counter_reset`, `topology_changed`,
  `signal_unit_changed`, link expiry and `forget()` — the same events that
  already clear learned state.
- `LinkState` gains an optional `feature_at: datetime | None` field
  (default `None` = treated as fresh, so existing callers and tests that
  construct `LinkState` directly are unaffected). Path grouping
  (`group_link_paths`) propagates the *oldest* member `feature_at`, so a
  path is only as fresh as its stalest direction.

### 2. Freshness decay in aggregation

`_link_evidence_raws()` weights each link's raw evidence by the age of the
frame behind it: `age = state.updated_at - state.feature_at`.

- `age <= EVIDENCE_FRESH_SECONDS` (90 s): weight 1.0.
- `EVIDENCE_FRESH_SECONDS < age <= EVIDENCE_MAX_AGE_SECONDS` (600 s):
  linear decay to 0.
- `age > EVIDENCE_MAX_AGE_SECONDS` or missing `feature_at` semantics as
  expired: the link is omitted from the evidence pool entirely (it no
  longer counts toward `link_count` either — an expired link is not
  coverage).

Both constants are `AggregateTuning` fields so validation sweeps can tune
them. Rationale: the measured median `seconds_since_change` is ~40–105 s,
so most links refresh within ~2 minutes; a feature older than ~10 minutes
describes a radio environment that may no longer exist. Decay converts the
"use it or lose it per poll" behaviour into a bounded-memory estimate and
is the direct fix for the observed flicker.

Honest limitation: a link that stops reporting new frames cannot show
recovery either, so carried evidence can keep an `occupied` label alive
for up to `EVIDENCE_MAX_AGE_SECONDS` after a person leaves. The room-level
off-hold and the decay bound make this a bounded, documented trade-off —
never a fabricated measurement.

### 3. Room decision smoothing (`core/model.py`)

`RoomPresenceModel` keeps a short window (`DECISION_WINDOW = 5`) of the
last eligible raw aggregate values and computes the candidate label, the
likelihood-ratio score, the baseline percentile and `last_eval` on the
**median** of that window instead of the single latest poll.

- Baseline capture, `learn_empty`, `learn_occupied`, `adapt()` and the
  self-calibration buffer all keep receiving raw per-poll values — only
  the decision path is smoothed. Captures are therefore unaffected.
- The window is cleared on `request_capture`, `complete_capture`,
  `abort_capture`, `reset` and `_reset_label`, so a recalibration never
  decides on pre-capture values.
- `MODEL_VERSION` bumps to `room-presence-v13`; `from_dict` treats v12
  payloads as `model_version_changed_recalibrate`, because the aggregate
  value distribution changes (smoother, decay-weighted).

### 4. RSSI plausibility gate (`core/thread_diagnostics.py`)

`rssi_dbm()` additionally drops values above `RSSI_PLAUSIBLE_MAX_DBM`
(−25 dBm) as implausible, in the same way OpenThread sentinels are
dropped: no Thread link measures −25 dBm or stronger outside direct
contact, and observed `average_rssi_dbm` values of −14/−17 dBm are
firmware artifacts, not measurements. Dropping them removes poisoned
`rssi_avg` channels and absurd `|last − avg|` divergence inputs. The gate
applies to every adapter (Matter struct rows, OTBR/JSON feed rows).

### 5. Sparse rooms stay honest (no change)

Rooms with zero intra-room links already report `no_intra_room_links`
evidence and `low` confidence; rooms without usable links report
`unknown`/`unavailable`. v13 does not relax this: hallway/bathroom-class
coverage remains a documented limitation, not a bug to paper over.

## Non-goals

- No new sensing features from frame/MLE counters, LQI or error rates —
  they are freshness/quality signals only (see `docs/signal_model.md`).
- No person identity, counting or activity classification (product
  invariant).
- No extra hardware recommendations.

## Validation

- Deterministic unit tests: carried evidence across `no_new_frame`
  polls, decay to omission, reset on counter/topology/unit changes,
  path `feature_at` propagation, decision-window spike rejection,
  version-bump recalibration, RSSI plausibility drops.
- `scripts/replay.py` sessions can sweep `AggregateTuning` decay constants
  once a raw JSONL export from a live system exists.
