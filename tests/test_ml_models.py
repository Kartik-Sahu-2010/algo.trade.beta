"""
Tests for src/ml/models.py corner cases (was 56% covered).
Focuses on pure-Python paths that don't require full sklearn training.
"""
from __future__ import annotations

from datetime import date

import numpy as np
import pandas as pd
import pytest

from src.ml.dataset import FEATURE_COLUMNS
from src.ml.models import (
    MODEL_CATALOG,
    ModelResult,
    ModelSpec,
    SplitConfig,
    _clf_metrics,
    _importances,
    _rf,
    chronological_split,
)


# ── chronological_split ───────────────────────────────────────────────────────

def _ds(n_days: int, rows_per_day: int = 10) -> pd.DataFrame:
    rows = []
    for d in range(n_days):
        dt = date(2025, 1, 1 + d)
        for _ in range(rows_per_day):
            rows.append({"date": dt, "y": 1, **{col: 0.0 for col in FEATURE_COLUMNS}})
    return pd.DataFrame(rows)


def test_chronological_split_produces_three_non_overlapping_frames():
    ds = _ds(10, rows_per_day=10)
    train, val, test = chronological_split(ds, SplitConfig(train_frac=0.6, val_frac=0.2))
    train_dates = set(train["date"])
    val_dates = set(val["date"])
    test_dates = set(test["date"])
    assert len(train_dates & val_dates) == 0
    assert len(val_dates & test_dates) == 0
    assert len(train_dates & test_dates) == 0


def test_chronological_split_covers_all_rows():
    ds = _ds(9)
    train, val, test = chronological_split(ds, SplitConfig())
    assert len(train) + len(val) + len(test) == len(ds)


def test_chronological_split_dates_in_order():
    ds = _ds(10)
    train, val, test = chronological_split(ds, SplitConfig())
    train_max = max(train["date"])
    val_max = max(val["date"])
    val_min = min(val["date"])
    test_min = min(test["date"])
    assert train_max < val_min
    assert val_max < test_min


def test_chronological_split_too_few_days_raises():
    ds = _ds(2)
    with pytest.raises(ValueError, match="at least 3"):
        chronological_split(ds, SplitConfig())


def test_chronological_split_exactly_3_days():
    ds = _ds(3)
    train, val, test = chronological_split(ds, SplitConfig())
    assert len(train) > 0
    assert len(val) > 0
    assert len(test) > 0


# ── _clf_metrics ──────────────────────────────────────────────────────────────

def test_clf_metrics_all_correct():
    y = np.array([1, 1, 0, 0])
    proba = np.array([0.9, 0.8, 0.2, 0.1])
    m = _clf_metrics(y, proba, 0.5)
    assert m["accuracy"] == pytest.approx(1.0)
    assert m["precision"] == pytest.approx(1.0)
    assert m["recall"] == pytest.approx(1.0)
    assert m["n_signals"] == 2


def test_clf_metrics_no_positives_predicted():
    y = np.array([1, 0, 0, 0])
    proba = np.array([0.3, 0.2, 0.1, 0.1])
    m = _clf_metrics(y, proba, 0.9)
    assert m["n_signals"] == 0
    assert m["precision"] == pytest.approx(0.0)  # zero_division=0


def test_clf_metrics_auc_computed():
    y = np.array([1, 0, 1, 0])
    proba = np.array([0.9, 0.1, 0.8, 0.2])
    m = _clf_metrics(y, proba, 0.5)
    assert "auc" in m
    assert 0.0 <= m["auc"] <= 1.0


def test_clf_metrics_auc_nan_when_single_class():
    y = np.array([0, 0, 0, 0])
    proba = np.array([0.1, 0.2, 0.3, 0.4])
    m = _clf_metrics(y, proba, 0.5)
    import math
    assert math.isnan(m["auc"])


# ── _importances ──────────────────────────────────────────────────────────────

def test_importances_rf_returns_series():
    from sklearn.ensemble import RandomForestClassifier
    ds = _ds(5, rows_per_day=10)
    X = ds[FEATURE_COLUMNS]
    y_arr = ds["y"].to_numpy().copy()
    # Give it a mix of 0 and 1
    y_arr[:20] = 0
    y = y_arr
    model = RandomForestClassifier(n_estimators=5, random_state=42)
    model.fit(X, y)
    result = _importances(model, "rf")
    assert result is not None
    assert len(result) == len(FEATURE_COLUMNS)


def test_importances_pipeline_returns_series():
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import Pipeline
    from sklearn.preprocessing import StandardScaler
    ds = _ds(5, rows_per_day=10)
    X = ds[FEATURE_COLUMNS]
    y = np.array([0, 1] * (len(ds) // 2))
    pipe = Pipeline([("scale", StandardScaler()), ("clf", LogisticRegression(max_iter=200))])
    pipe.fit(X, y)
    result = _importances(pipe, "logreg")
    assert result is not None


def test_importances_no_feature_importance_returns_none():
    from src.ml.models import _importances
    # VotingClassifier doesn't expose feature_importances_ or coef_
    class _DummyModel:
        pass
    result = _importances(_DummyModel(), "dummy")
    assert result is None


# ── MODEL_CATALOG ─────────────────────────────────────────────────────────────

def test_model_catalog_contains_expected_keys():
    expected = {"logreg", "random_forest", "hist_gb", "mlp", "svm_rbf", "extra_trees", "adaboost", "krauss"}
    assert set(MODEL_CATALOG.keys()) >= expected


def test_model_spec_builder_returns_estimator():
    spec = MODEL_CATALOG["logreg"]
    model = spec.builder()
    assert hasattr(model, "fit")


def test_rf_builder_returns_random_forest():
    from sklearn.ensemble import RandomForestClassifier
    model = _rf()
    assert isinstance(model, RandomForestClassifier)


# ── ModelResult ───────────────────────────────────────────────────────────────

def test_model_result_defaults():
    r = ModelResult(key="k", name="N", category="Core ML", paper="p", threshold=0.5)
    assert r.classification == {}
    assert r.trading == {}
    assert r.test_trades.empty
    assert r.importances is None
    assert r.train_seconds == pytest.approx(0.0)
    assert r.overfit_gap == pytest.approx(0.0)
