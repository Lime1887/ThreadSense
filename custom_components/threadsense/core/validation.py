"""Validation metrics for room presence model evaluation.

Computes discrimination metrics (AUC, accuracy, precision, recall, F1, MCC)
against reference labels. Designed for offline evaluation against historical
data or real-time comparison with reference sensors.

All metrics are area-level only; no person identity is involved.
"""
from __future__ import annotations

from dataclasses import dataclass
from math import sqrt
from typing import Iterable


@dataclass
class ValidationMetrics:
    """Container for validation metrics."""
    n_samples: int
    n_positive: int
    n_negative: int
    auc: float | None
    accuracy: float
    balanced_accuracy: float
    precision: float
    recall: float
    f1: float
    mcc: float
    majority_baseline_accuracy: float
    random_baseline_accuracy: float


def _roc_auc(scores: list[float], labels: list[int]) -> float | None:
    """Compute AUC using the Mann-Whitney U statistic."""
    if not scores or len(scores) != len(labels):
        return None
    pos_scores = [s for s, l in zip(scores, labels) if l == 1]
    neg_scores = [s for s, l in zip(scores, labels) if l == 0]
    if not pos_scores or not neg_scores:
        return None

    # Count concordant pairs
    concordant = 0
    total = len(pos_scores) * len(neg_scores)
    for pos in pos_scores:
        for neg in neg_scores:
            if pos > neg:
                concordant += 1
            elif pos == neg:
                concordant += 0.5
    return concordant / total if total > 0 else None


def _confusion_matrix(labels: list[int], predictions: list[int]) -> tuple[int, int, int, int]:
    """Return (TP, FP, TN, FN)."""
    tp = fp = tn = fn = 0
    for true, pred in zip(labels, predictions):
        if true == 1 and pred == 1:
            tp += 1
        elif true == 0 and pred == 1:
            fp += 1
        elif true == 0 and pred == 0:
            tn += 1
        elif true == 1 and pred == 0:
            fn += 1
    return tp, fp, tn, fn


def compute_metrics(
    scores: Iterable[float],
    labels: Iterable[int],
    threshold: float = 0.5,
) -> ValidationMetrics:
    """Compute validation metrics for binary classification.

    Args:
        scores: Predicted probabilities or scores (0-1 range recommended)
        labels: Ground truth labels (1=occupied, 0=clear)
        threshold: Classification threshold for binary predictions

    Returns:
        ValidationMetrics with all computed metrics
    """
    scores_list = list(scores)
    labels_list = list(labels)

    if len(scores_list) != len(labels_list):
        raise ValueError("scores and labels must have the same length")
    if not scores_list:
        raise ValueError("cannot compute metrics on empty data")

    n = len(scores_list)
    n_pos = sum(1 for l in labels_list if l == 1)
    n_neg = n - n_pos

    # AUC
    auc = _roc_auc(scores_list, labels_list)

    # Binary predictions
    predictions = [1 if s >= threshold else 0 for s in scores_list]

    # Confusion matrix
    tp, fp, tn, fn = _confusion_matrix(labels_list, predictions)

    # Basic metrics
    accuracy = (tp + tn) / n if n > 0 else 0.0
    balanced_accuracy = ((tp / (tp + fn) if (tp + fn) > 0 else 0) +
                        (tn / (tn + fp) if (tn + fp) > 0 else 0)) / 2

    precision = tp / (tp + fp) if (tp + fp) > 0 else 0.0
    recall = tp / (tp + fn) if (tp + fn) > 0 else 0.0
    f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) > 0 else 0.0

    # Matthews Correlation Coefficient
    denominator = sqrt((tp + fp) * (tp + fn) * (tn + fp) * (tn + fn))
    mcc = ((tp * tn - fp * fn) / denominator) if denominator > 0 else 0.0

    # Baselines
    majority_class = 1 if n_pos > n_neg else 0
    majority_baseline = sum(1 for l in labels_list if l == majority_class) / n
    random_baseline = 0.5  # Expected accuracy of random classifier

    return ValidationMetrics(
        n_samples=n,
        n_positive=n_pos,
        n_negative=n_neg,
        auc=auc,
        accuracy=accuracy,
        balanced_accuracy=balanced_accuracy,
        precision=precision,
        recall=recall,
        f1=f1,
        mcc=mcc,
        majority_baseline_accuracy=majority_baseline,
        random_baseline_accuracy=random_baseline,
    )


def temporal_split(
    timestamps: list[float],
    train_ratio: float = 0.7,
) -> tuple[list[int], list[int]]:
    """Split data into train/test sets by time to avoid leakage.

    Args:
        timestamps: List of timestamps (seconds since epoch or relative)
        train_ratio: Fraction of data to use for training (rest for testing)

    Returns:
        Tuple of (train_indices, test_indices)
    """
    if not timestamps:
        return [], []

    # Sort by timestamp
    sorted_indices = sorted(range(len(timestamps)), key=lambda i: timestamps[i])
    n_train = int(len(sorted_indices) * train_ratio)

    train_indices = sorted_indices[:n_train]
    test_indices = sorted_indices[n_train:]

    return train_indices, test_indices


def evaluate_room(
    room_id: str,
    scores: Iterable[float],
    labels: Iterable[int],
    timestamps: Iterable[float] | None = None,
    threshold: float = 0.5,
    train_ratio: float = 0.7,
) -> dict:
    """Evaluate a single room's predictions.

    Args:
        room_id: Room identifier
        scores: Predicted scores
        labels: Ground truth labels
        timestamps: Optional timestamps for temporal split
        threshold: Classification threshold
        train_ratio: Fraction of data for training (rest for testing)

    Returns:
        Dictionary with room_id and metrics
    """
    scores_list = list(scores)
    labels_list = list(labels)

    # If timestamps provided, do temporal split and evaluate on test set
    if timestamps is not None:
        timestamps_list = list(timestamps)
        if len(timestamps_list) == len(scores_list):
            train_idx, test_idx = temporal_split(timestamps_list, train_ratio=train_ratio)
            if test_idx:
                scores_list = [scores_list[i] for i in test_idx]
                labels_list = [labels_list[i] for i in test_idx]

    metrics = compute_metrics(scores_list, labels_list, threshold)

    return {
        "room_id": room_id,
        "metrics": metrics,
        "n_samples": metrics.n_samples,
        "auc": metrics.auc,
        "accuracy": metrics.accuracy,
        "balanced_accuracy": metrics.balanced_accuracy,
        "f1": metrics.f1,
        "mcc": metrics.mcc,
    }
