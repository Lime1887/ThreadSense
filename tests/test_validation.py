"""Tests for validation metrics module."""
from custom_components.threadsense.core.validation import (
    ValidationMetrics,
    block_bootstrap_ci,
    compute_metrics,
    evaluate_room,
    event_metrics,
    temporal_split,
    youden_threshold,
)


def test_compute_metrics_perfect_classification():
    """Perfect classifier should have AUC=1, accuracy=1, all metrics=1."""
    scores = [0.9, 0.8, 0.7, 0.2, 0.1, 0.05]
    labels = [1, 1, 1, 0, 0, 0]
    metrics = compute_metrics(scores, labels, threshold=0.5)

    assert metrics.auc == 1.0
    assert metrics.accuracy == 1.0
    assert metrics.balanced_accuracy == 1.0
    assert metrics.precision == 1.0
    assert metrics.recall == 1.0
    assert metrics.f1 == 1.0
    assert metrics.mcc == 1.0


def test_compute_metrics_random_classifier():
    """Random classifier should have AUC~0.5, accuracy~0.5."""
    scores = [0.5, 0.5, 0.5, 0.5, 0.5, 0.5]
    labels = [1, 0, 1, 0, 1, 0]
    metrics = compute_metrics(scores, labels, threshold=0.5)

    assert metrics.auc == 0.5
    assert metrics.accuracy == 0.5
    assert metrics.balanced_accuracy == 0.5


def test_compute_metrics_all_positive():
    """All positive labels should have recall depending on threshold."""
    scores = [0.9, 0.8, 0.3, 0.2]
    labels = [1, 1, 1, 1]
    metrics = compute_metrics(scores, labels, threshold=0.5)

    # With threshold=0.5, only 0.9 and 0.8 are predicted positive
    # TP=2, FN=2, so recall = 2/(2+2) = 0.5
    assert metrics.recall == 0.5
    assert metrics.precision == 1.0  # No false positives
    assert metrics.accuracy == 0.5  # Half correct (2 TP, 2 FN)


def test_compute_metrics_all_negative():
    """All negative labels should have specificity=1."""
    scores = [0.1, 0.2, 0.8, 0.9]
    labels = [0, 0, 0, 0]
    metrics = compute_metrics(scores, labels, threshold=0.5)

    assert metrics.accuracy == 0.5  # Half correct (2 TN, 2 FP)
    assert metrics.precision == 0.0  # No true positives
    assert metrics.recall == 0.0  # No positives to detect


def test_compute_metrics_imbalanced_data():
    """Imbalanced data should show balanced accuracy vs regular accuracy."""
    # 90% negative, 10% positive
    scores = [0.1] * 9 + [0.9]
    labels = [0] * 9 + [1]
    metrics = compute_metrics(scores, labels, threshold=0.5)

    assert metrics.accuracy == 1.0  # Perfect classification
    assert metrics.balanced_accuracy == 1.0
    assert metrics.n_positive == 1
    assert metrics.n_negative == 9
    assert metrics.majority_baseline_accuracy == 0.9  # 90% are negative


def test_compute_metrics_empty_data():
    """Empty data should raise error."""
    try:
        compute_metrics([], [])
        assert False, "Should have raised ValueError"
    except ValueError as e:
        assert "empty" in str(e).lower()


def test_compute_metrics_mismatched_lengths():
    """Mismatched scores/labels should raise error."""
    try:
        compute_metrics([0.5, 0.6], [1])
        assert False, "Should have raised ValueError"
    except ValueError as e:
        assert "same length" in str(e).lower()


def test_temporal_split():
    """Temporal split should respect time ordering."""
    timestamps = [100, 200, 300, 400, 500, 600, 700, 800, 900, 1000]
    train_idx, test_idx = temporal_split(timestamps, train_ratio=0.7)

    assert len(train_idx) == 7
    assert len(test_idx) == 3
    # Train should be earlier timestamps
    assert max(timestamps[i] for i in train_idx) < min(timestamps[i] for i in test_idx)


def test_temporal_split_empty():
    """Empty timestamps should return empty lists."""
    train_idx, test_idx = temporal_split([])
    assert train_idx == []
    assert test_idx == []


def test_evaluate_room_basic():
    """evaluate_room should return metrics dictionary."""
    scores = [0.9, 0.8, 0.2, 0.1]
    labels = [1, 1, 0, 0]
    result = evaluate_room("test_room", scores, labels)

    assert result["room_id"] == "test_room"
    assert result["auc"] == 1.0
    assert result["accuracy"] == 1.0
    assert result["n_samples"] == 4


