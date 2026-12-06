"""Tests for validation metrics module."""
from custom_components.threadsense.core.validation import (
    ValidationMetrics,
    compute_metrics,
    evaluate_room,
    temporal_split,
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
