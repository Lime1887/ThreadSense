Add enhanced panel UI with score graphs, reliability indicators, and improved settings organization.

**New features:**

- Score history sparklines for each room (last 20 values)
- Circular gauge visualization for current score
- Reliability scoring system with detailed breakdown
- Decision explanation panel showing model internals
- Improved settings UI with grouped sections
- Enhanced button styling with hover effects

**Reliability scoring**

Each room now shows a reliability percentage based on:
- Baseline completeness (40 points)
- Occupied reference availability (30 points)
- Reference quality and separation (20 points)
- Model state (10 points)
- Quality warnings (-15 points penalty)

Reliability levels: Excellent (80%+), Good (60%+), Fair (40%+), Poor (20%+), Unreliable (<20%)

**Decision explanations**

Expandable panel showing model evaluation details:
- Current measurement value
- Baseline median and spread
- Decision boundary
- Reference status and separation
- Score logit and candidate label
- Link coverage metrics

This helps users understand why a room shows a particular state.
