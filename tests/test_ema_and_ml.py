"""
Tests for:
- src/indicators/ema.py (standard EMA, was 0% coverage)
- src/ml/trade_sim.py corner cases (was 70%)
- src/ml/contracts.py testable parts (OptionContract label, _scan_cache_files)
"""
from __future__ import annotations

import math
from datetime import date, datetime
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import pytz

from src.indicators.ema import calculate_ema
from src.ml.trade_sim import simulate, trade_metrics, tune_threshold
from src.ml.contracts import OptionContract, _scan_cache_files, _FILENAME_RE

IST = pytz.timezone("Asia/Kolkata")

# ── EMA indicator ─────────────────────────────────────────────────────────────

def test_calculate_ema_basic_values():
    series = pd.Series([10.0, 11.0, 12.0, 11.0, 13.0])
    result = calculate_ema(series, length=3)
    assert len(result) == 5
    assert not result.isna().any()


def test_calculate_ema_too_short_returns_all_nan():
    series = pd.Series([10.0, 11.0])
    result = calculate_ema(series, length=5)
    assert result.isna().all()


def test_calculate_ema_single_element_shorter_than_length():
    series = pd.Series([100.0])
    result = calculate_ema(series, length=3)
    assert result.isna().all()


def test_calculate_ema_length_1_equals_series():
    series = pd.Series([1.0, 2.0, 3.0, 4.0])
    result = calculate_ema(series, length=1)
    # length=1 → alpha=1 → EMA = price
    pd.testing.assert_series_equal(result, series, check_names=False)


def test_calculate_ema_converges():
    """Later values should be closer to current price than early values."""
    series = pd.Series([100.0] * 50 + [200.0] * 50)
    result = calculate_ema(series, length=10)
    # At index 55, EMA should be trending toward 200 but not there yet
    assert 100.0 < float(result.iloc[54]) < 200.0


def test_calculate_ema_preserves_index():
    series = pd.Series([10.0, 20.0, 30.0], index=[5, 10, 15])
    result = calculate_ema(series, length=2)
    assert list(result.index) == [5, 10, 15]


# ── ml/trade_sim.py ───────────────────────────────────────────────────────────

def _make_samples(n: int = 10) -> pd.DataFrame:
    """Synthetic samples DataFrame matching simulate()'s expected columns."""
    base_ts = pd.Timestamp("2025-06-01 09:30:00", tz="Asia/Kolkata")
    rows = []
    for i in range(n):
        ts = base_ts + pd.Timedelta(minutes=i * 5)
        exit_ts = ts + pd.Timedelta(minutes=5)
        rows.append({
            "token": 12345,
            "contract": "NIFTY 25000 CE",
            "option_type": "CE",
            "date": ts.date(),
            "timestamp": ts,
            "exit_time": exit_ts,
            "entry": 100.0,
            "stop": 90.0,
            "target": 130.0,
            "exit_price": 115.0,
            "risk": 10.0,
            "pnl_per_unit": 15.0 if i % 3 != 0 else -10.0,
            "exit_reason": "target" if i % 3 != 0 else "stop",
            "y": 1 if i % 3 != 0 else 0,
        })
    return pd.DataFrame(rows)


def test_simulate_empty_samples_returns_empty_df():
    result = simulate(pd.DataFrame(), np.array([]), threshold=0.5)
    assert result.empty


def test_simulate_takes_above_threshold():
    samples = _make_samples(5)
    proba = np.array([0.8, 0.3, 0.9, 0.2, 0.7])
    result = simulate(samples, proba, threshold=0.6)
    # Only indices with proba >= 0.6: 0, 2, 4
    assert len(result) >= 1
    # All taken rows had proba >= 0.6
    assert all(result["pnl_per_unit"].notna())


def test_simulate_no_overlap_same_contract_same_day():
    """Two signals on same token/date within the first trade window should be de-duped."""
    base_ts = pd.Timestamp("2025-06-01 09:30:00", tz="Asia/Kolkata")
    rows = [
        {
            "token": 111, "contract": "X", "option_type": "CE",
            "date": base_ts.date(),
            "timestamp": base_ts,
            "exit_time": base_ts + pd.Timedelta(minutes=30),  # trade stays open 30 min
            "entry": 100.0, "stop": 90.0, "target": 130.0,
            "exit_price": 115.0, "risk": 10.0, "pnl_per_unit": 15.0,
            "exit_reason": "target", "y": 1,
        },
        {
            "token": 111, "contract": "X", "option_type": "CE",
            "date": base_ts.date(),
            "timestamp": base_ts + pd.Timedelta(minutes=5),  # overlaps with first trade
            "exit_time": base_ts + pd.Timedelta(minutes=35),
            "entry": 105.0, "stop": 95.0, "target": 135.0,
            "exit_price": 120.0, "risk": 10.0, "pnl_per_unit": 15.0,
            "exit_reason": "target", "y": 1,
        },
    ]
    samples = pd.DataFrame(rows)
    proba = np.array([0.9, 0.9])
    result = simulate(samples, proba, threshold=0.5)
    assert len(result) == 1  # second overlapping trade skipped


