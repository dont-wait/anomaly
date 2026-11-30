import math

import numpy as np
import pytest
from test_paysim_model import NAMES, STEP_US, T0, FakeHistory, request, write_bundle

from app import paysim_explain
from app.contracts import Prediction
from app.paysim_model import PaySimBundle, PaySimBundlePredictor, _calibrate

SCALER = {
    "log_amount": {"mean": 10.0, "std": 2.0},
    "log_dst_count_1h": {"mean": 0.1, "std": 0.3},
    "log_dst_count_24h": {"mean": 0.3, "std": 0.6},
    "log_amount_to_dst_mean": {"mean": 0.2, "std": 0.5},
    "log_dst_history_count": {"mean": 0.5, "std": 0.9},
    "log_steps_since_dst_previous": {"mean": 1.0, "std": 1.0},
}


@pytest.fixture
def bundle(tmp_path):
    return PaySimBundle(write_bundle(tmp_path, scaler=SCALER))


def vector(bundle, **raw):
    """Scaled model input from raw (unscaled) feature values; unspecified features are 0."""
    x = np.zeros(len(NAMES), dtype=np.float32)
    for name, value in raw.items():
        scale = bundle.scaler.get(name)
        x[NAMES.index(name)] = (value - scale["mean"]) / scale["std"] if scale else value
    return x


def codes(scenarios):
    return {s["code"] for s in scenarios}


def test_calibration_anchors_the_best_f1_cutoff_to_the_server_threshold():
    raw_t, target = 0.989, 0.7
    below, at, above = (_calibrate(r, raw_t, target) for r in (0.988999, 0.989, 0.9995))
    assert below < target <= at < above <= 1.0
    assert _calibrate(0.0, raw_t, target) == 0.0 and _calibrate(1.0, raw_t, target) == 1.0
    scores = np.linspace(0, 1, 2001)
    mapped = np.array([_calibrate(float(s), raw_t, target) for s in scores])
    assert np.all(np.diff(mapped) >= 0)
    assert np.array_equal(scores >= raw_t, mapped >= target)
    assert np.array_equal(scores >= raw_t, mapped > 0.7)  # the server blocks when score > 0.7


def test_predictor_publishes_a_calibrated_score_with_a_consistent_label(tmp_path):
    root = write_bundle(tmp_path)
    import json

    meta = json.loads((root / "bundle.json").read_text())
    meta["threshold"] = 0.7
    meta["calibration"] = {
        "kind": "threshold-anchored-linear",
        "raw_threshold": 0.4,
        "target_threshold": 0.7,
    }
    (root / "bundle.json").write_text(json.dumps(meta))
    req = request(T0 + 30 * STEP_US, 400.0)
    result = PaySimBundlePredictor(root, FakeHistory(req, [])).predict("req")
    p = result.prediction
    assert isinstance(p, Prediction) and p.threshold == 0.7
    raw = PaySimBundle(root).score(PaySimBundle(root).features(req, []))
    assert p.predicted_label == int(raw >= 0.4) == int(p.risk_score >= 0.7)
    assert p.risk_score > 0.7 or raw < 0.4


def test_top_factors_rank_unusual_inputs_and_quote_real_numbers(bundle):
    x = vector(
        bundle,
        log_amount=math.log1p(50_000_000),
        log_dst_count_24h=math.log1p(9),
        has_dst_history=1.0,
    )
    factors = paysim_explain.top_factors(paysim_explain.make_signals(bundle, x))
    assert 1 <= len(factors) <= 3
    top = factors[0]
    assert top["feature"] in {"log_amount", "log_dst_count_24h"} and abs(top["z_score"]) > 2
    assert all(f["reason"] for f in factors)
    by_name = {f["feature"]: f["reason"] for f in factors}
    if "log_dst_count_24h" in by_name:
        assert "9 yêu cầu" in by_name["log_dst_count_24h"]
    if "log_amount" in by_name:
        assert "50,000," in by_name["log_amount"]  # float32 keeps ~7 digits


