"""
Model catalogue and training/evaluation for the ML Lab.

Two groups of classifiers, every one regularised to keep the train/test gap
small:

Core ML
    logreg        Logistic Regression (L2)        — interpretable baseline
    random_forest Random Forest                   — Breiman (2001)
    hist_gb       Hist Gradient Boosting          — Krauss et al. (2017)
    mlp           Multi-Layer Perceptron          — Gu, Kelly & Xiu (2020)

Famous trading models
    svm_rbf       SVM (RBF kernel)                — Huang, Nakamori & Wang (2005)
    extra_trees   Extremely Randomised Trees      — Geurts et al. (2006)
    adaboost      AdaBoost                        — Freund & Schapire (1997)
    krauss        RF + HGB + MLP soft-vote        — Krauss, Do & Huck (2017)

Discipline against overfitting:
    * strict chronological train / validation / test split (no shuffling),
    * validation is used to pick the decision threshold, test is reported,
    * shallow trees / leaf minimums / L2 / early stopping throughout,
    * class weighting for the (imbalanced) 1:3 win/loss target.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Callable, Optional

import numpy as np
import pandas as pd

from sklearn.ensemble import (
    AdaBoostClassifier,
    ExtraTreesClassifier,
    HistGradientBoostingClassifier,
    RandomForestClassifier,
    VotingClassifier,
)
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import (
    accuracy_score,
    precision_score,
    recall_score,
    roc_auc_score,
)
from sklearn.neural_network import MLPClassifier
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler
from sklearn.svm import SVC
from sklearn.tree import DecisionTreeClassifier

from src.core.logger import get_logger
from src.ml.dataset import FEATURE_COLUMNS
from src.ml import trade_sim

logger = get_logger(__name__)

RANDOM_STATE = 42


# ──────────────────────────────────────────────────────────────────────────────
# Catalogue
# ──────────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class ModelSpec:
    key: str
    name: str
    category: str  # "Core ML" | "Famous Trading"
    paper: str
    builder: Callable[[], object]
    max_train: Optional[int] = None  # subsample cap (kernel methods)


def _rf() -> RandomForestClassifier:
    return RandomForestClassifier(
        n_estimators=300, max_depth=6, min_samples_leaf=50,
        max_features="sqrt", class_weight="balanced_subsample",
        n_jobs=-1, random_state=RANDOM_STATE,
    )


def _hgb() -> HistGradientBoostingClassifier:
    return HistGradientBoostingClassifier(
        max_depth=3, learning_rate=0.05, max_iter=300, l2_regularization=1.0,
        min_samples_leaf=50, early_stopping=True, validation_fraction=0.15,
        class_weight="balanced", random_state=RANDOM_STATE,
    )


def _mlp() -> Pipeline:
    return Pipeline([
        ("scale", StandardScaler()),
        ("clf", MLPClassifier(
            hidden_layer_sizes=(32, 16), alpha=1e-3, learning_rate_init=1e-3,
            early_stopping=True, n_iter_no_change=15, max_iter=400,
            random_state=RANDOM_STATE,
        )),
    ])


def _logreg() -> Pipeline:
    return Pipeline([
        ("scale", StandardScaler()),
        ("clf", LogisticRegression(
            C=0.5, penalty="l2", class_weight="balanced",
            max_iter=1000, random_state=RANDOM_STATE,
        )),
    ])


def _svm() -> Pipeline:
    return Pipeline([
        ("scale", StandardScaler()),
        ("clf", SVC(
            kernel="rbf", C=1.0, gamma="scale", probability=True,
            class_weight="balanced", random_state=RANDOM_STATE,
        )),
    ])


def _extra_trees() -> ExtraTreesClassifier:
    return ExtraTreesClassifier(
        n_estimators=400, max_depth=8, min_samples_leaf=40,
        max_features="sqrt", class_weight="balanced_subsample",
        n_jobs=-1, random_state=RANDOM_STATE,
    )


def _adaboost() -> AdaBoostClassifier:
    return AdaBoostClassifier(
        estimator=DecisionTreeClassifier(max_depth=2, class_weight="balanced"),
        n_estimators=200, learning_rate=0.5, random_state=RANDOM_STATE,
    )


def _krauss() -> VotingClassifier:
    return VotingClassifier(
        estimators=[("rf", _rf()), ("hgb", _hgb()), ("mlp", _mlp())],
        voting="soft", n_jobs=-1,
    )


MODEL_CATALOG: dict[str, ModelSpec] = {
    "logreg": ModelSpec("logreg", "Logistic Regression (L2)", "Core ML",
                        "Interpretable baseline", _logreg),
    "random_forest": ModelSpec("random_forest", "Random Forest", "Core ML",
                               "Breiman (2001)", _rf),
    "hist_gb": ModelSpec("hist_gb", "Gradient Boosting (HistGB)", "Core ML",
                         "Krauss, Do & Huck (2017)", _hgb),
    "mlp": ModelSpec("mlp", "Neural Net (MLP)", "Core ML",
                     "Gu, Kelly & Xiu (2020)", _mlp),
    "svm_rbf": ModelSpec("svm_rbf", "SVM (RBF kernel)", "Famous Trading",
                         "Huang, Nakamori & Wang (2005)", _svm, max_train=6000),
    "extra_trees": ModelSpec("extra_trees", "Extra Trees", "Famous Trading",
                             "Geurts, Ernst & Wehenkel (2006)", _extra_trees),
    "adaboost": ModelSpec("adaboost", "AdaBoost", "Famous Trading",
                          "Freund & Schapire (1997)", _adaboost),
    "krauss": ModelSpec("krauss", "Krauss Ensemble (RF+HGB+NN)", "Famous Trading",
                        "Krauss, Do & Huck (2017)", _krauss),
}


# ──────────────────────────────────────────────────────────────────────────────
# Chronological split (no shuffling — earlier dates train, later dates test)
# ──────────────────────────────────────────────────────────────────────────────
@dataclass
class SplitConfig:
    train_frac: float = 0.6
    val_frac: float = 0.2  # test_frac = 1 - train - val


def chronological_split(
    ds: pd.DataFrame, cfg: SplitConfig
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """
    Split by calendar date so no trading day appears in two splits. Because
    every label resolves intraday, a date-level split also rules out
    barrier-horizon leakage across splits (a built-in embargo).
    """
    dates = sorted(ds["date"].unique())
    n = len(dates)
    if n < 3:
        raise ValueError(f"Need at least 3 trading days to split; have {n}.")

    # Allocate whole days to splits by cumulative sample fraction, so the splits
    # are size-balanced even when sample density varies across the expiry cycle,
    # while never letting a single day straddle two splits.
    per_day = ds.groupby("date").size().reindex(dates).to_numpy()
    cum = np.cumsum(per_day) / per_day.sum()
    train_end = int(np.searchsorted(cum, cfg.train_frac, side="right"))
    val_end = int(np.searchsorted(cum, cfg.train_frac + cfg.val_frac, side="right"))
    train_end = min(max(train_end, 1), n - 2)
    val_end = min(max(val_end, train_end + 1), n - 1)

    train_dates = set(dates[:train_end])
    val_dates = set(dates[train_end:val_end])
    test_dates = set(dates[val_end:])

    train = ds[ds["date"].isin(train_dates)].reset_index(drop=True)
    val = ds[ds["date"].isin(val_dates)].reset_index(drop=True)
    test = ds[ds["date"].isin(test_dates)].reset_index(drop=True)
    return train, val, test


# ──────────────────────────────────────────────────────────────────────────────
# Train + evaluate one model
# ──────────────────────────────────────────────────────────────────────────────
@dataclass
class ModelResult:
    key: str
    name: str
    category: str
    paper: str
    threshold: float
    classification: dict[str, dict[str, float]] = field(default_factory=dict)  # split -> metrics
    trading: dict[str, dict[str, float]] = field(default_factory=dict)         # split -> metrics
    test_trades: pd.DataFrame = field(default_factory=pd.DataFrame)
    val_trades: pd.DataFrame = field(default_factory=pd.DataFrame)
    importances: Optional[pd.Series] = None
    train_seconds: float = 0.0
    overfit_gap: float = 0.0  # train_acc - test_acc


def _proba(model, X: pd.DataFrame) -> np.ndarray:
    return model.predict_proba(X)[:, 1]


def _clf_metrics(y_true: np.ndarray, proba: np.ndarray, thr: float) -> dict[str, float]:
    pred = (proba >= thr).astype(int)
    out = {
        "accuracy": float(accuracy_score(y_true, pred)),
        "precision": float(precision_score(y_true, pred, zero_division=0)),
        "recall": float(recall_score(y_true, pred, zero_division=0)),
        "n_signals": int(pred.sum()),
    }
    try:
        out["auc"] = float(roc_auc_score(y_true, proba))
    except ValueError:
        out["auc"] = float("nan")
    return out


def _importances(model, key: str) -> Optional[pd.Series]:
    est = model
    if isinstance(model, Pipeline):
        est = model.named_steps.get("clf", model)
    if hasattr(est, "feature_importances_"):
        return pd.Series(est.feature_importances_, index=FEATURE_COLUMNS).sort_values(ascending=False)
    if hasattr(est, "coef_"):
        return pd.Series(np.abs(est.coef_).ravel(), index=FEATURE_COLUMNS).sort_values(ascending=False)
    return None


def evaluate_model(
    spec: ModelSpec,
    train: pd.DataFrame,
    val: pd.DataFrame,
    test: pd.DataFrame,
) -> ModelResult:
    Xtr, ytr = train[FEATURE_COLUMNS], train["y"].to_numpy()

    fit_tr = train
    if spec.max_train and len(train) > spec.max_train:
        fit_tr = train.sample(spec.max_train, random_state=RANDOM_STATE)
        Xtr, ytr = fit_tr[FEATURE_COLUMNS], fit_tr["y"].to_numpy()

    model = spec.builder()
    t0 = time.time()
    model.fit(Xtr, ytr)
    train_seconds = time.time() - t0

    proba = {
        "train": _proba(model, train[FEATURE_COLUMNS]),
        "val": _proba(model, val[FEATURE_COLUMNS]),
        "test": _proba(model, test[FEATURE_COLUMNS]),
    }

    threshold = trade_sim.tune_threshold(val, proba["val"])

    result = ModelResult(
        key=spec.key, name=spec.name, category=spec.category, paper=spec.paper,
        threshold=threshold, train_seconds=train_seconds,
        importances=_importances(model, spec.key),
    )

    for split, frame in (("train", train), ("val", val), ("test", test)):
        result.classification[split] = _clf_metrics(frame["y"].to_numpy(), proba[split], threshold)

    val_trades = trade_sim.simulate(val, proba["val"], threshold)
    test_trades = trade_sim.simulate(test, proba["test"], threshold)
    result.val_trades = val_trades
    result.test_trades = test_trades
    result.trading["val"] = trade_sim.trade_metrics(val_trades)
    result.trading["test"] = trade_sim.trade_metrics(test_trades)

    result.overfit_gap = (
        result.classification["train"]["accuracy"] - result.classification["test"]["accuracy"]
    )
    return result


def run_models(
    ds: pd.DataFrame,
    model_keys: list[str],
    split_cfg: SplitConfig,
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
) -> tuple[dict[str, ModelResult], dict[str, pd.DataFrame]]:
    """Train/evaluate the requested models; return results + the split frames."""
    train, val, test = chronological_split(ds, split_cfg)
    splits = {"train": train, "val": val, "test": test}

    results: dict[str, ModelResult] = {}
    for idx, key in enumerate(model_keys):
        spec = MODEL_CATALOG[key]
        if progress_cb:
            progress_cb(idx, len(model_keys), spec.name)
        try:
            results[key] = evaluate_model(spec, train, val, test)
        except Exception as exc:  # pragma: no cover
            logger.warning("Model {} failed: {}", key, exc)
    if progress_cb:
        progress_cb(len(model_keys), len(model_keys), "done")
    return results, splits
