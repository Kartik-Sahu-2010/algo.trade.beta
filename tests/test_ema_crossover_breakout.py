"""
Tests for the EMA Crossover Breakout strategy and its bearish-crossover exit.

Strategy: a bullish daily-reset EMA crossover arms a setup, the candle immediately
after the crossover sets the reference high, and entry triggers when a later candle
closes above that high. There is no fixed stop or target — the trade exits only on a
bearish crossover (or the force-exit safety).

EMA columns are injected directly (fast=ema3, slow=ema5) so the tests exercise the
state machine deterministically without depending on EMA computation.
"""
from datetime import date, datetime

import pandas as pd
import pytest
import pytz

from config.settings import StrategyConfig
from src.brokers.backtest_broker import BacktestBroker, BEARISH_CROSSOVER_EXIT
from src.core.enums import ExitReason, Side, SignalType, StrategyState, TradingMode
from src.core.models import Signal
from src.engine.backtest_engine import BacktestEngine
from src.strategies.ema_crossover_breakout import EMACrossoverBreakoutStrategy
from src.strategies.registry import create_strategy, strategy_keys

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


def _row(time_str, o, h, l, c, ema3, ema5):
    return {
        "timestamp": _ts("2025-01-02", time_str),
        "open": o, "high": h, "low": l, "close": c,
        "ema3": ema3, "ema5": ema5, "volume": 1000,
    }


def _entry_rows() -> list[dict]:
    """Seed -> bullish crossover -> reference candle (high=112) -> breakout close=113."""
    return [
        _row("09:15", 100, 105, 98, 102, 90.0, 100.0),   # C0 seed: fast < slow -> IDLE
        _row("09:20", 102, 110, 101, 108, 106.0, 100.0),  # C1 bullish crossover -> READY
        _row("09:25", 108, 112, 106, 108, 107.0, 100.0),  # C2 reference candle -> SETUP (ref=112)
        _row("09:30", 109, 115, 109, 113, 108.0, 101.0),  # C3 close 113 > 112 -> BUY
    ]


# ----------------------------------------------------------------------------
# Strategy state machine
# ----------------------------------------------------------------------------

def test_no_signal_before_crossover():
    strat = EMACrossoverBreakoutStrategy(_cfg())
    candles = _df([_row("09:15", 100, 105, 98, 102, 90.0, 100.0)])

    signal = strat.on_candle(candles, 0, 0)

    assert signal is None
    assert strat.state == StrategyState.IDLE


def test_crossover_arms_then_breakout_enters():
    strat = EMACrossoverBreakoutStrategy(_cfg())
    candles = _df(_entry_rows())

    assert strat.on_candle(candles, 0, 0) is None
    assert strat.state == StrategyState.IDLE

    assert strat.on_candle(candles, 1, 0) is None
    assert strat.state == StrategyState.READY_FOR_PULLBACK

    assert strat.on_candle(candles, 2, 0) is None
    assert strat.state == StrategyState.SETUP_ACTIVE

    signal = strat.on_candle(candles, 3, 0)
    assert signal is not None
    assert signal.signal_type == SignalType.ENTRY
    assert signal.side == Side.BUY
    assert signal.entry_price == pytest.approx(113.0)
    assert signal.target == pytest.approx(0.0)               # no fixed target
    assert signal.stop_loss == pytest.approx(101.0)          # slow EMA = risk reference only
    assert signal.metadata["no_fixed_stop_target"] is True
    assert signal.metadata["stop_loss_is_risk_reference"] is True
    assert signal.metadata["exit_policy"] == BEARISH_CROSSOVER_EXIT
    assert signal.metadata["reference_high"] == pytest.approx(112.0)
    assert strat.state == StrategyState.IDLE


def test_entry_uses_max_stop_as_hard_stop():
    strat = EMACrossoverBreakoutStrategy(_cfg(max_stop_loss_points=10.0))
    candles = _df(_entry_rows())

    for i in range(3):
        strat.on_candle(candles, i, 0)
    signal = strat.on_candle(candles, 3, 0)

    assert signal is not None
    assert signal.entry_price == pytest.approx(113.0)
    assert signal.stop_loss == pytest.approx(103.0)  # entry - max_stop
    assert signal.metadata["has_hard_stop"] is True
    assert signal.metadata["stop_loss_is_risk_reference"] is False
    assert signal.metadata["risk"] == pytest.approx(10.0)


