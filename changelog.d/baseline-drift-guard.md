- Bound baseline drift for away-mode and adaptive learning: learned samples can now move the empty baseline only a limited distance from the last trusted empty reference.
  A sustained larger shift (e.g. away mode left on while people are home) sets the new `baseline_drift_suspect` state and asks for an explicit empty-baseline recapture instead of silently absorbing occupancy into the reference.
  The presence model version is bumped to `room-presence-v9`, which resets stored baselines on upgrade because earlier ones may be contaminated.
