"""Candidates: Logistic Regression, Random Forest, Hist Gradient Boosting, Isolation Forest."""

import numpy as np
from sklearn.ensemble import HistGradientBoostingClassifier, IsolationForest, RandomForestClassifier
from sklearn.linear_model import LogisticRegression

DEFAULTS = {
    "seed": 42,
    "rf_trees": 100,
    "rf_depth": 12,
    "rf_leaf": 5,
    "rf_max_samples": 0.2,
    "hgb_iter": 200,
    "hgb_lr": 0.1,
    "hgb_leaves": 31,
    "hgb_l2": 1.0,
    "if_trees": 200,
    "if_fit_sample": 500_000,
}


def fit_logistic(x, y, p):
    return LogisticRegression(class_weight="balanced", max_iter=500, random_state=p["seed"]).fit(
        x, y
    )


def fit_random_forest(x, y, p):
    return RandomForestClassifier(
        n_estimators=p["rf_trees"],
        max_depth=p["rf_depth"],
        min_samples_leaf=p["rf_leaf"],
        max_samples=p["rf_max_samples"],
        class_weight="balanced_subsample",
        n_jobs=-1,
        random_state=p["seed"],
    ).fit(x, y)


def fit_hist_gradient_boosting(x, y, p):
    return HistGradientBoostingClassifier(
        max_iter=p["hgb_iter"],
        learning_rate=p["hgb_lr"],
        max_leaf_nodes=p["hgb_leaves"],
        l2_regularization=p["hgb_l2"],
        class_weight="balanced",
        early_stopping=False,
        random_state=p["seed"],
    ).fit(x, y)


FITTERS = {
    "logistic_regression": fit_logistic,
    "random_forest": fit_random_forest,
    "hist_gradient_boosting": fit_hist_gradient_boosting,
}


def isolation_scores(x_train, x_eval, p):
    """Unsupervised (no labels): -score_samples scaled to 0..1 on a train sample."""
    forest = IsolationForest(n_estimators=p["if_trees"], random_state=p["seed"], n_jobs=-1).fit(
        x_train
    )
    rng = np.random.default_rng(p["seed"])
    ref = x_train[
        rng.choice(len(x_train), size=min(p["if_fit_sample"], len(x_train)), replace=False)
    ]
    raw_ref, raw_eval = -forest.score_samples(ref), -forest.score_samples(x_eval)
    lo, hi = float(raw_ref.min()), float(raw_ref.max())
    return np.clip((raw_eval - lo) / (hi - lo), 0.0, 1.0)
