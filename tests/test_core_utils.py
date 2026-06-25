"""
Tests for core utilities: validation, time_utils, and models corner cases.
"""
from __future__ import annotations

import math
from datetime import date, datetime, timezone

import pandas as pd
import pytest
import pytz

from src.core.exceptions import ConfigurationError, InsufficientDataError
from src.core.models import Candle, Signal, Trade
from src.core.enums import ExitReason, Side, SignalType, TradeStatus
from src.core.time_utils import (
    IST,
    force_exit_time,
    is_market_open,
    make_ist,
    minutes_since_open,
    session_end,
    session_start,
    to_ist,
    trade_window_start,
    trading_date,
)
from src.core.validation import (
    validate_ohlcv_dataframe,
    validate_price,
    validate_stop_loss_and_target,
)

# ── validation.py ─────────────────────────────────────────────────────────────

def _ohlcv(**overrides) -> pd.DataFrame:
    row = {"timestamp": datetime(2025, 1, 1), "open": 100.0, "high": 105.0,
           "low": 98.0, "close": 103.0, "volume": 1000}
    row.update(overrides)
    return pd.DataFrame([row, dict(row)])  # 2 rows by default


def test_validate_ohlcv_passes_valid_df():
    validate_ohlcv_dataframe(_ohlcv())  # no exception


def test_validate_ohlcv_raises_on_missing_columns():
    df = pd.DataFrame([{"timestamp": datetime(2025, 1, 1), "close": 100.0}])
    with pytest.raises(ConfigurationError, match="missing required columns"):
        validate_ohlcv_dataframe(df)


def test_validate_ohlcv_raises_on_too_few_rows():
    df = pd.DataFrame([{"timestamp": datetime(2025, 1, 1), "open": 100.0,
                         "high": 105.0, "low": 98.0, "close": 103.0, "volume": 1000}])
    with pytest.raises(InsufficientDataError, match="at least 2"):
        validate_ohlcv_dataframe(df, min_rows=2)


def test_validate_ohlcv_raises_on_nan_close():
    df = _ohlcv()
    df.loc[0, "close"] = float("nan")
    with pytest.raises(ConfigurationError, match="NaN"):
        validate_ohlcv_dataframe(df)


def test_validate_ohlcv_custom_min_rows():
    df = pd.DataFrame([{"timestamp": datetime(2025, 1, i), "open": 100.0,
                         "high": 105.0, "low": 98.0, "close": 103.0, "volume": 1000}
                        for i in range(1, 4)])
    validate_ohlcv_dataframe(df, min_rows=3)  # exactly 3, should pass


def test_validate_price_passes_positive():
    validate_price(100.0)  # no exception
    validate_price(0.01, "stop")


def test_validate_price_raises_on_zero():
    with pytest.raises(ConfigurationError, match="must be > 0"):
        validate_price(0.0)


def test_validate_price_raises_on_negative():
    with pytest.raises(ConfigurationError, match="must be > 0"):
        validate_price(-5.0, "entry")


def test_validate_price_raises_on_nan():
    with pytest.raises(ConfigurationError, match="NaN"):
        validate_price(float("nan"))


def test_validate_stop_loss_buy_valid():
    validate_stop_loss_and_target(100.0, 95.0, 115.0, "BUY")  # no exception


def test_validate_stop_loss_buy_stop_above_entry_raises():
    with pytest.raises(ConfigurationError, match="below entry"):
        validate_stop_loss_and_target(100.0, 105.0, 115.0, "BUY")


def test_validate_stop_loss_buy_target_below_entry_raises():
    with pytest.raises(ConfigurationError, match="above entry"):
        validate_stop_loss_and_target(100.0, 95.0, 90.0, "BUY")


def test_validate_stop_loss_sell_valid():
    validate_stop_loss_and_target(100.0, 110.0, 85.0, "SELL")  # no exception


def test_validate_stop_loss_sell_stop_below_entry_raises():
    with pytest.raises(ConfigurationError, match="above entry"):
        validate_stop_loss_and_target(100.0, 95.0, 85.0, "SELL")


