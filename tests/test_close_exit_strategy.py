from datetime import date, datetime

import pandas as pd
import pytest
import pytz

from config.settings import StrategyConfig
from src.core.enums import ExitReason, SignalType, StrategyState, TradingMode
from src.engine.backtest_engine import BacktestEngine
from src.strategies.daily_reset_ema_pullback_close_exit import DailyResetEMAPullbackCloseExitStrategy

IST = pytz.timezone("Asia/Kolkata")


def _ts(date_str: str, time_str: str) -> datetime:
    return IST.localize(datetime.strptime(f"{date_str} {time_str}", "%Y-%m-%d %H:%M"))


def _cfg(**kwargs) -> StrategyConfig:
    defaults = dict(
        symbol="TEST",
        fast_ema_length=3,
        slow_ema_length=5,
        risk_reward=2.0,
        use_date_filter=True,
        from_date=date(2025, 1, 1),
        to_date=date(2025, 12, 31),
        session_start_hour=9,
        session_start_minute=15,
        wait_minutes_after_open=0,
        force_exit_hour=15,
        force_exit_minute=10,
        mode=TradingMode.BACKTEST,
        quantity=1,
        instrument_token=0,
        max_trades_per_day=5,
        max_daily_loss=999999,
        max_capital_per_trade=9999999,
    )
    defaults.update(kwargs)
    return StrategyConfig(**defaults)


def _df(rows: list[dict]) -> pd.DataFrame:
    return pd.DataFrame(rows)


def _base_entry_rows() -> list[dict]:
    return [
        {
            "timestamp": _ts("2025-01-02", "09:15"),
            "open": 105,
            "high": 110,
            "low": 103,
            "close": 108,
            "ema3": 100.0,
            "ema5": 90.0,
            "volume": 1000,
        },
        {
            "timestamp": _ts("2025-01-02", "09:20"),
            "open": 96,
            "high": 107,
            "low": 85,
            "close": 95,
            "ema3": 100.0,
            "ema5": 90.0,
            "volume": 1000,
        },
        {
            "timestamp": _ts("2025-01-02", "09:25"),
            "open": 105,
            "high": 112,
            "low": 104,
            "close": 109,
            "ema3": 102.0,
            "ema5": 91.0,
            "volume": 1000,
        },
    ]


def test_pullback_wick_below_slow_is_valid_when_close_above_slow():
    strategy = DailyResetEMAPullbackCloseExitStrategy(_cfg())
    rows = _base_entry_rows()[:2]
    candles = _df(rows)

    strategy.on_candle(candles, 0, 0)
    signal = strategy.on_candle(candles, 1, 0)

    assert signal is None
    assert strategy.state == StrategyState.SETUP_ACTIVE


def test_setup_resets_when_pullback_closes_below_slow():
    strategy = DailyResetEMAPullbackCloseExitStrategy(_cfg())
    rows = _base_entry_rows()[:1] + [
        {
            "timestamp": _ts("2025-01-02", "09:20"),
            "open": 96,
            "high": 107,
            "low": 85,
            "close": 89,
            "ema3": 100.0,
            "ema5": 90.0,
            "volume": 1000,
        }
    ]
    candles = _df(rows)

    strategy.on_candle(candles, 0, 0)
    signal = strategy.on_candle(candles, 1, 0)

    assert signal is None
    assert strategy.state == StrategyState.IDLE


def test_entry_uses_setup_low_for_target_but_marks_stop_as_risk_reference():
    strategy = DailyResetEMAPullbackCloseExitStrategy(_cfg(risk_reward=3.0))
    candles = _df(_base_entry_rows())

    strategy.on_candle(candles, 0, 0)
    strategy.on_candle(candles, 1, 0)
    signal = strategy.on_candle(candles, 2, 0)

    assert signal is not None
    assert signal.signal_type == SignalType.ENTRY
    assert signal.entry_price == pytest.approx(109.0)
    assert signal.stop_loss == pytest.approx(85.0)
    assert signal.target == pytest.approx(181.0)
    assert signal.metadata["stop_loss_is_risk_reference"] is True


def test_backtest_ignores_stop_loss_and_exits_on_close_below_slow():
    rows = _base_entry_rows() + [
        {
            "timestamp": _ts("2025-01-02", "09:30"),
            "open": 109,
            "high": 120,
            "low": 80,
            "close": 100,
            "ema3": 103.0,
            "ema5": 92.0,
            "volume": 1000,
        },
        {
            "timestamp": _ts("2025-01-02", "09:35"),
            "open": 100,
            "high": 101,
            "low": 88,
            "close": 89,
            "ema3": 99.0,
            "ema5": 92.0,
            "volume": 1000,
        },
    ]
    cfg = _cfg()
    result = BacktestEngine(DailyResetEMAPullbackCloseExitStrategy(cfg), cfg).run(_df(rows))

    assert len(result.trades) == 1
    trade = result.trades.iloc[0]
    assert trade["exit_reason"] == ExitReason.TREND_INVALID.value
    assert float(trade["exit_price"]) == pytest.approx(89.0)
    assert bool(trade["stop_loss_is_risk_reference"]) is True


def test_backtest_target_exit_wins_before_close_below_slow_exit():
    rows = _base_entry_rows() + [
        {
            "timestamp": _ts("2025-01-02", "09:30"),
            "open": 109,
            "high": 158,
            "low": 80,
            "close": 89,
            "ema3": 103.0,
            "ema5": 92.0,
            "volume": 1000,
        },
    ]
    cfg = _cfg()
    result = BacktestEngine(DailyResetEMAPullbackCloseExitStrategy(cfg), cfg).run(_df(rows))

    assert len(result.trades) == 1
    trade = result.trades.iloc[0]
    assert trade["exit_reason"] == ExitReason.TARGET.value
    assert float(trade["exit_price"]) == pytest.approx(157.0)