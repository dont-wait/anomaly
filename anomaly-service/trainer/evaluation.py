"""Threshold selection on validation and test metrics."""

import numpy as np
from sklearn.metrics import average_precision_score, precision_recall_curve, roc_auc_score


def choose_threshold(y, s):
    """Maximum F1 on validation; ties go to the higher threshold."""
    p, r, t = precision_recall_curve(y, s)
    p, r = p[:-1], r[:-1]
    f1 = np.where(p + r > 0, 2 * p * r / np.maximum(p + r, 1e-12), 0.0)
    best = len(f1) - 1 - int(np.argmax(f1[::-1]))
    return float(t[best])


def metrics(y, s, threshold):
    pred = s >= threshold
    tp, fp = int(np.sum(pred & (y == 1))), int(np.sum(pred & (y == 0)))
    fn, tn = int(np.sum(~pred & (y == 1))), int(np.sum(~pred & (y == 0)))
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return {
        "threshold": threshold,
        "precision": precision,
        "recall": recall,
        "f1": f1,
        "average_precision": float(average_precision_score(y, s)),
        "roc_auc": float(roc_auc_score(y, s)),
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "tn": tn,
    }


def evaluate(y_validation, s_validation, y_test, s_test):
    threshold = choose_threshold(y_validation, s_validation)
    return {
        "validation": metrics(y_validation, s_validation, threshold),
        "test": metrics(y_test, s_test, threshold),
    }
