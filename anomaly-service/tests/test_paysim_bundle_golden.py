import json
from pathlib import Path

import numpy as np
import pytest

from app.paysim_model import PaySimBundle, PaySimBundlePredictor

ROOT = Path(__file__).resolve().parents[1]
BUNDLE = ROOT / "models" / "paysim-tabular-v1"
GOLDEN = Path(__file__).parent / "fixtures" / "paysim_golden.json"

pytestmark = pytest.mark.skipif(
    not (BUNDLE / "bundle.json").exists(), reason="PaySim bundle is not present"
)


@pytest.fixture(scope="module")
def golden():
    return json.loads(GOLDEN.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def bundle():
    return PaySimBundle(BUNDLE)


def test_bundle_feature_order_matches_the_golden_file(bundle, golden):
    assert bundle.names == golden["feature_names"]


def test_live_features_match_the_spark_feature_table(bundle, golden):
    for case in golden["cases"]:
        x = bundle.features(case["request"], case["prefix"])
        expected = np.asarray(case["expected_features"], dtype=np.float32)
        np.testing.assert_allclose(
            x, expected, rtol=0, atol=2e-5, err_msg=case["request"]["eventId"]
        )


def test_live_scores_match_the_train_stage_scores(bundle, golden):
    for case in golden["cases"]:
        score = bundle.score(bundle.features(case["request"], case["prefix"]))
        assert score == pytest.approx(case["expected_score"], abs=1e-6), case["request"]["eventId"]


def test_golden_cases_cover_flagged_and_unflagged_transactions(bundle, golden):
    flagged = [c["expected_score"] >= bundle.raw_threshold for c in golden["cases"]]
    assert any(flagged) and not all(flagged)
    assert any(len(c["prefix"]) >= 8 for c in golden["cases"])


class History:
    def __init__(self, case):
        self.case = case

    def read_request_and_prefix(self, event_id):
        assert event_id == self.case["request"]["eventId"]
        return self.case["request"], self.case["prefix"]


def test_predictor_labels_follow_the_bundle_threshold(bundle, golden):
    for case in golden["cases"]:
        result = PaySimBundlePredictor(BUNDLE, History(case)).predict(case["request"]["eventId"])
        p = result.prediction
        assert (
            p.model_version == bundle.model_version and p.feature_version == bundle.feature_version
        )
        raw_label = int(case["expected_score"] >= bundle.raw_threshold)
        assert p.predicted_label == raw_label == int(p.risk_score > 0.7)
        assert p.threshold == 0.7 and 0 <= p.risk_score <= 1
