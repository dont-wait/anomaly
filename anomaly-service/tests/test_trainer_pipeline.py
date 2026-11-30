import csv
import json
import random

import numpy as np
import pytest
from test_paysim_model import iso, write_bundle

pytest.importorskip("pandas")
pytest.importorskip("sklearn")

from app.paysim_model import STEP_US, PaySimBundle  # noqa: E402
from trainer import data as data_module  # noqa: E402
from trainer import evaluation, export, features, tabular  # noqa: E402
from trainer.__main__ import run  # noqa: E402

HEADER = [
    "step",
    "type",
    "amount",
    "nameOrig",
    "oldbalanceOrg",
    "newbalanceOrig",
    "nameDest",
    "oldbalanceDest",
    "newbalanceDest",
    "isFraud",
    "isFlaggedFraud",
]
H0 = (
    16 + 24 * 20000
)  # hour index with H0 = 16 (mod 24): service local hour equals (step - 1) mod 24


def synthetic_csv(path, rows=1500, seed=5):
    rng = random.Random(seed)
    pool = [f"C{i}" for i in range(12)] + [f"M{i}" for i in range(4)]
    out = []
    for i in range(rows):
        kind = rng.choice(["PAYMENT", "CASH_OUT", "TRANSFER", "CASH_IN", "DEBIT"])
        fraud = kind in ("CASH_OUT", "TRANSFER") and rng.random() < 0.25
        amount = float(rng.randrange(200_000, 900_000) if fraud else rng.randrange(10, 4000))
        out.append(
            [
                rng.randrange(1, 101),
                kind,
                amount,
                f"S{i}",
                0.0,
                0.0,
                rng.choice(pool),
                0.0,
                0.0,
                int(fraud),
                0,
            ]
        )
    out += [
        [3, "TRANSFER", -1.0, "BAD1", 0, 0, "C1", 0, 0, 0, 0],
        [4, "BOGUS", 5.0, "BAD2", 0, 0, "C1", 0, 0, 0, 0],
    ]
    out.sort(key=lambda r: r[0])
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(HEADER)
        writer.writerows(out)
    return path


@pytest.fixture(scope="module")
def dataset(tmp_path_factory):
    path = synthetic_csv(tmp_path_factory.mktemp("paysim") / "ps.csv")
    return data_module.load(path)


def test_rows_are_validated_and_split_70_15_15_by_step(dataset):
    assert dataset.rejected == {"rows_in": 1502, "rejected": 2}
    assert dataset.bounds == {"train": (1, 70), "validation": (71, 85), "test": (86, 100)}
    assert dataset.step[dataset.split == 0].max() <= 70
    assert (
        dataset.step[dataset.split == 1].min() >= 71
        and dataset.step[dataset.split == 2].min() >= 86
    )
    assert set(map(int, np.unique(dataset.split))) == {0, 1, 2}


def live_event(dataset, i, names):
    us = (H0 + int(dataset.step[i])) * STEP_US + (i % 3_000_000) * 1000
    return {
        "eventId": f"e{i}",
        "transactionId": f"t{i}",
        "eventType": "TransferCreated",
        "occurredAt": iso(us),
        "payload": {
            "sourceAccountId": f"s{dataset.src[i]}",
            "destinationAccountId": f"d{dataset.dst[i]}",
            "amount": float(dataset.amount[i]),
        },
    }


def test_training_features_equal_the_live_feature_builder(dataset, tmp_path):
    raw, names = features.build(dataset)
    assert names == features.feature_names()
    bundle = PaySimBundle(write_bundle(tmp_path, names=names))
    rng = np.random.default_rng(1)
    for i in rng.choice(len(dataset), size=120, replace=False):
        same_destination = np.flatnonzero(dataset.dst == dataset.dst[i])
        prefix = [live_event(dataset, int(j), names) for j in same_destination if j != i]
        live = bundle.features(live_event(dataset, int(i), names), prefix)
        merchant = bool(dataset.is_merchant[i])
        expected = raw[i].astype(np.float32)
        # the live builder serves TRANSFER requests with dest_is_merchant = 0 and TRANSFER one-hot
        expected[names.index("dest_is_merchant")] = 0.0
        for k, t in enumerate(data_module.TYPES + ["unknown"]):
            expected[names.index(f"type_{t}")] = 1.0 if t == "TRANSFER" else 0.0
        mask = np.ones(len(names), dtype=bool)
        mask[[names.index("hour_sin"), names.index("hour_cos")]] = True
        np.testing.assert_allclose(
            live, expected, atol=2e-5, err_msg=f"row {i} merchant={merchant}"
        )