def test_validate_stop_loss_sell_target_above_entry_raises():
    with pytest.raises(ConfigurationError, match="below entry"):
        validate_stop_loss_and_target(100.0, 110.0, 110.0, "SELL")


# ── time_utils.py ─────────────────────────────────────────────────────────────

def test_to_ist_from_utc_naive():
    naive_utc = datetime(2025, 6, 1, 4, 30)  # 4:30 UTC = 10:00 IST
    result = to_ist(naive_utc)
    assert result.tzinfo is not None
    assert result.hour == 10 and result.minute == 0


def test_to_ist_from_aware_utc():
    aware_utc = datetime(2025, 6, 1, 4, 30, tzinfo=timezone.utc)
    result = to_ist(aware_utc)
    assert result.hour == 10


def test_to_ist_already_ist():
    ist_dt = IST.localize(datetime(2025, 6, 1, 10, 30))
    result = to_ist(ist_dt)
    assert result.hour == 10 and result.minute == 30


def test_to_ist_from_custom_source_tz():
    # 10:30 US/Eastern = 20:00 IST (UTC-4 + 5:30)
    naive_est = datetime(2025, 6, 1, 10, 30)
    result = to_ist(naive_est, source_tz="US/Eastern")
    assert result.tzinfo is not None


def test_make_ist_attaches_tz_to_naive():
    naive = datetime(2025, 6, 1, 10, 30)
    result = make_ist(naive)
    assert result.tzinfo is not None
    assert result.hour == 10 and result.minute == 30


def test_make_ist_converts_aware():
    utc_dt = datetime(2025, 6, 1, 4, 30, tzinfo=timezone.utc)
    result = make_ist(utc_dt)
    assert result.hour == 10


def test_trading_date_returns_ist_date():
    # With a naive dt, trading_date treats it as IST already, so IST June 1 returns June 1.
    naive_ist = datetime(2025, 6, 1, 10, 0)
    d = trading_date(naive_ist)
    assert d == date(2025, 6, 1)


def test_session_start_returns_localized():
    dt = session_start(date(2025, 6, 1))
    assert dt.hour == 9 and dt.minute == 15
    assert dt.tzinfo is not None


def test_session_end_default():
    dt = session_end(date(2025, 6, 1))
    assert dt.hour == 15 and dt.minute == 30


def test_trade_window_start_adds_wait():
    dt = trade_window_start(date(2025, 6, 1), wait_minutes=50)
    assert dt.hour == 10 and dt.minute == 5


def test_trade_window_start_zero_wait():
    dt = trade_window_start(date(2025, 6, 1), wait_minutes=0)
    assert dt.hour == 9 and dt.minute == 15


def test_force_exit_time_default():
    dt = force_exit_time(date(2025, 6, 1))
    assert dt.hour == 15 and dt.minute == 10


def test_force_exit_time_custom():
    dt = force_exit_time(date(2025, 6, 1), hour=14, minute=55)
    assert dt.hour == 14 and dt.minute == 55


def test_is_market_open_during_session():
    mid_session = IST.localize(datetime(2025, 6, 1, 11, 0))
    assert is_market_open(mid_session) is True


def test_is_market_open_before_open():
    before = IST.localize(datetime(2025, 6, 1, 9, 0))
    assert is_market_open(before) is False


def test_is_market_open_after_close():
    after = IST.localize(datetime(2025, 6, 1, 15, 31))
    assert is_market_open(after) is False


def test_is_market_open_exactly_at_open():
    at_open = IST.localize(datetime(2025, 6, 1, 9, 15))
    assert is_market_open(at_open) is True


def test_minutes_since_open():
    dt = IST.localize(datetime(2025, 6, 1, 10, 5))
    mins = minutes_since_open(dt)
    assert mins == pytest.approx(50.0)


def test_minutes_since_open_before_open_is_negative():
    dt = IST.localize(datetime(2025, 6, 1, 9, 0))
    mins = minutes_since_open(dt)
    assert mins == pytest.approx(-15.0)


