"""Serialise a fitted scikit-learn model as numpy arrays for app.paysim_model (no sklearn)."""

import hashlib
import json
from datetime import datetime, timezone

import numpy as np

KIND = ("logistic_regression", "random_forest", "hist_gradient_boosting")
STEP_SECONDS = 3600
UTC_OFFSET_HOURS = 7
SERVER_BLOCK_SCORE = 0.7  # the server blocks above this; see riskassessment.RiskBlockScore


def _pack(trees):
    sizes = [len(t[0]) for t in trees]
    return {
        "node_feature": np.concatenate([t[0] for t in trees]).astype(np.int32),
        "node_threshold": np.concatenate([t[1] for t in trees]).astype(np.float64),
        "node_left": np.concatenate([t[2] for t in trees]).astype(np.int32),
        "node_right": np.concatenate([t[3] for t in trees]).astype(np.int32),
        "node_value": np.concatenate([t[4] for t in trees]).astype(np.float64),
        "tree_offsets": np.concatenate([[0], np.cumsum(sizes)]).astype(np.int64),
    }


def arrays_for(kind, model):
    if kind == "logistic_regression":
        return {
            "coef": model.coef_.ravel().astype(np.float64),
            "intercept": np.array([float(model.intercept_[0])]),
        }
    trees = []
    if kind == "random_forest":
        for est in model.estimators_:
            t = est.tree_
            counts = t.value[:, 0, :]
            prob = counts[:, 1] / np.maximum(counts.sum(axis=1), 1e-300)
            leaf = t.children_left < 0
            trees.append(
                (
                    np.where(leaf, -1, t.feature),
                    np.where(leaf, 0.0, t.threshold),
                    np.where(leaf, -1, t.children_left),
                    np.where(leaf, -1, t.children_right),
                    prob,
                )
            )
        return _pack(trees)
    if kind == "hist_gradient_boosting":
        for (predictor,) in model._predictors:
            n = predictor.nodes
            leaf = n["is_leaf"].astype(bool)

            def column(name, n=n):
                return n[name].astype(np.int64)  # node indices are unsigned in scikit-learn

            trees.append(
                (
                    np.where(leaf, -1, column("feature_idx")),
                    np.where(leaf, 0.0, n["num_threshold"]),
                    np.where(leaf, -1, column("left")),
                    np.where(leaf, -1, column("right")),
                    n["value"],
                )
            )
        arrays = _pack(trees)
        arrays["baseline"] = np.array([float(np.ravel(model._baseline_prediction)[0])])
        return arrays
    raise ValueError(f"cannot export {kind}")


def _sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_bundle(out_dir, kind, model, names, scaler, threshold, model_version, selection, windows):
    out_dir.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(out_dir / "model.npz", **arrays_for(kind, model))
    pre = {
        "feature_names": names,
        "scaler": scaler,
        "features": {"windows_steps": list(windows), "min_history": 5, "use_balances": False},
        "step_seconds": STEP_SECONDS,
        "utc_offset_hours": UTC_OFFSET_HOURS,
    }
    (out_dir / "preprocessing.json").write_text(
        json.dumps(pre, indent=1, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    (out_dir / "selection.json").write_text(
        json.dumps(selection, indent=1, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    feature_version = (
        "paysim-tabular-" + hashlib.sha256(json.dumps(names).encode()).hexdigest()[:12]
    )
    meta = {
        "schema_version": 1,
        "family": "paysim-tabular",
        "model_kind": kind,
        "model_version": model_version,
        "feature_version": feature_version,
        "threshold": SERVER_BLOCK_SCORE,
        "calibration": {
            "kind": "threshold-anchored-linear",
            "raw_threshold": threshold,
            "target_threshold": SERVER_BLOCK_SCORE,
        },
        "created_at": datetime.now(timezone.utc).isoformat(),
        "files": {
            n: _sha256(out_dir / n) for n in ("model.npz", "preprocessing.json", "selection.json")
        },
        "score_policy": "Class-weighted model score; not a calibrated fraud probability.",
    }
    (out_dir / "bundle.json").write_text(json.dumps(meta, indent=1) + "\n", encoding="utf-8")
    return meta