def test_entry_needs_a_candle_after_the_reference_candle():
    """The reference candle itself can never enter (current_idx guard)."""
    strat = EMACrossoverBreakoutStrategy(_cfg())
    candles = _df(_entry_rows()[:3])

    strat.on_candle(candles, 0, 0)
    strat.on_candle(candles, 1, 0)
    signal = strat.on_candle(candles, 2, 0)

    assert signal is None
    assert strat.state == StrategyState.SETUP_ACTIVE


def test_bearish_crossover_cancels_pending_setup():
    strat = EMACrossoverBreakoutStrategy(_cfg())
    rows = _entry_rows()[:3] + [
        # Bearish crossover (fast <= slow) even though close breaks the reference high.
        _row("09:30", 109, 115, 109, 113, 99.0, 102.0),
    ]
    candles = _df(rows)

    strat.on_candle(candles, 0, 0)
    strat.on_candle(candles, 1, 0)
    strat.on_candle(candles, 2, 0)
    signal = strat.on_candle(candles, 3, 0)

    assert signal is None
    assert strat.state == StrategyState.IDLE


def test_no_entry_when_breakout_close_stays_below_reference_high():
    strat = EMACrossoverBreakoutStrategy(_cfg())
    rows = _entry_rows()[:3] + [
        _row("09:30", 108, 111, 106, 110, 108.0, 101.0),  # close 110 < ref 112
    ]
    candles = _df(rows)

    for i in range(3):
        strat.on_candle(candles, i, 0)
    signal = strat.on_candle(candles, 3, 0)

    assert signal is None
    assert strat.state == StrategyState.SETUP_ACTIVE


# ----------------------------------------------------------------------------
# Broker exit policy: BEARISH_CROSSOVER (no stop, no target)
# ----------------------------------------------------------------------------

def _open_trade(broker: BacktestBroker, *, has_hard_stop: bool = False, stop_loss: float = 101.0):
    signal = Signal(
        timestamp=_ts("2025-01-02", "09:30"),
        symbol="TEST",
        side=Side.BUY,
        signal_type=SignalType.ENTRY,
        reason="test",
        entry_price=113.0,
        stop_loss=stop_loss,
        target=0.0,
        metadata={
            "exit_policy": BEARISH_CROSSOVER_EXIT,
            "no_fixed_stop_target": True,
            "has_hard_stop": has_hard_stop,
        },
    )
    return broker.place_order(signal, 1)


def test_broker_exits_on_bearish_crossover_at_close():
    broker = BacktestBroker()
    trade = _open_trade(broker)

    closed = broker.check_exit_on_candle(
        trade, candle_high=120.0, candle_low=110.0, candle_close=111.0,
        candle_timestamp=_ts("2025-01-02", "09:35"),
        candle_slow_ema=102.0, candle_fast_ema=99.0,
    )

    assert closed is True
    assert trade.exit_reason == ExitReason.TREND_INVALID
    assert trade.exit_price == pytest.approx(111.0)


def test_broker_ignores_would_be_stop_and_target_without_crossover():
    """No hard stop (Max Stop = 0): a deep dip and a spike both leave the trade open
    while the trend (fast > slow) holds."""
    broker = BacktestBroker()
    trade = _open_trade(broker)  # has_hard_stop=False

    closed = broker.check_exit_on_candle(
        trade, candle_high=300.0, candle_low=50.0, candle_close=60.0,  # would hit any stop/target
        candle_timestamp=_ts("2025-01-02", "09:35"),
        candle_slow_ema=101.0, candle_fast_ema=108.0,  # still bullish
    )

    assert closed is False
    assert trade.is_open


def test_broker_hard_stop_fires_when_configured():
    broker = BacktestBroker()
    trade = _open_trade(broker, has_hard_stop=True, stop_loss=103.0)

    closed = broker.check_exit_on_candle(
        trade, candle_high=115.0, candle_low=100.0, candle_close=105.0,  # low 100 <= stop 103
        candle_timestamp=_ts("2025-01-02", "09:35"),
        candle_slow_ema=101.0, candle_fast_ema=108.0,  # still bullish
    )

    assert closed is True
    assert trade.exit_reason == ExitReason.STOP_LOSS
    assert trade.exit_price == pytest.approx(103.0)


# ----------------------------------------------------------------------------
# Registry + end-to-end engine
# ----------------------------------------------------------------------------