def test_history_features_are_causal(dataset):
    raw, names = features.build(dataset)
    shifted = data_module.Dataset(**{**dataset.__dict__})
    shifted.amount = dataset.amount.copy()
    later = dataset.step >= 50
    shifted.amount[later] *= 3.0  # rewrite the amounts of this step and the future
    raw2, _ = features.build(shifted)
    prior = dataset.step < 50
    sums = names.index("log_dst_prior_amount_sum")
    np.testing.assert_allclose(raw[prior][:, sums], raw2[prior][:, sums])


def test_scaler_is_fit_on_train_only_and_applied_to_log_columns(dataset):
    raw, names = features.build(dataset)
    train = dataset.split == 0
    scaler = features.fit_scaler(raw, names, train)
    scaled = features.apply_scaler(raw, names, scaler)
    for name in scaler:
        j = names.index(name)
        assert abs(float(scaled[train, j].mean())) < 1e-4
    assert "hour_sin" not in scaler and "type_TRANSFER" not in scaler


def test_threshold_ties_pick_the_higher_threshold():
    y = np.array([0, 0, 1, 1])
    s = np.array([0.1, 0.2, 0.8, 0.9])
    assert evaluation.choose_threshold(y, s) == 0.8
    assert evaluation.metrics(y, s, 0.8)["f1"] == 1.0


@pytest.mark.parametrize("kind", export.KIND)
def test_exported_models_are_reproduced_by_the_serving_code(dataset, tmp_path, kind):
    raw, names = features.build(dataset)
    scaler = features.fit_scaler(raw, names, dataset.split == 0)
    x = features.apply_scaler(raw, names, scaler)
    params = {**tabular.DEFAULTS, "rf_trees": 6, "rf_depth": 5, "hgb_iter": 12, "hgb_leaves": 7}
    train = dataset.split == 0
    model = tabular.FITTERS[kind](x[train], dataset.label[train], params)
    export.write_bundle(tmp_path, kind, model, names, scaler, 0.5, "t", {"k": 1}, features.WINDOWS)
    bundle = PaySimBundle(tmp_path)
    expected = model.predict_proba(x[:300])[:, 1]
    actual = np.array([bundle.score(row) for row in x[:300]])
    np.testing.assert_allclose(actual, expected, atol=1e-6)


def test_end_to_end_selection_writes_a_loadable_bundle(tmp_path):
    csv_path = synthetic_csv(tmp_path / "ps.csv", rows=2500)
    out = tmp_path / "bundle"
    selection = run(
        csv_path,
        out,
        models={"logistic_regression", "hist_gradient_boosting"},
        version="paysim-test",
        epochs=1,
        threads=1,
        check_sha=False,
        log=lambda *_: None,
    )
    best = max(
        selection["candidates"], key=lambda n: selection["candidates"][n]["validation"]["f1"]
    )
    assert selection["selected"] == best and selection["selected_is_best_overall"]
    meta = json.loads((out / "bundle.json").read_text())
    assert meta["family"] == "paysim-tabular" and meta["model_version"] == "paysim-test"
    assert PaySimBundle(out).raw_threshold == pytest.approx(
        selection["candidates"][best]["validation"]["threshold"]
    )
    assert PaySimBundle(out).threshold == 0.7


def test_gatv2_candidate_trains_and_scores_without_future_leakage(dataset):
    torch = pytest.importorskip("torch")
    from trainer import gatv2

    model, graph, info = gatv2.train(dataset, epochs=1, threads=1, ratio=3, log=lambda *_: None)
    mask = dataset.split == 1
    scores = gatv2.score_rows(model, graph, dataset, mask)
    assert scores.shape == (int(mask.sum()),) and np.all((scores >= 0) & (scores <= 1))
    # editing a later step must not change the score of an earlier row
    first = int(np.flatnonzero(mask)[0])
    step = int(dataset.step[first])
    later = dataset.step > step
    original = dataset.amount.copy()
    dataset.amount[later] *= 5.0
    try:
        again = gatv2.score_rows(model, graph, dataset, mask)
    finally:
        dataset.amount[:] = original
    rows = np.flatnonzero(mask)
    early = dataset.step[rows] <= step
    np.testing.assert_allclose(again[early], scores[early], atol=1e-6)
    assert info["best_epoch"] == 1 and torch is not None
