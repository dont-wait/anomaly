"""Numpy-only inference for the PaySim tabular bundle.

Supported models: Random Forest, Hist Gradient Boosting or Logistic Regression. The bundle is
produced by GATv2/bigdata (`python -m bigdata.run bundle`). Features are rebuilt here from the raw
`TransferCreated` request and the strictly earlier transfer events, with the same causal rules as
training: windows are counted in one-hour steps and only earlier steps are visible.
"""

import hashlib
import json
import math
from pathlib import Path

import numpy as np

from .contracts import Prediction, PredictorResult
from .paysim_explain import explain
from .timeutil import microseconds

STEP_US = 3_600_000_000
TYPES = ["TRANSFER", "CASH_IN", "CASH_OUT", "PAYMENT", "DEBIT"]
BALANCE_FEATURES = {
    "log_old_balance_orig",
    "orig_balance_zero",
    "log_amount_to_orig_balance",
    "drains_account",
    "log_old_balance_dest",
    "dest_balance_zero",
}
SUPPORTED_FAMILY = "paysim-tabular"
CALIBRATION_EPSILON = 1e-6


class BundleError(ValueError):
    pass


class PaySimBundle:
    def __init__(self, path):
        root = Path(path)
        try:
            self.meta = json.loads((root / "bundle.json").read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise BundleError(f"cannot read bundle.json in {root}") from error
        if self.meta.get("family") != SUPPORTED_FAMILY or self.meta.get("schema_version") != 1:
            raise BundleError("not a paysim-tabular schema 1 bundle")
        for name, digest in self.meta["files"].items():
            actual = hashlib.sha256((root / name).read_bytes()).hexdigest()
            if actual != digest:
                raise BundleError(f"{name} does not match the checksum in bundle.json")
        pre = json.loads((root / "preprocessing.json").read_text(encoding="utf-8"))
        self.names = pre["feature_names"]
        unsupported = sorted(set(self.names) & BALANCE_FEATURES)
        if unsupported:
            raise BundleError(
                f"bundle needs balance features {unsupported}; the banking history does not carry "
                "balances, export the no-balance configuration instead"
            )
        self.scaler = pre["scaler"]
        self.windows = list(pre["features"]["windows_steps"])
        self.min_history = int(pre["features"]["min_history"])
        self.utc_offset_hours = int(pre.get("utc_offset_hours", 7))
        self.kind = self.meta["model_kind"]
        with np.load(root / "model.npz", allow_pickle=False) as data:
            self.arrays = {key: data[key] for key in data.files}
        self.model_version = self.meta["model_version"]
        self.feature_version = self.meta["feature_version"]
        self.threshold = float(self.meta["threshold"])
        # Published scores are anchored so the model's best-F1 cut-off lands on `threshold`
        # (the server blocks above 0.7). raw_threshold is the cut-off in raw model units.
        calibration = self.meta.get("calibration")
        self.raw_threshold = float(calibration["raw_threshold"]) if calibration else self.threshold

    def features(self, request, prefix):
        """Scaled float32 vector for a TransferCreated request given earlier transfer events."""
        payload = request.get("payload") or {}
        amount = float(payload["amount"])
        destination = payload.get("destinationAccountId")
        at = microseconds(request["occurredAt"])
        step = at // STEP_US
        history = []
        for event in prefix:
            if event.get("eventType") != "TransferCreated":
                continue
            p = event.get("payload") or {}
            if p.get("destinationAccountId") != destination:
                continue
            event_step = microseconds(event["occurredAt"]) // STEP_US
            if event_step < step:
                history.append((event_step, float(p["amount"])))
        n = len(history)
        total = sum(a for _, a in history)
        mean = total / n if n else 0.0
        reliable = n >= self.min_history
        hour = (step + self.utc_offset_hours) % 24
        raw = {
            "log_amount": math.log1p(amount),
            "hour_sin": math.sin(2 * math.pi * hour / 24),
            "hour_cos": math.cos(2 * math.pi * hour / 24),
            "dest_is_merchant": 0.0,
            "log_dst_history_count": math.log1p(n),
            "has_dst_history": float(n > 0),
            "log_steps_since_dst_previous": math.log1p(step - max(s for s, _ in history))
            if n
            else 0.0,
            "log_dst_prior_amount_sum": math.log1p(total),
            "log_dst_prior_mean_amount": math.log1p(mean),
            "log_amount_to_dst_mean": math.log1p(amount / mean) if reliable and mean > 0 else 0.0,
            "dst_mean_reference_reliable": float(reliable),
        }
        for window in self.windows:
            raw[f"log_dst_count_{window}h"] = math.log1p(
                sum(1 for s, _ in history if s >= step - window)
            )
        for kind in TYPES + ["unknown"]:
            raw[f"type_{kind}"] = 1.0 if kind == "TRANSFER" else 0.0
        missing = [name for name in self.names if name not in raw]
        if missing:
            raise BundleError(f"feature builder does not implement {missing}")
        vector = []
        for name in self.names:
            value = raw[name]
            if name in self.scaler:
                value = (value - self.scaler[name]["mean"]) / self.scaler[name]["std"]
            vector.append(value)
        return np.asarray(vector, dtype=np.float32)

    def score(self, x):
        a = self.arrays
        if self.kind == "logistic_regression":
            z = float(np.dot(a["coef"], x) + a["intercept"][0])
            return 1.0 / (1.0 + math.exp(-z))
        offsets = a["tree_offsets"]
        n_trees = len(offsets) - 1
        feat, thr, left, right, value = (
            a["node_feature"],
            a["node_threshold"],
            a["node_left"],
            a["node_right"],
            a["node_value"],
        )
        total = 0.0
        for tree in range(n_trees):
            offset = int(offsets[tree])
            i = 0
            while feat[offset + i] >= 0:
                i = (
                    left[offset + i]
                    if x[feat[offset + i]] <= thr[offset + i]
                    else right[offset + i]
                )
            total += float(value[offset + i])
        if self.kind == "random_forest":
            return min(max(total / n_trees, 0.0), 1.0)
        return 1.0 / (1.0 + math.exp(-(float(a["baseline"][0]) + total)))


def _calibrate(raw, raw_threshold, threshold):
    """Monotone map of a raw score so raw >= raw_threshold exactly when the result >= threshold."""
    if raw_threshold == threshold:
        return raw
    if raw >= raw_threshold:
        span = max(1.0 - raw_threshold, 1e-12)
        floor = threshold + CALIBRATION_EPSILON
        return min(floor + (1.0 - floor) * (raw - raw_threshold) / span, 1.0)
    return min(threshold * raw / raw_threshold, threshold - CALIBRATION_EPSILON)


class PaySimBundlePredictor:
    """Same predict(event_id) contract as LocalBundlePredictor, for a PaySim tabular bundle."""

    def __init__(self, bundle_path, history):
        if history is None:
            raise ValueError("history reader is required")
        self.history = history
        self.bundle = PaySimBundle(bundle_path)

    def predict(self, event_id):
        request, prefix = self.history.read_request_and_prefix(event_id)
        x = self.bundle.features(request, prefix)
        raw = self.bundle.score(x)
        b = self.bundle
        score = _calibrate(raw, b.raw_threshold, b.threshold)
        factors, scenarios = explain(b, x)
        transaction_id = request.get("transactionId") or request.get("transaction_id")
        payload = {
            "transaction_id": transaction_id,
            "risk_score": score,
            "predicted_label": int(score >= self.bundle.threshold),
            "threshold": self.bundle.threshold,
            "model_version": self.bundle.model_version,
            "feature_version": self.bundle.feature_version,
        }
        return PredictorResult(
            prediction=Prediction.from_payload(payload),
            request=request,
            factors=factors,
            scenarios=scenarios,
        )

    def close(self):
        close = getattr(self.history, "close", None)
        if close is not None:
            close()


def bundle_family(path):
    """Return the bundle family declared in bundle.json, or None when it cannot be read."""
    try:
        return json.loads((Path(path) / "bundle.json").read_text(encoding="utf-8")).get("family")
    except (OSError, ValueError):
        return None