def test_evaluate_room_with_temporal_split():
    """evaluate_room should use temporal split when timestamps provided."""
    # Create data where test set has both positive and negative samples
    scores = [0.1, 0.2, 0.3, 0.8, 0.9, 0.95]
    labels = [0, 0, 0, 1, 1, 1]
    timestamps = [100, 200, 300, 400, 500, 600]

    result = evaluate_room("test_room", scores, labels, timestamps=timestamps, train_ratio=0.5)

    # Should only evaluate on test set (last 3 samples)
    assert result["n_samples"] == 3
    # Test set is [0.8, 0.9, 0.95] with labels [1, 1, 1]
    # All positive, so AUC is None (no negative samples)
    assert result["auc"] is None
    assert result["accuracy"] == 1.0  # All correctly classified as positive


def test_validation_metrics_dataclass():
    """ValidationMetrics should be a proper dataclass."""
    metrics = ValidationMetrics(
        n_samples=10,
        n_positive=3,
        n_negative=7,
        auc=0.85,
        accuracy=0.8,
        balanced_accuracy=0.75,
        precision=0.7,
        recall=0.6,
        f1=0.65,
        mcc=0.5,
        majority_baseline_accuracy=0.7,
        random_baseline_accuracy=0.5,
    )

    assert metrics.n_samples == 10
    assert metrics.auc == 0.85
    assert metrics.accuracy == 0.8


def test_compute_metrics_none_scores_report_coverage():
    scores = [0.9, None, 0.1, None, 0.8, 0.2]
    labels = [1, 1, 0, 0, 1, 0]
    metrics = compute_metrics(scores, labels, threshold=0.5)
    assert metrics.coverage == 4 / 6
    assert metrics.n_samples == 4
    # Metrics use only covered rows: perfect on the covered subset.
    assert metrics.accuracy == 1.0
    assert metrics.auc == 1.0


def test_compute_metrics_all_none_scores():
    metrics = compute_metrics([None, None], [1, 0])
    assert metrics.coverage == 0.0
    assert metrics.n_samples == 0
    assert metrics.auc is None
    assert metrics.balanced_accuracy is None


def test_balanced_accuracy_none_when_class_missing():
    metrics = compute_metrics([0.9, 0.8], [1, 1])
    assert metrics.balanced_accuracy is None
    metrics = compute_metrics([0.1, 0.2], [0, 0])
    assert metrics.balanced_accuracy is None


def test_youden_threshold_picks_separating_cut():
    scores = [0.1, 0.2, 0.3, 0.7, 0.8, 0.9]
    labels = [0, 0, 0, 1, 1, 1]
    t = youden_threshold(scores, labels)
    assert t is not None and 0.3 < t < 0.7
    assert youden_threshold([0.5], [1]) is None


def test_event_metrics_detects_latency_hold_and_false_alarms():
    # 10 s cadence; empty for 50 s, occupied 50-110 s, empty again.
    ts = [i * 10 for i in range(16)]
    labels = [0] * 5 + [1] * 6 + [0] * 5
    scores = [0.1] * 5 + [0.2, 0.9, 0.9, 0.9, 0.9, 0.9] + [0.9, 0.8, 0.7, 0.2, 0.1]
    ev = event_metrics(ts, scores, labels, threshold=0.5)
    # Entry at t=50: score crosses at t=60 -> latency 10 s.
    assert ev["detection_latency_seconds"] == [10.0]
    assert ev["mean_detection_latency_seconds"] == 10.0
    # Exit at t=110: score stays >=0.5 at t=110 (0.9), t=120 (0.8), t=130
    # (0.7), clears at t=140 (0.2) -> hold 30 s.
    assert ev["hold_seconds"] == [30.0]
    # False alarms: the elevated tail during the label-0 stretch counts as
    # one contiguous run; empty time = 50 + 40 s -> rate sanity check.
    assert ev["false_alarms_per_hour"] is not None
    assert ev["false_alarms_per_hour"] > 0


def test_block_bootstrap_ci_bounds_auc():
    import random
    rng = random.Random(7)
    ts = [i * 30 for i in range(200)]
    labels = [i // 20 % 2 for i in range(200)]
    scores = [0.8 if l else 0.2 for l in labels]
    scores = [min(0.99, max(0.01, s + rng.gauss(0, 0.05))) for s in scores]
    ci = block_bootstrap_ci(scores, labels, ts, replicates=50, seed=1)
    assert ci is not None
    lo, hi = ci
    assert 0.5 <= lo <= hi <= 1.0
    assert block_bootstrap_ci([0.5] * 10, [1] * 10, list(range(10))) is None


def test_evaluate_room_selects_threshold_on_train_split():
    # Imperfect scores: Youden on train picks a cut that separates the
    # classes; metrics are computed on the held-out test part only.
    scores = [0.05, 0.6, 0.1, 0.7, 0.15, 0.9]
    labels = [0, 1, 0, 1, 0, 1]
    timestamps = [100, 200, 300, 400, 500, 600]
    result = evaluate_room("r", scores, labels, timestamps=timestamps,
                           train_ratio=0.5, bootstrap_replicates=0)
    assert result["threshold_source"] == "temporal_split"
    assert result["youden_threshold"] is not None
    assert result["threshold"] == result["youden_threshold"]
    assert result["n_samples"] == 3  # only the test part is scored
    assert "events" in result