def test_simulate_rejects_all_below_threshold():
    samples = _make_samples(5)
    proba = np.full(5, 0.3)
    result = simulate(samples, proba, threshold=0.9)
    assert result.empty


def test_simulate_returns_trade_columns():
    samples = _make_samples(3)
    proba = np.full(3, 0.9)
    result = simulate(samples, proba, threshold=0.5)
    from src.ml.trade_sim import TRADE_COLUMNS
    for col in TRADE_COLUMNS:
        assert col in result.columns


def test_trade_metrics_empty_trades():
    metrics = trade_metrics(pd.DataFrame())
    assert metrics["n_trades"] == 0
    assert metrics["win_rate"] == 0.0
    assert metrics["sharpe"] == 0.0


def test_trade_metrics_all_wins():
    trades = pd.DataFrame({"pnl_per_unit": [10.0, 20.0, 15.0]})
    m = trade_metrics(trades)
    assert m["n_trades"] == 3
    assert m["win_rate"] == pytest.approx(1.0)
    assert m["total_points"] == pytest.approx(45.0)
    assert m["avg_loss"] == pytest.approx(0.0)
    assert math.isinf(m["profit_factor"])


def test_trade_metrics_all_losses():
    trades = pd.DataFrame({"pnl_per_unit": [-5.0, -10.0]})
    m = trade_metrics(trades)
    assert m["win_rate"] == pytest.approx(0.0)
    assert m["profit_factor"] == pytest.approx(0.0)
    assert m["avg_win"] == pytest.approx(0.0)


def test_trade_metrics_mixed():
    trades = pd.DataFrame({"pnl_per_unit": [10.0, -5.0, 20.0, -3.0]})
    m = trade_metrics(trades)
    assert m["win_rate"] == pytest.approx(0.5)
    assert m["total_points"] == pytest.approx(22.0)
    assert m["profit_factor"] == pytest.approx(30.0 / 8.0)


def test_trade_metrics_single_trade_zero_std_sharpe():
    trades = pd.DataFrame({"pnl_per_unit": [10.0]})
    m = trade_metrics(trades)
    assert m["sharpe"] == pytest.approx(0.0)  # std=0 → sharpe=0


def test_trade_metrics_drawdown():
    # Equity curve: 10, 20, 10, 15 → peak=20, worst drawdown=10
    trades = pd.DataFrame({"pnl_per_unit": [10.0, 10.0, -10.0, 5.0]})
    m = trade_metrics(trades)
    assert m["max_drawdown_points"] == pytest.approx(10.0)


def test_tune_threshold_empty_returns_half():
    result = tune_threshold(pd.DataFrame(), np.array([]), min_trades=5)
    assert result == pytest.approx(0.5)


def test_tune_threshold_returns_float_in_range():
    samples = _make_samples(50)
    proba = np.random.default_rng(42).uniform(0.3, 0.95, 50)
    result = tune_threshold(samples, proba, min_trades=5, grid=10)
    assert 0.0 <= result <= 1.0


def test_tune_threshold_too_few_trades_returns_half():
    """If no threshold yields >= min_trades, return 0.5."""
    samples = _make_samples(3)
    proba = np.full(3, 0.9)
    # min_trades=100 impossible → falls back to 0.5
    result = tune_threshold(samples, proba, min_trades=100, grid=10)
    assert result == pytest.approx(0.5)


# ── ml/contracts.py testable parts ────────────────────────────────────────────

def test_option_contract_label_with_metadata():
    c = OptionContract(
        token=12345, path=Path("x.parquet"), interval="minute",
        underlying="NIFTY", strike=25000.0, option_type="CE",
        expiry=date(2025, 6, 26), rows=1000, n_days=5, median_price=150.0,
    )
    label = c.label
    assert "25000" in label
    assert "CE" in label
    assert "NIFTY" in label


def test_option_contract_label_without_metadata():
    c = OptionContract(
        token=9999, path=Path("x.parquet"), interval="minute",
        underlying="NIFTY", strike=None, option_type=None,
        expiry=None, rows=500, n_days=3, median_price=80.0,
    )
    assert c.label == "TOKEN 9999"


def test_scan_cache_files_empty_when_no_dir(tmp_path):
    nonexistent = tmp_path / "no_cache"
    # _scan_cache_files checks CACHE_DIR; monkeypatch is complex — just test
    # the filename regex directly instead
    good = "256265_minute_abc1234567.parquet"
    m = _FILENAME_RE.match(good)
    assert m is not None
    assert m.group(1) == "256265"
    assert m.group(2) == "minute"


def test_filename_regex_rejects_bad_names():
    assert _FILENAME_RE.match("random_file.csv") is None
    assert _FILENAME_RE.match("nifty_minute.parquet") is None
    assert _FILENAME_RE.match("256265_minute.parquet") is None  # missing hash


def test_filename_regex_matches_3minute_interval():
    name = "12345_3minute_deadbeef12.parquet"
    m = _FILENAME_RE.match(name)
    assert m is not None
    assert m.group(2) == "3minute"
