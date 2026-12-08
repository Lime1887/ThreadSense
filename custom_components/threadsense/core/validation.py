"""Validation metrics for room presence model evaluation.

Computes discrimination metrics (AUC, accuracy, precision, recall, F1, MCC)
against reference labels. Designed for offline evaluation against historical
data or real-time comparison with reference sensors.

All metrics are area-level only; no person identity is involved.
"""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from math import sqrt
from random import Random
from collections.abc import Iterable, Sequence
from typing import Any


@dataclass
class ValidationMetrics:
    """Container for validation metrics.

    ``n_samples`` counts only covered rows (non-``None`` scores);
    ``coverage`` is the fraction of all input rows that were covered.
    ``balanced_accuracy`` is ``None`` when either class is absent — a
    single-class set has no meaningful balanced accuracy.
    """
    n_samples: int
    n_positive: int
    n_negative: int
    auc: float | None
    accuracy: float
    balanced_accuracy: float | None
    precision: float
    recall: float
    f1: float
    mcc: float
    majority_baseline_accuracy: float
    random_baseline_accuracy: float
    coverage: float = 1.0


def _roc_auc(scores: Sequence[float], labels: Sequence[int]) -> float | None:
    """Compute AUC (Mann-Whitney) in O(n log n) via sorted neg scores."""
    pos = sorted(s for s, l in zip(scores, labels) if l == 1)
    neg = sorted(s for s, l in zip(scores, labels) if l == 0)
    if not pos or not neg:
        return None
    wins = 0.0
    for p in pos:
        lo = bisect_left(neg, p)
        hi = bisect_right(neg, p)
        wins += lo + 0.5 * (hi - lo)
    return wins / (len(pos) * len(neg))