def test_strategy_is_registered_and_creatable():
    assert "ema_crossover_breakout" in strategy_keys()
    strat = create_strategy("ema_crossover_breakout", _cfg())
    assert isinstance(strat, EMACrossoverBreakoutStrategy)


def test_end_to_end_exits_only_on_bearish_crossover():
    rows = _entry_rows() + [
        # Deep drawdown but trend still up (fast > slow): trade must stay open.
        _row("09:35", 113, 118, 50, 60, 105.0, 101.0),
        # Bearish crossover (fast <= slow): exit at this candle's close.
        _row("09:40", 60, 75, 55, 70, 99.0, 102.0),
    ]
    cfg = _cfg()
    result = BacktestEngine(EMACrossoverBreakoutStrategy(cfg), cfg).run(_df(rows))

    assert len(result.trades) == 1
    trade = result.trades.iloc[0]
    assert trade["exit_reason"] == ExitReason.TREND_INVALID.value
    assert float(trade["entry_price"]) == pytest.approx(113.0)
    assert float(trade["exit_price"]) == pytest.approx(70.0)  # crossover close, not a stop


def test_end_to_end_hard_stop_exit():
    rows = _entry_rows() + [
        # Low pierces the hard stop (entry 113 - 10 = 103) while the trend still holds.
        _row("09:35", 113, 116, 100, 108, 105.0, 101.0),
    ]
    cfg = _cfg(max_stop_loss_points=10.0)
    result = BacktestEngine(EMACrossoverBreakoutStrategy(cfg), cfg).run(_df(rows))

    assert len(result.trades) == 1
    trade = result.trades.iloc[0]
    assert trade["exit_reason"] == ExitReason.STOP_LOSS.value
    assert float(trade["exit_price"]) == pytest.approx(103.0)


def test_end_to_end_dual_target_scale_out_then_crossover():
    rows = _entry_rows() + [
        # Books T1 (entry 113 + 1.5 * 10 = 128); trend still up, remaining lot rides on.
        _row("09:35", 113, 130, 120, 125, 105.0, 101.0),
        # Bearish crossover closes the remaining lot at this candle's close.
        _row("09:40", 125, 127, 122, 126, 99.0, 102.0),
    ]
    cfg = _cfg(max_stop_loss_points=10.0, dual_target=True, dual_target_t1_r=1.5, quantity=1)
    result = BacktestEngine(EMACrossoverBreakoutStrategy(cfg), cfg).run(_df(rows))

    assert len(result.trades) == 1
    trade = result.trades.iloc[0]
    assert bool(trade["scaled_out"]) is True
    assert float(trade["partial_exit_price"]) == pytest.approx(128.0)
    assert float(trade["partial_pnl"]) == pytest.approx(15.0)   # (128 - 113) * 1
    assert trade["exit_reason"] == ExitReason.TREND_INVALID.value
    assert float(trade["pnl"]) == pytest.approx(28.0)           # 15 (T1) + 13 (remainder @126)


def test_end_to_end_dual_target_inactive_without_max_stop():
    """Max Stop = 0 means no risk basis for T1, so scale-out is skipped (single lot)."""
    rows = _entry_rows() + [
        _row("09:35", 113, 130, 120, 125, 105.0, 101.0),
        _row("09:40", 125, 127, 122, 126, 99.0, 102.0),
    ]
    cfg = _cfg(max_stop_loss_points=0.0, dual_target=True, dual_target_t1_r=1.5, quantity=1)
    result = BacktestEngine(EMACrossoverBreakoutStrategy(cfg), cfg).run(_df(rows))

    assert len(result.trades) == 1
    trade = result.trades.iloc[0]
    assert bool(trade["scaled_out"]) is False
    assert trade["exit_reason"] == ExitReason.TREND_INVALID.value
    assert float(trade["pnl"]) == pytest.approx(13.0)           # single lot (126 - 113)


def test_end_to_end_force_exit_when_no_crossover():
    rows = _entry_rows() + [
        # No crossover before the force-exit time -> squared off at the open (time-driven).
        _row("15:10", 120, 125, 118, 122, 110.0, 101.0),
    ]
    cfg = _cfg()
    result = BacktestEngine(EMACrossoverBreakoutStrategy(cfg), cfg).run(_df(rows))

    assert len(result.trades) == 1
    trade = result.trades.iloc[0]
    assert trade["exit_reason"] == ExitReason.FORCE_EXIT.value
    assert float(trade["exit_price"]) == pytest.approx(120.0)