# ── models.py corner cases ────────────────────────────────────────────────────

def test_candle_is_valid_passes():
    c = Candle(timestamp=datetime(2025, 1, 1), open=100, high=105, low=98, close=102, volume=1000)
    assert c.is_valid() is True


def test_candle_is_valid_fails_inverted_high_low():
    c = Candle(timestamp=datetime(2025, 1, 1), open=100, high=95, low=98, close=102, volume=1000)
    assert c.is_valid() is False


def test_candle_is_valid_fails_close_zero():
    c = Candle(timestamp=datetime(2025, 1, 1), open=100, high=105, low=98, close=0, volume=1000)
    assert c.is_valid() is False


def test_signal_risk_buy():
    sig = Signal(
        timestamp=datetime(2025, 1, 1), symbol="NIFTY", side=Side.BUY,
        signal_type=SignalType.ENTRY, reason="test",
        entry_price=100.0, stop_loss=95.0, target=115.0,
    )
    assert sig.risk == pytest.approx(5.0)


def test_signal_risk_sell():
    sig = Signal(
        timestamp=datetime(2025, 1, 1), symbol="NIFTY", side=Side.SELL,
        signal_type=SignalType.ENTRY, reason="test",
        entry_price=100.0, stop_loss=105.0, target=85.0,
    )
    assert sig.risk == pytest.approx(5.0)


def test_signal_is_entry_and_is_exit():
    entry = Signal(timestamp=datetime(2025, 1, 1), symbol="X", side=Side.BUY,
                   signal_type=SignalType.ENTRY, reason="r")
    exit_ = Signal(timestamp=datetime(2025, 1, 1), symbol="X", side=Side.BUY,
                   signal_type=SignalType.EXIT, reason="r")
    assert entry.is_entry and not entry.is_exit
    assert exit_.is_exit and not exit_.is_entry


def test_trade_close_trade_pnl_buy():
    t = Trade(symbol="NIFTY", side=Side.BUY, entry_price=100.0, quantity=2)
    t.close_trade(115.0, datetime(2025, 1, 1, 11), ExitReason.TARGET)
    assert t.pnl == pytest.approx(30.0)
    assert not t.is_open


def test_trade_close_trade_pnl_sell():
    t = Trade(symbol="NIFTY", side=Side.SELL, entry_price=100.0, quantity=1)
    t.close_trade(90.0, datetime(2025, 1, 1, 11), ExitReason.TARGET)
    assert t.pnl == pytest.approx(10.0)


def test_trade_r_multiple():
    t = Trade(symbol="NIFTY", side=Side.BUY, entry_price=100.0,
              stop_loss=95.0, quantity=1)
    t.close_trade(115.0, datetime(2025, 1, 1, 11), ExitReason.TARGET)
    assert t.r_multiple == pytest.approx(3.0)


def test_trade_r_multiple_none_when_open():
    t = Trade(symbol="NIFTY", side=Side.BUY, entry_price=100.0,
              stop_loss=95.0, quantity=1, status=TradeStatus.OPEN)
    assert t.r_multiple is None


def test_trade_duration_minutes():
    t = Trade(symbol="NIFTY", side=Side.BUY, entry_price=100.0, quantity=1,
              entry_time=IST.localize(datetime(2025, 1, 1, 10, 0)),
              exit_time=IST.localize(datetime(2025, 1, 1, 11, 30)),
              status=TradeStatus.CLOSED)
    assert t.duration_minutes == pytest.approx(90.0)


def test_trade_duration_minutes_none_if_no_exit():
    t = Trade(symbol="NIFTY", side=Side.BUY, entry_price=100.0, quantity=1,
              entry_time=IST.localize(datetime(2025, 1, 1, 10, 0)))
    assert t.duration_minutes is None


def test_trade_unique_ids():
    t1 = Trade()
    t2 = Trade()
    assert t1.trade_id != t2.trade_id
