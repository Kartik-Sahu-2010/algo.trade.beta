"""
Unit tests for daily-reset EMA calculation.

Key invariants (must match Pine Script):
  - First candle of each day: EMA = close
  - Subsequent candles: EMA = alpha * close + (1 - alpha) * prev_ema
  - EMA does NOT carry previous day's value to next day
  - alpha = 2 / (length + 1)
"""
import pytest
import pandas as pd
import pytz
from datetime import datetime, date

from src.indicators.daily_reset_ema import calculate_daily_reset_ema, add_daily_reset_emas

IST = pytz.timezone("Asia/Kolkata")


def make_candles(rows: list) -> pd.DataFrame:
    """Build a test DataFrame from (date_str, close) tuples."""
    records = []
    for dt_str, close in rows:
        ts = IST.localize(datetime.strptime(dt_str, "%Y-%m-%d %H:%M"))
        records.append({"timestamp": ts, "open": close, "high": close, "low": close, "close": close, "volume": 1000})
    return pd.DataFrame(records)


class TestDailyResetEMA:
    def test_first_candle_equals_close(self):
        df = make_candles([
            ("2025-01-02 09:20", 100.0),
            ("2025-01-02 09:25", 101.0),
            ("2025-01-02 09:30", 102.0),
        ])
        ema = calculate_daily_reset_ema(df, length=3)
        assert ema.iloc[0] == pytest.approx(100.0), "First candle EMA must equal close"

    def test_ema_formula_matches_pine(self):
        """Verify EMA[1] = alpha * close[1] + (1 - alpha) * EMA[0]"""
        df = make_candles([
            ("2025-01-02 09:20", 100.0),
            ("2025-01-02 09:25", 102.0),
        ])
        length = 3
        alpha = 2 / (length + 1)
        ema = calculate_daily_reset_ema(df, length=length)

        expected = alpha * 102.0 + (1 - alpha) * 100.0
        assert ema.iloc[1] == pytest.approx(expected, rel=1e-6)

    def test_new_day_resets_ema(self):
        """EMA on day 2 first candle must equal that candle's close, not carry day 1 value."""
        df = make_candles([
            ("2025-01-02 09:20", 100.0),
            ("2025-01-02 09:25", 102.0),
            ("2025-01-02 09:30", 105.0),
            ("2025-01-03 09:20", 200.0),  # new day — should reset to 200.0
            ("2025-01-03 09:25", 201.0),
        ])
        ema = calculate_daily_reset_ema(df, length=20)
        assert ema.iloc[3] == pytest.approx(200.0), "Day 2 first candle EMA must reset to 200.0"

    def test_no_carry_from_previous_day(self):
        """Second candle of day 2 should use day-2's first candle as previous EMA."""
        df = make_candles([
            ("2025-01-02 09:20", 100.0),
            ("2025-01-02 09:25", 100.0),
            ("2025-01-03 09:20", 200.0),
            ("2025-01-03 09:25", 202.0),
        ])
        length = 5
        alpha = 2 / (length + 1)
        ema = calculate_daily_reset_ema(df, length=length)

        # Day 2 first candle: ema[2] = 200.0
        # Day 2 second candle: ema[3] = alpha * 202 + (1 - alpha) * 200
        expected = alpha * 202.0 + (1 - alpha) * 200.0
        assert ema.iloc[2] == pytest.approx(200.0)
        assert ema.iloc[3] == pytest.approx(expected, rel=1e-6)

    def test_multiple_days_independence(self):
        """Run three days and ensure each day resets independently."""
        df = make_candles([
            ("2025-01-02 09:20", 10.0),
            ("2025-01-02 09:25", 11.0),
            ("2025-01-03 09:20", 20.0),
            ("2025-01-03 09:25", 21.0),
            ("2025-01-06 09:20", 30.0),
            ("2025-01-06 09:25", 31.0),
        ])
        ema = calculate_daily_reset_ema(df, length=3)
        # First candle of each day == close
        assert ema.iloc[0] == pytest.approx(10.0)
        assert ema.iloc[2] == pytest.approx(20.0)
        assert ema.iloc[4] == pytest.approx(30.0)

    def test_add_daily_reset_emas_adds_columns(self):
        df = make_candles([
            ("2025-01-02 09:20", 100.0),
            ("2025-01-02 09:25", 101.0),
        ])
        result = add_daily_reset_emas(df, fast_length=5, slow_length=10)
        assert "ema5" in result.columns
        assert "ema10" in result.columns

    def test_returns_series_with_same_index(self):
        df = make_candles([
            ("2025-01-02 09:20", 100.0),
            ("2025-01-02 09:25", 101.0),
            ("2025-01-02 09:30", 102.0),
        ])
        ema = calculate_daily_reset_ema(df, length=3)
        assert len(ema) == len(df)
        assert list(ema.index) == list(df.index)

    def test_ema20_does_not_equal_ema50_on_same_candles(self):
        """EMA20 and EMA50 must differ because alpha differs."""
        df = make_candles([
            ("2025-01-02 09:20", 100.0),
            ("2025-01-02 09:25", 102.0),
        ])
        ema20 = calculate_daily_reset_ema(df, length=20)
        ema50 = calculate_daily_reset_ema(df, length=50)
        # Both start at 100, but second candle differs
        assert ema20.iloc[1] != pytest.approx(ema50.iloc[1], rel=1e-4)
