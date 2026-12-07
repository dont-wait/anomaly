import hashlib
import json
import math

import numpy as np
import pytest

from app.paysim_model import (
    STEP_US,
    BundleError,
    PaySimBundle,
    PaySimBundlePredictor,
    bundle_family,
)

NAMES = [
    "log_amount",
    "hour_sin",
    "hour_cos",
    "dest_is_merchant",
    "log_dst_count_1h",
    "log_dst_count_24h",
    "log_dst_count_168h",
    "log_dst_history_count",
    "has_dst_history",
    "log_steps_since_dst_previous",
    "log_dst_prior_amount_sum",
    "log_dst_prior_mean_amount",
    "log_amount_to_dst_mean",
    "dst_mean_reference_reliable",
    "type_TRANSFER",
    "type_CASH_IN",
    "type_CASH_OUT",
    "type_PAYMENT",
    "type_DEBIT",
    "type_unknown",
]
TRANSFER_BASE = "2026-10-19T00:00:00Z"
T0 = 1_792_368_000_000_000  # 2026-10-19T00:00:00Z in microseconds, a whole hour


def iso(us):
    from datetime import datetime, timezone

    seconds, micro = divmod(us, 1_000_000)
    stamp = datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    return f"{stamp}.{micro:06d}Z"


def write_bundle(tmp_path, *, names=NAMES, kind="random_forest", scaler=None, threshold=0.5):
    """Two stumps on log_amount and has_dst_history; leaf values are probabilities."""
    index = names.index
    arrays = {
        "node_feature": np.array(
            [index("log_amount"), -1, -1, index("has_dst_history"), -1, -1], dtype=np.int32
        ),
        "node_threshold": np.array([1.0, 0.0, 0.0, 0.5, 0.0, 0.0]),
        "node_left": np.array([1, -1, -1, 1, -1, -1], dtype=np.int32),
        "node_right": np.array([2, -1, -1, 2, -1, -1], dtype=np.int32),
        "node_value": np.array([0.0, 0.1, 0.7, 0.0, 0.2, 0.6]),
        "tree_offsets": np.array([0, 3, 6], dtype=np.int64),
    }
    np.savez_compressed(tmp_path / "model.npz", **arrays)
    pre = {
        "feature_names": names,
        "scaler": scaler or {},
        "features": {"windows_steps": [1, 24, 168], "min_history": 5},
        "utc_offset_hours": 7,
    }
    (tmp_path / "preprocessing.json").write_text(json.dumps(pre))
    (tmp_path / "selection.json").write_text("{}")
    files = {
        n: hashlib.sha256((tmp_path / n).read_bytes()).hexdigest()
        for n in ("model.npz", "preprocessing.json", "selection.json")
    }
    meta = {
        "schema_version": 1,
        "family": "paysim-tabular",
        "model_kind": kind,
        "model_version": "paysim-test-v1",
        "feature_version": "paysim-tabular-test",
        "threshold": threshold,
        "files": files,
    }
    (tmp_path / "bundle.json").write_text(json.dumps(meta))
    return tmp_path


def request(us, amount, dest="ACC9", event_id="req", tx="aaaaaaa1-aaaa-4aaa-8aaa-aaaaaaaaaaa1"):
    return {
        "eventId": event_id,
        "transactionId": tx,
        "eventType": "TransferCreated",
        "occurredAt": iso(us),
        "payload": {"sourceAccountId": "ACC1", "destinationAccountId": dest, "amount": amount},
    }


def feature(bundle, vector, name):
    return float(vector[bundle.names.index(name)])


def test_features_follow_the_training_rules(tmp_path):
    bundle = PaySimBundle(write_bundle(tmp_path))
    now = T0 + 30 * STEP_US + 1_000
    prefix = [
        request(T0 + 10 * STEP_US + 5, 100.0, event_id="a"),
        request(T0 + 29 * STEP_US + 5, 300.0, event_id="b"),
        request(T0 + 30 * STEP_US - 1, 900.0, event_id="same-prior-step"),
        request(T0 + 30 * STEP_US + 500, 9_999.0, event_id="same-step"),  # same step: invisible
        request(T0 + 5 * STEP_US, 50.0, dest="OTHER", event_id="c"),  # other destination
        {
            **request(T0 + 11 * STEP_US, 70.0, event_id="d"),
            "eventType": "TransferCompleted",
        },  # not a request
    ]
    x = bundle.features(request(now, 400.0), prefix)
    assert x.dtype == np.float32

    def f(name):
        return feature(bundle, x, name)

    assert f("log_dst_history_count") == pytest.approx(math.log1p(3), rel=1e-6)
    assert f("log_dst_count_1h") == pytest.approx(
        math.log1p(2), rel=1e-6
    )  # steps 29 and 29 (900 at step 29)
    assert f("log_dst_count_24h") == pytest.approx(math.log1p(3), rel=1e-6)
    assert f("log_steps_since_dst_previous") == pytest.approx(math.log1p(1), rel=1e-6)
    assert f("log_dst_prior_amount_sum") == pytest.approx(math.log1p(1300), rel=1e-6)
    assert f("log_dst_prior_mean_amount") == pytest.approx(math.log1p(1300 / 3), rel=1e-6)
    assert f("dst_mean_reference_reliable") == 0 and f("log_amount_to_dst_mean") == 0
    assert (f("type_TRANSFER"), f("type_PAYMENT"), f("dest_is_merchant")) == (1, 0, 0)
    assert f("log_amount") == pytest.approx(math.log1p(400.0), rel=1e-6)


