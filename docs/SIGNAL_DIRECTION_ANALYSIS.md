# Signal Direction Analysis

This document analyzes why certain rooms show lower RF evidence scores when occupied, based on the ThreadSense architecture and observed behavior.

## Background

ThreadSense uses Thread diagnostic RSSI/LQI measurements from neighbor tables. The fundamental assumption is that **human presence increases RF disturbance**, leading to:
- Lower RSSI values (more negative dBm)
- Lower LQI values
- Higher frame/message error rates
- Changed link metrics

This should result in **higher deviation scores** when a room is occupied.

## Observed Inversions

From the user's configuration export, we identified rooms with inverted behavior:

### Wohnzimmer (Living Room)
- `occupied_reference_status: "inverted"`
- `reference_separation: -2.409` (negative = occupied shows LOWER evidence)
- `occupied_median: 0.4225` vs `baseline_median: 0.585`

### Küche (Kitchen)
- `occupied_reference_status: "inverted"`
- `reference_separation: -0.427` (weak and inverted)
- `occupied_median: 0.4318` vs `baseline_median: 0.4785`

## Possible Causes

### 1. Device Density and Mesh Topology
- **High device density**: Rooms with many Thread devices may show different RF behavior
- **Mesh routing changes**: Human presence might improve mesh connectivity by providing additional signal paths
- **Device interference patterns**: Some devices may be more sensitive to certain interference types

### 2. RF Environment Characteristics
- **Reflection vs absorption**: Human body can both absorb AND reflect RF signals
- **Frequency-dependent effects**: 2.4GHz vs 5GHz behavior differs
- **Multipath propagation**: Room geometry affects how signals propagate

### 3. Measurement Artifacts
- **Link selection bias**: The algorithm uses top-k links by evidence weight
- **Baseline contamination**: If baseline capture was not truly empty, it skews results
- **Temporal correlation**: Device activity patterns may correlate with human presence

### 4. Thread Protocol Specifics
- **Neighbor table updates**: Thread devices report neighbor info at intervals, not continuously
- **Route table vs neighbor table**: Different tables may show different sensitivity
- **Frame counters**: Activity counters may not correlate with presence

## Architectural Considerations

### Current Algorithm Assumptions
The algorithm in `core/algorithm.py` computes features:
- `deviation`: How far current value is from baseline (absolute deviation)
- `spread`: Short-term variability
- `persistence`: Sustained deviation over time window
- `divergence`: Difference between last and average RSSI

**Key limitation**: The algorithm uses **absolute deviation** (`abs(deviation)`), which cannot distinguish between:
- RSSI becoming more negative (expected for presence)
- RSSI becoming less negative (inverted behavior)

### Potential Improvements

#### 1. Directional Features
Add signed features to distinguish direction of change:
```python
# Instead of: abs(deviation)
# Use: signed_deviation = deviation  # positive = RSSI improved, negative = RSSI degraded
```

#### 2. Per-Room Calibration
Allow rooms to learn their specific signal direction:
- Some rooms may naturally show inverted behavior
- Per-room direction flags could adapt the scoring

#### 3. Multi-Modal Features
Combine multiple signal types:
- RSSI direction (improving vs degrading)
- LQI changes
- Error rate changes
- Frame counter deltas

#### 4. Contextual Information
Use HA context (already implemented) to weight evidence:
- Door/window states
- Motion sensor correlation
- Time of day patterns

## Recommendations

### Immediate (Already Implemented)
1. ✅ Detect and warn about inverted references
2. ✅ Ignore inverted references for scoring
3. ✅ Use conservative boundaries for problematic rooms
4. ✅ Suppress "occupied" labels without references

### Short-term
1. **Enhanced diagnostics**: Export per-link direction analysis
2. **Validation framework**: Use `core/validation.py` to measure actual performance
3. **Per-room thresholds**: Allow different thresholds per room based on calibration quality

### Long-term
1. **Directional features**: Add signed deviation features to the algorithm
2. **Machine learning**: Consider supervised learning with labeled data
3. **Sensor fusion**: Integrate with other sensor types ( PIR, mmWave, etc.)

## Validation Approach

To properly evaluate signal direction issues:

1. **Collect labeled data**: Use HA reference sensors (PIR, door sensors) as ground truth
2. **Temporal splitting**: Train on early data, test on later data to avoid leakage
3. **Per-room analysis**: Evaluate each room separately
4. **Metric tracking**: Monitor AUC, accuracy, F1, MCC over time
5. **Baseline comparison**: Compare against majority-class and random baselines

The validation infrastructure in `core/validation.py` provides the foundation for this analysis.

## Conclusion

Signal direction inversions are likely caused by complex RF environment interactions, not algorithmic bugs. The current fixes prevent inverted references from corrupting scores, but true resolution requires:
- Better calibration procedures
- Directional feature engineering
- Rigorous validation against reference sensors
- Possibly accepting that some rooms may not be suitable for RF-based presence detection
