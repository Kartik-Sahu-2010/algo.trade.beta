"""
Tests for the ML Lab dataset: no-lookahead bias, triple-barrier correctness,
and the chronological split / trade simulation invariants.
"""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from src.ml.dataset import (
    FEATURE_COLUMNS,
    LabelParams,
    add_features,
    build_contract_dataset,
    _label_day,
)
from src.ml.contracts import OptionContract
from src.ml.models import SplitConfig, chronological_split
from src.ml import trade_sim


IST = "Asia/Kolkata"


def _synthetic_contract(prices, day="2025-01-01", start="09:15"):
    """Build a one-day OHLCV frame from a close-price list (high/low padded)."""
    ts = pd.date_range(f"{day} {start}", periods=len(prices), freq="1min", tz=IST)
    close = np.asarray(prices, dtype=float)
    df = pd.DataFrame({
        "timestamp": ts,
        "open": np.r_[close[0], close[:-1]],
        "high": close + 1.0,
        "low": close - 1.0,
        "close": close,
        "volume": 100,
        "oi": 100,
    })
    return df


def _contract(token=111111):
    return OptionContract(
        token=token, path=None, interval="minute", underlying="NIFTY",
        strike=20000.0, option_type="CE", expiry=None, rows=0, n_days=1,
        median_price=100.0,
    )


def test_features_are_causal_no_lookahead():
    """Truncating the future must not change a past row's features."""
    rng = np.random.default_rng(0)
    prices = 100 + np.cumsum(rng.normal(0, 1, 200))
    df = _synthetic_contract(prices)
    params = LabelParams()

    full = add_features(df, params)
    cut = 150
    truncated = add_features(df.iloc[:cut].copy(), params)

    common = full.iloc[:cut][FEATURE_COLUMNS].reset_index(drop=True)
    trunc = truncated[FEATURE_COLUMNS].reset_index(drop=True)
    pd.testing.assert_frame_equal(common, trunc, check_exact=False, atol=1e-9)


def test_target_label_is_a_clean_win():
    """A steady ramp up should hit target (win) with positive P&L."""
    prices = list(np.linspace(100, 140, 60))
    df = _synthetic_contract(prices)
    params = LabelParams(entry_filter="all", swing_window=3, rr=3.0, min_rows_per_contract=20)
    ds = build_contract_dataset(df, _contract(), params)

    wins = ds[ds["exit_reason"] == "TARGET"]
    assert not wins.empty
    assert (wins["y"] == 1).all()
    assert (wins["pnl_per_unit"] > 0).all()
    # target = entry + 3 * risk
    np.testing.assert_allclose(
        wins["target"], wins["entry"] + 3.0 * (wins["entry"] - wins["stop"]), rtol=1e-6
    )


def test_stop_label_is_a_clean_loss():
    """A steady ramp down should hit stop (loss) with non-positive P&L."""
    prices = list(np.linspace(140, 100, 60))
    df = _synthetic_contract(prices)
    params = LabelParams(entry_filter="all", swing_window=3, rr=3.0, min_rows_per_contract=20)
    ds = build_contract_dataset(df, _contract(), params)

    losses = ds[ds["exit_reason"] == "STOP"]
    assert not losses.empty
    assert (losses["y"] == 0).all()
    assert (losses["pnl_per_unit"] <= 0).all()


def test_exit_time_not_before_entry():
    rng = np.random.default_rng(1)
    prices = 100 + np.cumsum(rng.normal(0, 1.5, 120))
    df = _synthetic_contract(prices)
    ds = build_contract_dataset(df, _contract(), LabelParams(entry_filter="all", min_rows_per_contract=20))
    assert (ds["exit_time"] >= ds["timestamp"]).all()
    assert (ds["risk"] > 0).all()


def test_conservative_fill_prefers_stop():
    """When a candle spans both stop and target, conservative fill = stop wins."""
    # Candle 1 covers both the stop (90 ≤ 99) and the target (130 ≥ 103).
    o = np.array([100.0, 100.0, 100.0])
    h = np.array([101.0, 130.0, 101.0])
    low = np.array([99.0, 90.0, 99.0])
    c = np.array([100.0, 100.0, 100.0])
    eligible = np.array([True, True, True])

    *_, reason, y = _label_day(o, h, low, c, eligible, force_idx=2, swing=1, rr=3.0, conservative=True)
    assert reason[0] == "STOP" and y[0] == 0

    *_, reason_o, y_o = _label_day(o, h, low, c, eligible, force_idx=2, swing=1, rr=3.0, conservative=False)
    assert reason_o[0] == "TARGET" and y_o[0] == 1


def test_chronological_split_keeps_days_disjoint_and_ordered():
    frames = []
    for d in range(6):
        day = f"2025-01-0{d+1}"
        prices = list(100 + np.sin(np.linspace(0, 6, 80)) * 5 + d)
        df = _synthetic_contract(prices, day=day)
        frames.append(build_contract_dataset(
            df, _contract(token=d), LabelParams(entry_filter="all", min_rows_per_contract=20)))
    ds = pd.concat(frames, ignore_index=True)

    train, val, test = chronological_split(ds, SplitConfig(0.6, 0.2))
    train_d, val_d, test_d = set(train["date"]), set(val["date"]), set(test["date"])
    assert train_d and val_d and test_d
    assert not (train_d & val_d) and not (val_d & test_d) and not (train_d & test_d)
    assert max(train_d) < min(val_d) < min(test_d)  # strictly ordered in time


def test_simulate_non_overlapping_trades():
    """Two candidates whose windows overlap must not both be taken."""
    df = _synthetic_contract(list(np.linspace(100, 160, 80)))
    ds = build_contract_dataset(df, _contract(), LabelParams(entry_filter="all", min_rows_per_contract=20))
    proba = np.ones(len(ds))  # take everything allowed
    trades = trade_sim.simulate(ds, proba, threshold=0.5)
    trades = trades.sort_values("timestamp").reset_index(drop=True)
    # No trade starts before the previous one exits (per single contract/day).
    for i in range(1, len(trades)):
        assert trades.loc[i, "timestamp"] >= trades.loc[i - 1, "exit_time"]


def test_trade_metrics_match_manual():
    trades = pd.DataFrame({
        "pnl_per_unit": [3.0, -1.0, 3.0, -1.0],
    })
    m = trade_sim.trade_metrics(trades)
    assert m["n_trades"] == 4
    assert m["win_rate"] == pytest.approx(0.5)
    assert m["total_points"] == pytest.approx(4.0)
    assert m["profit_factor"] == pytest.approx(3.0)
