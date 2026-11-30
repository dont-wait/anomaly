"""Causal tabular features, vectorised with numpy (no Spark needed).

A transaction only sees rows of the same destination from strictly earlier steps. Names, order and
formulas match the no-balance feature set of the Spark pipeline and of app.paysim_model, so a bundle
trained here is served by the same code.
"""

import math

import numpy as np

from .data import TYPES

WINDOWS = (1, 24, 168)
MIN_HISTORY = 5
KEY_STRIDE = 1 << 20


def feature_names(windows=WINDOWS):
    names = ["log_amount", "hour_sin", "hour_cos", "dest_is_merchant"]
    names += [f"log_dst_count_{w}h" for w in windows]
    names += [
        "log_dst_history_count",
        "has_dst_history",
        "log_steps_since_dst_previous",
        "log_dst_prior_amount_sum",
        "log_dst_prior_mean_amount",
        "log_amount_to_dst_mean",
        "dst_mean_reference_reliable",
    ]
    names += [f"type_{t}" for t in TYPES + ["unknown"]]
    return names


def build(data, windows=WINDOWS, min_history=MIN_HISTORY):
    """Unscaled float64 feature matrix in the order of feature_names()."""
    order = np.lexsort((data.step, data.dst))
    step = data.step[order].astype(np.int64)
    dst = data.dst[order]
    amount = data.amount[order]
    key = dst * KEY_STRIDE + step
    left = np.searchsorted(
        key, key, side="left"
    )  # rows of this destination in earlier steps end here
    first = np.searchsorted(key, dst * KEY_STRIDE, side="left")
    n_prior = left - first
    cumulative = np.concatenate([[0.0], np.cumsum(amount)])
    total = cumulative[left] - cumulative[first]
    has = n_prior > 0
    mean = np.where(has, total / np.maximum(n_prior, 1), 0.0)
    reliable = n_prior >= min_history
    prev_step = step[np.maximum(left - 1, 0)]
    hour = (step - 1) % 24
    cols = {
        "log_amount": np.log1p(amount),
        "hour_sin": np.sin(2 * math.pi * hour / 24),
        "hour_cos": np.cos(2 * math.pi * hour / 24),
        "dest_is_merchant": data.is_merchant[order].astype(np.float64),
    }
    for w in windows:
        lo = np.searchsorted(key, dst * KEY_STRIDE + np.maximum(step - w, 0), side="left")
        cols[f"log_dst_count_{w}h"] = np.log1p((left - lo).astype(np.float64))
    cols["log_dst_history_count"] = np.log1p(n_prior.astype(np.float64))
    cols["has_dst_history"] = has.astype(np.float64)
    cols["log_steps_since_dst_previous"] = np.where(
        has, np.log1p(np.maximum(step - prev_step, 0)), 0.0
    )
    cols["log_dst_prior_amount_sum"] = np.log1p(total)
    cols["log_dst_prior_mean_amount"] = np.log1p(mean)
    cols["log_amount_to_dst_mean"] = np.where(
        reliable & (mean > 0), np.log1p(amount / np.maximum(mean, 1e-300)), 0.0
    )
    cols["dst_mean_reference_reliable"] = reliable.astype(np.float64)
    type_id = data.type_id[order]
    for i, t in enumerate(TYPES):
        cols[f"type_{t}"] = (type_id == i).astype(np.float64)
    cols["type_unknown"] = np.zeros(len(step))
    names = feature_names(windows)
    matrix = np.empty((len(step), len(names)), dtype=np.float64)
    for j, name in enumerate(names):
        matrix[:, j] = cols[name]
    out = np.empty_like(matrix)
    out[order] = matrix
    return out, names


def fit_scaler(matrix, names, train_mask):
    """Mean and population std of the log_* columns, fit on train only."""
    scaler = {}
    for j, name in enumerate(names):
        if name.startswith("log_"):
            column = matrix[train_mask, j]
            std = float(column.std())
            scaler[name] = {"mean": float(column.mean()), "std": std if std > 0 else 1.0}
    return scaler


def apply_scaler(matrix, names, scaler):
    out = matrix.copy()
    for j, name in enumerate(names):
        if name in scaler:
            out[:, j] = (out[:, j] - scaler[name]["mean"]) / scaler[name]["std"]
    return out.astype(np.float32)
