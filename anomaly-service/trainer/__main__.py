"""python -m trainer --csv PS_..._log.csv --out models/paysim-tabular-v1

Trains every candidate on PaySim (70/15/15 by step), picks the winner by F1 on validation
(never test), and writes the best servable model as a numpy bundle that app.paysim_model loads.
"""

import argparse
import json
import time
from pathlib import Path

import numpy as np

from . import data as data_module
from . import evaluation, export, features, tabular

SHA256 = "16910f90577b0d981bf8ff289714510bb89bc71bff7d3f220f024e287e4eea6b"


def run(csv, out, *, models, version, epochs, threads, check_sha=True, log=print):
    started = time.time()
    ds = data_module.load(csv, SHA256 if check_sha else None)
    log(f"loaded {len(ds):,} rows, splits by step {ds.bounds}, frauds {int(ds.label.sum()):,}")
    raw, names = features.build(ds)
    train, val, test = ds.split == 0, ds.split == 1, ds.split == 2
    scaler = features.fit_scaler(raw, names, train)
    x = features.apply_scaler(raw, names, scaler)
    del raw
    y = ds.label
    ev = val | test
    in_val = val[ev]
    params = dict(tabular.DEFAULTS)
    results, seconds, fitted = {}, {}, {}

    def record(name, scores):
        results[name] = evaluation.evaluate(y[val], scores[in_val], y[test], scores[~in_val])
        log(
            f"{name}: validation F1 {results[name]['validation']['f1']:.4f}, "
            f"test F1 {results[name]['test']['f1']:.4f}, "
            f"AP {results[name]['test']['average_precision']:.4f}"
        )

    for name, fit in tabular.FITTERS.items():
        if name not in models:
            continue
        t0 = time.time()
        fitted[name] = fit(x[train], y[train], params)
        seconds[name] = round(time.time() - t0, 1)
        record(name, fitted[name].predict_proba(x[ev])[:, 1])
    if "isolation_forest" in models:
        t0 = time.time()
        record("isolation_forest", tabular.isolation_scores(x[train], x[ev], params))
        seconds["isolation_forest"] = round(time.time() - t0, 1)
    extra = {}
    if "gatv2" in models:
        from . import gatv2

        t0 = time.time()
        model, graph, info = gatv2.train(ds, epochs=epochs, threads=threads, log=log)
        record("gatv2", gatv2.score_rows(model, graph, ds, ev))
        seconds["gatv2"] = round(time.time() - t0, 1)
        extra["gatv2"] = info
    best = max(results, key=lambda n: results[n]["validation"]["f1"])
    servable = {n: r for n, r in results.items() if n in export.KIND and n in fitted}
    if not servable:
        raise SystemExit("no servable model was trained")
    chosen = max(servable, key=lambda n: servable[n]["validation"]["f1"])
    selection = {
        "rule": "highest F1 on validation; threshold = best-F1 threshold on validation; "
        "test is never used to choose",
        "best_overall": best,
        "selected": chosen,
        "selected_is_best_overall": chosen == best,
        "note": None if chosen == best else f"{best} scored higher but has no numpy bundle format",
        "candidates": {
            n: {
                "validation": r["validation"],
                "test": r["test"],
                "train_seconds": seconds.get(n),
                "servable": n in export.KIND,
            }
            for n, r in results.items()
        },
        "extra": extra,
        "features": names,
        "dataset": "PaySim PS_20174392719_1491204439457_log.csv",
        "split_by_step": ds.bounds,
        "rows": len(ds),
        "fraud_rows": int(y.sum()),
        "use_balances": False,
        "params": params,
    }
    threshold = results[chosen]["validation"]["threshold"]
    meta = export.write_bundle(
        Path(out),
        chosen,
        fitted[chosen],
        names,
        scaler,
        threshold,
        version,
        selection,
        features.WINDOWS,
    )
    check(Path(out), fitted[chosen], x[ev], params["seed"])
    log(
        f"selected {chosen}; bundle {out} ({meta['feature_version']}); {time.time() - started:.0f}s"
    )
    return selection


def check(out, model, x_eval, seed):
    """The serving code must reproduce scikit-learn on a sample before the bundle is kept."""
    from app.paysim_model import PaySimBundle

    bundle = PaySimBundle(out)
    pick = np.random.default_rng(seed).choice(
        len(x_eval), size=min(2000, len(x_eval)), replace=False
    )
    expected = model.predict_proba(x_eval[pick])[:, 1]
    actual = np.array([bundle.score(x_eval[i]) for i in pick])
    diff = float(np.max(np.abs(expected - actual)))
    if diff > 1e-6:
        raise SystemExit(f"serving code differs from scikit-learn by {diff}")


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument("--csv", required=True)
    parser.add_argument("--out", default="models/paysim-tabular-v1")
    parser.add_argument("--version", default="paysim-v1")
    parser.add_argument(
        "--models",
        default="logistic_regression,random_forest,hist_gradient_boosting,isolation_forest,gatv2",
    )
    parser.add_argument("--epochs", type=int, default=3)
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument("--skip-sha256", action="store_true")
    args = parser.parse_args()
    selection = run(
        args.csv,
        args.out,
        models=set(args.models.split(",")),
        version=args.version,
        epochs=args.epochs,
        threads=args.threads,
        check_sha=not args.skip_sha256,
    )
    print(
        json.dumps({"selected": selection["selected"], "best_overall": selection["best_overall"]})
    )


if __name__ == "__main__":
    main()