def test_receiver_burst_and_amount_spike_scenarios(bundle):
    x = vector(
        bundle,
        log_amount=math.log1p(1000),
        log_dst_count_1h=math.log1p(4),
        log_dst_count_24h=math.log1p(6),
        log_amount_to_dst_mean=math.log1p(12.0),
        has_dst_history=1.0,
        dst_mean_reference_reliable=1.0,
    )
    found = paysim_explain.detect(paysim_explain.make_signals(bundle, x))
    assert {"RECEIVER_BURST", "AMOUNT_SPIKE_VS_RECEIVER"} <= codes(found)
    burst = next(s for s in found if s["code"] == "RECEIVER_BURST")
    assert burst["severity"] == "high" and "4 yêu cầu" in burst["reason"]
    spike = next(s for s in found if s["code"] == "AMOUNT_SPIKE_VS_RECEIVER")
    assert spike["severity"] == "high" and "12.0 lần" in spike["reason"]
    assert [s["severity"] for s in found] == sorted(
        (s["severity"] for s in found), key={"high": 0, "medium": 1, "low": 2}.get
    )


def test_large_to_new_receiver_and_night_scenarios(bundle):
    hour = 3
    x = vector(
        bundle,
        log_amount=math.log1p(500_000_000),
        has_dst_history=0.0,
        hour_sin=math.sin(2 * math.pi * hour / 24),
        hour_cos=math.cos(2 * math.pi * hour / 24),
    )
    found = paysim_explain.detect(paysim_explain.make_signals(bundle, x))
    assert {"LARGE_TO_NEW_RECEIVER", "LARGE_AT_NIGHT"} <= codes(found)
    night = next(s for s in found if s["code"] == "LARGE_AT_NIGHT")
    assert "03 giờ" in night["reason"]


def test_a_routine_transfer_matches_no_scenario(bundle):
    x = vector(
        bundle,
        log_amount=10.0,
        hour_sin=0.0,
        hour_cos=-1.0,
        has_dst_history=1.0,
        log_dst_count_1h=0.1,
        log_dst_count_24h=0.3,
        log_amount_to_dst_mean=0.2,
        dst_mean_reference_reliable=1.0,
    )
    assert paysim_explain.detect(paysim_explain.make_signals(bundle, x)) == []


def test_scenarios_satisfy_the_server_contract(bundle):
    import re

    x = vector(
        bundle,
        log_amount=math.log1p(500_000_000),
        log_dst_count_1h=math.log1p(4),
        log_dst_count_24h=math.log1p(9),
        log_amount_to_dst_mean=math.log1p(20.0),
        dst_mean_reference_reliable=1.0,
        hour_sin=math.sin(2 * math.pi * 3 / 24),
        hour_cos=math.cos(2 * math.pi * 3 / 24),
    )
    found = paysim_explain.detect(paysim_explain.make_signals(bundle, x))
    assert found and len(found) <= 8
    for s in found:
        assert re.fullmatch(r"[A-Z][A-Z0-9_]{2,47}", s["code"])
        assert s["severity"] in {"low", "medium", "high"}
        assert 1 <= len(s["title"]) <= 80 and 1 <= len(s["reason"]) <= 300
        assert 1 <= len(s["evidence"]) <= 8 and all(0 < len(e) <= 64 for e in s["evidence"])
        assert set(s["evidence"]) <= set(NAMES)


def test_explain_never_raises(bundle):
    assert paysim_explain.explain(bundle, np.zeros(3, dtype=np.float32)) == ((), ())


def test_predictor_result_carries_factors_and_scenarios(tmp_path):
    root = write_bundle(tmp_path, scaler=SCALER)
    prefix = [request(T0 + 29 * STEP_US + i, 100.0, event_id=f"p{i}") for i in range(4)]
    req = request(T0 + 30 * STEP_US, 5_000_000.0)
    result = PaySimBundlePredictor(root, FakeHistory(req, prefix)).predict("req")
    assert result.factors and all("reason" in f for f in result.factors)
    assert "RECEIVER_BURST" in codes(result.scenarios)