def test_reliable_mean_after_five_observations(tmp_path):
    bundle = PaySimBundle(write_bundle(tmp_path))
    prefix = [request(T0 + s * STEP_US, 100.0, event_id=f"e{s}") for s in range(1, 6)]
    x = bundle.features(request(T0 + 6 * STEP_US, 1000.0), prefix)
    assert feature(bundle, x, "dst_mean_reference_reliable") == 1
    assert feature(bundle, x, "log_amount_to_dst_mean") == pytest.approx(math.log1p(10), rel=1e-6)


def test_scaler_is_applied_to_scaled_columns_only(tmp_path):
    scaler = {"log_amount": {"mean": 2.0, "std": 4.0}}
    bundle = PaySimBundle(write_bundle(tmp_path, scaler=scaler))
    x = bundle.features(request(T0 + STEP_US, 100.0), [])
    assert feature(bundle, x, "log_amount") == pytest.approx(
        (math.log1p(100.0) - 2.0) / 4.0, rel=1e-6
    )
    assert feature(bundle, x, "has_dst_history") == 0


def test_forest_score_is_the_mean_of_leaf_probabilities(tmp_path):
    bundle = PaySimBundle(write_bundle(tmp_path))
    low = np.zeros(len(NAMES), dtype=np.float32)
    high = low.copy()
    high[bundle.names.index("log_amount")] = 5.0
    high[bundle.names.index("has_dst_history")] = 1.0
    assert bundle.score(low) == pytest.approx((0.1 + 0.2) / 2)
    assert bundle.score(high) == pytest.approx((0.7 + 0.6) / 2)


def test_boosting_and_logistic_kinds(tmp_path):
    bundle = PaySimBundle(write_bundle(tmp_path, kind="hist_gradient_boosting"))
    bundle.arrays["baseline"] = np.array([-1.0])
    zero = np.zeros(len(NAMES), dtype=np.float32)
    assert bundle.score(zero) == pytest.approx(1 / (1 + math.exp(-(-1.0 + 0.1 + 0.2))))
    bundle.kind = "logistic_regression"
    bundle.arrays = {"coef": np.ones(len(NAMES)), "intercept": np.array([-2.0])}
    assert bundle.score(zero) == pytest.approx(1 / (1 + math.exp(2.0)))


def test_tampered_bundle_and_balance_features_are_rejected(tmp_path):
    root = write_bundle(tmp_path)
    (root / "selection.json").write_text('{"changed": true}')
    with pytest.raises(BundleError, match="checksum"):
        PaySimBundle(root)
    other = tmp_path / "balances"
    other.mkdir()
    write_bundle(other, names=[*NAMES, "drains_account"])
    with pytest.raises(BundleError, match="balance"):
        PaySimBundle(other)


class FakeHistory:
    def __init__(self, request_event, prefix):
        self.request_event, self.prefix, self.closed = request_event, prefix, False

    def read_request_and_prefix(self, event_id):
        assert event_id == self.request_event["eventId"]
        return self.request_event, self.prefix

    def close(self):
        self.closed = True


def test_predictor_returns_a_contract_valid_prediction(tmp_path):
    root = write_bundle(tmp_path, threshold=0.4)
    req = request(T0 + 30 * STEP_US, 400.0)
    history = FakeHistory(req, [request(T0 + 29 * STEP_US, 300.0, event_id="b")])
    predictor = PaySimBundlePredictor(root, history)
    result = predictor.predict("req")
    p = result.prediction
    assert p.transaction_id == req["transactionId"] and p.model_version == "paysim-test-v1"
    assert 0 <= p.risk_score <= 1 and p.predicted_label == int(p.risk_score >= 0.4)
    assert result.request is req
    predictor.close()
    assert history.closed is True


def test_bundle_family(tmp_path):
    assert bundle_family(tmp_path) is None
    root = write_bundle(tmp_path)
    assert bundle_family(root) == "paysim-tabular"