def _confusion_matrix(labels: Sequence[int], predictions: Sequence[int]) -> tuple[int, int, int, int]:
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
    scores: Iterable[float | None],
    labels: Iterable[int],
    threshold: float = 0.5,
) -> ValidationMetrics:
    """Compute validation metrics for binary classification.

    Args:
        scores: Predicted probabilities or scores (0-1 range recommended);
            ``None`` marks uncovered/unknown samples and is excluded from
            every metric — ``coverage`` reports the covered fraction.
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

    total = len(scores_list)
    covered = [(s, l) for s, l in zip(scores_list, labels_list) if s is not None]
    coverage = len(covered) / total
    scores_list = [s for s, _ in covered]
    labels_list = [l for _, l in covered]
    n = len(scores_list)
    n_pos = sum(1 for l in labels_list if l == 1)
    n_neg = n - n_pos

    if n == 0:
        return ValidationMetrics(
            n_samples=0, n_positive=0, n_negative=0, auc=None,
            accuracy=0.0, balanced_accuracy=None, precision=0.0, recall=0.0,
            f1=0.0, mcc=0.0, majority_baseline_accuracy=0.0,
            random_baseline_accuracy=0.5, coverage=0.0)

    # AUC
    auc = _roc_auc(scores_list, labels_list)

    # Binary predictions
    predictions = [1 if s >= threshold else 0 for s in scores_list]

    # Confusion matrix
    tp, fp, tn, fn = _confusion_matrix(labels_list, predictions)

    # Basic metrics
    accuracy = (tp + tn) / n if n > 0 else 0.0
    # Balanced accuracy needs both classes; a single-class set reports None.
    balanced_accuracy = None
    if n_pos > 0 and n_neg > 0:
        balanced_accuracy = ((tp / (tp + fn)) + (tn / (tn + fp))) / 2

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
        coverage=coverage,
    )


def youden_threshold(scores: Iterable[float], labels: Iterable[int]) -> float | None:
    """Threshold maximizing Youden's J (TPR - FPR) on the given data.

    Candidate thresholds are the observed score midpoints; returns ``None``
    when either class is absent.
    """
    pairs = sorted((s, l) for s, l in zip(scores, labels))
    n_pos = sum(l for _, l in pairs)
    n_neg = len(pairs) - n_pos
    if not pairs or n_pos == 0 or n_neg == 0:
        return None
    best_t, best_j = 0.5, -1.0
    # Sweep candidate cut points; predict positive when score >= t.
    candidates = sorted({s for s, _ in pairs})
    boundaries = [candidates[0] - 1e-9] + [
        (a + b) / 2 for a, b in zip(candidates, candidates[1:])] + [candidates[-1] + 1e-9]
    for t in boundaries:
        tp = fp = 0
        for s, l in pairs:
            if s >= t:
                if l == 1:
                    tp += 1
                else:
                    fp += 1
        tpr = tp / n_pos
        fpr = fp / n_neg
        j = tpr - fpr
        if j > best_j:
            best_j, best_t = j, t
    return best_t


def event_metrics(
    timestamps: Sequence[float],
    scores: Sequence[float | None],
    labels: Sequence[int],
    threshold: float = 0.5,
) -> dict[str, Any]:
    """Event-based metrics aligned on reference-label episodes.

    - ``detection_latency_seconds``: per entry episode (label 0->1), the
      delay until the score first crosses ``threshold``; episodes never
      detected are reported as ``None`` and counted in
      ``missed_entries``.
    - ``hold_seconds``: per exit episode (label 1->0), how long the score
      stayed at/above ``threshold`` after the reference cleared; episodes
      still elevated at the end of the recording are censored (``None``).
    - ``false_alarms_per_hour``: contiguous above-threshold runs during
      label-0 periods, per hour of empty reference time.
    """
    n = min(len(timestamps), len(scores), len(labels))
    if n == 0:
        return {"detection_latency_seconds": [], "mean_detection_latency_seconds": None,
                "missed_entries": 0, "hold_seconds": [], "mean_hold_seconds": None,
                "censored_exits": 0, "false_alarms_per_hour": None}
    ts, sc, lb = timestamps[:n], scores[:n], labels[:n]

    latencies: list[float] = []
    missed = 0
    holds: list[float] = []
    censored = 0
    false_alarms = 0
    empty_seconds = 0.0

    def episode_end(start: int, want: int) -> int:
        """First index >= start still inside the same label run, or n."""
        j = start
        while j < n and lb[j] == want:
            j += 1
        return j

    for i in range(n):
        if lb[i] == 1 and (i == 0 or lb[i - 1] == 0):
            # Entry episode: first covered score >= threshold inside it.
            end = episode_end(i, 1)
            hit = next((k for k in range(i, end)
                        if (v := sc[k]) is not None and v >= threshold), None)
            if hit is None:
                missed += 1
            else:
                latencies.append(ts[hit] - ts[i])
        elif i > 0 and lb[i] == 0 and lb[i - 1] == 1:
            # Exit episode (a real 1->0 transition; an initial label-0 run is
            # just the recording starting empty, not a departure): first
            # covered score < threshold inside it.
            end = episode_end(i, 0)
            cleared = next((k for k in range(i, end)
                            if (v := sc[k]) is not None and v < threshold), None)
            if cleared is None:
                censored += 1
            else:
                holds.append(ts[cleared] - ts[i])
        # Empty time and false-alarm runs (contiguous above-threshold
        # covered scores while the reference says empty).
        if lb[i] == 0:
            if i + 1 < n and lb[i + 1] == 0:
                empty_seconds += ts[i + 1] - ts[i]
            cur = sc[i]
            prev = sc[i - 1] if i > 0 else None
            above = cur is not None and cur >= threshold
            prev_above = (i > 0 and lb[i - 1] == 0
                          and prev is not None and prev >= threshold)
            if above and not prev_above:
                false_alarms += 1

    fa_per_hour = (false_alarms / (empty_seconds / 3600.0)
                   if empty_seconds > 0 else None)
    return {
        "detection_latency_seconds": [round(v, 3) for v in latencies],
        "mean_detection_latency_seconds": (round(sum(latencies) / len(latencies), 3)
                                           if latencies else None),
        "missed_entries": missed,
        "hold_seconds": [round(v, 3) for v in holds],
        "mean_hold_seconds": (round(sum(holds) / len(holds), 3)
                              if holds else None),
        "censored_exits": censored,
        "false_alarms_per_hour": (round(fa_per_hour, 3)
                                  if fa_per_hour is not None else None),
    }


def block_bootstrap_ci(
    scores: Sequence[float | None],
    labels: Sequence[int],
    timestamps: Sequence[float],
    statistic=_roc_auc,
    block_seconds: float = 600.0,
    replicates: int = 200,
    seed: int = 0,
) -> tuple[float, float] | None:
    """Percentile CI for a statistic via block bootstrap.

    Blocks are contiguous ``block_seconds`` windows of the recording —
    longer than the ~10 min autocorrelation length of room presence — and
    are resampled with replacement. Returns ``(lo, hi)`` at 2.5%/97.5%, or
    ``None`` when the data cannot support the statistic (single class,
    too few blocks).
    """
    n = min(len(scores), len(labels), len(timestamps))
    if n < 4:
        return None
    ts, sc, lb = timestamps[:n], scores[:n], labels[:n]
    covered = [(t, s, l) for t, s, l in zip(ts, sc, lb) if s is not None]
    if not covered:
        return None
    # Group covered samples into contiguous time blocks.
    blocks: list[list[tuple[float, int]]] = []
    start = covered[0][0]
    current: list[tuple[float, int]] = []
    for t, s, l in covered:
        if t - start >= block_seconds and current:
            blocks.append(current)
            current = []
            start = t
        current.append((s, l))
    if current:
        blocks.append(current)
    if len(blocks) < 4:
        return None
    rng = Random(seed)
    values = []
    for _ in range(replicates):
        sample_blocks = [blocks[rng.randrange(len(blocks))] for _ in blocks]
        flat = [pair for block in sample_blocks for pair in block]
        s = [p[0] for p in flat]
        l = [p[1] for p in flat]
        value = statistic(s, l)
        if value is not None:
            values.append(value)
    if len(values) < 20:
        return None
    values.sort()
    lo = values[int(0.025 * (len(values) - 1))]
    hi = values[int(0.975 * (len(values) - 1))]
    return round(lo, 4), round(hi, 4)


def temporal_split(
    timestamps: Sequence[float],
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
    scores: Iterable[float | None],
    labels: Iterable[int],
    timestamps: Iterable[float] | None = None,
    threshold: float = 0.5,
    train_ratio: float = 0.7,
    bootstrap_replicates: int = 200,
) -> dict[str, object]:
    """Evaluate a single room's predictions.

    The classification threshold is chosen on the *training* part of a
    temporal split (Youden's J) and only then applied to the held-out test
    part, so the reported metrics are not fit on the data they score.
    Without timestamps the whole series is used for both steps and
    ``threshold_source`` says ``"full_series"``. ``None`` scores count as
    uncovered and are excluded from metrics but reported via ``coverage``.

    Args:
        room_id: Room identifier
        scores: Predicted scores (``None`` = unknown/uncovered)
        labels: Ground truth labels
        timestamps: Optional timestamps for temporal split and event metrics
        threshold: Fallback threshold when Youden's J cannot be computed
        train_ratio: Fraction of data for training (rest for testing)
        bootstrap_replicates: Block-bootstrap replicates for the AUC CI
            (0 disables)

    Returns:
        Dictionary with room_id, metrics, thresholds and event metrics
    """
    scores_list = list(scores)
    labels_list = list(labels)
    timestamps_list = list(timestamps) if timestamps is not None else None

    train_idx: list[int] = []
    test_idx: list[int] = []
    threshold_source = "full_series"
    if (timestamps_list is not None
            and len(timestamps_list) == len(scores_list)):
        train_idx, test_idx = temporal_split(timestamps_list, train_ratio=train_ratio)
        threshold_source = "temporal_split" if test_idx else "full_series"
    if not test_idx:
        # No usable split: threshold and metrics share the full series.
        eval_idx = list(range(len(scores_list)))
        youden_idx = list(range(len(scores_list)))
    else:
        eval_idx = test_idx
        youden_idx = train_idx

    train_scores = [s for i in youden_idx if (s := scores_list[i]) is not None]
    train_labels = [labels_list[i] for i in youden_idx
                    if scores_list[i] is not None]
    youden = youden_threshold(train_scores, train_labels)
    chosen = youden if youden is not None else threshold

    eval_scores = [scores_list[i] for i in eval_idx]
    eval_labels = [labels_list[i] for i in eval_idx]
    metrics = compute_metrics(eval_scores, eval_labels, chosen)

    result: dict[str, object] = {
        "room_id": room_id,
        "metrics": metrics,
        "n_samples": metrics.n_samples,
        "coverage": metrics.coverage,
        "auc": metrics.auc,
        "accuracy": metrics.accuracy,
        "balanced_accuracy": metrics.balanced_accuracy,
        "f1": metrics.f1,
        "mcc": metrics.mcc,
        "threshold": chosen,
        "threshold_source": threshold_source,
        "youden_threshold": youden,
        "default_threshold": threshold,
    }

    if timestamps_list is not None and len(timestamps_list) == len(scores_list):
        eval_ts = [timestamps_list[i] for i in eval_idx]
        result["events"] = event_metrics(eval_ts, eval_scores, eval_labels, chosen)
        if bootstrap_replicates > 0:
            ci = block_bootstrap_ci(eval_scores, eval_labels, eval_ts,
                                    replicates=bootstrap_replicates)
            if ci is not None:
                result["auc_ci95"] = list(ci)
    return result
