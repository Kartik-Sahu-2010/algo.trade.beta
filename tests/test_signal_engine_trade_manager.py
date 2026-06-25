"""
Tests for SignalEngine, TradeManager, and ExecutionEngine.
These orchestration classes were at 0% coverage.
"""
from __future__ import annotations

from datetime import date, datetime
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
import pytz

from config.settings import StrategyConfig
from src.brokers.paper_broker import PaperBroker
from src.core.enums import ExitReason, Side, SignalType, TradingMode
from src.core.exceptions import RiskViolationError
from src.core.models import Signal, Trade
from src.engine.execution_engine import ExecutionEngine
from src.engine.portfolio import Portfolio
from src.engine.risk_manager import RiskManager
from src.engine.signal_engine import SignalEngine
from src.engine.trade_manager import TradeManager
from src.strategies.base import BaseStrategy

IST = pytz.timezone("Asia/Kolkata")

# ── helpers ───────────────────────────────────────────────────────────────────

def _ts(h: int = 10, m: int = 0) -> datetime:
    return IST.localize(datetime(2025, 6, 1, h, m))


def _candle_row(close: float = 100.0, ts: datetime | None = None) -> pd.Series:
    return pd.Series({
        "timestamp": ts or _ts(),
        "open": close - 1, "high": close + 1, "low": close - 2,
        "close": close, "volume": 1000,
        "ema_20": close - 3, "ema_50": close - 6,
    })


def _signal(entry: float = 100.0, sl: float = 95.0, tgt: float = 115.0) -> Signal:
    return Signal(
        timestamp=_ts(), symbol="NIFTY", side=Side.BUY,
        signal_type=SignalType.ENTRY, reason="test",
        entry_price=entry, stop_loss=sl, target=tgt,
    )


def _empty_df() -> pd.DataFrame:
    return pd.DataFrame(columns=["timestamp", "open", "high", "low", "close", "volume", "ema_20", "ema_50"])


def _strategy_cfg(**kwargs) -> StrategyConfig:
    defaults = dict(
        symbol="NIFTY", exchange="NSE", instrument_token=0,
        strategy_key="daily_reset_ema_pullback",
        fast_ema_length=20, slow_ema_length=50,
        risk_reward=3.0, mode=TradingMode.PAPER,
        quantity=1, max_trades_per_day=5,
        from_date=date(2025, 1, 1), to_date=date(2025, 12, 31),
        force_exit_hour=15, force_exit_minute=10,
    )
    defaults.update(kwargs)
    return StrategyConfig(**defaults)


# ── SignalEngine ──────────────────────────────────────────────────────────────

class _AlwaysEntryStrategy(BaseStrategy):
    def on_candle(self, candles, current_idx, position_size=0):
        row = candles.iloc[current_idx]
        return Signal(
            timestamp=row["timestamp"], symbol="NIFTY",
            side=Side.BUY, signal_type=SignalType.ENTRY, reason="always",
            entry_price=float(row["close"]), stop_loss=float(row["close"]) - 5.0,
            target=float(row["close"]) + 15.0,
        )

    def reset(self):
        pass


class _NeverEntryStrategy(BaseStrategy):
    def on_candle(self, candles, current_idx, position_size=0):
        return None

    def reset(self):
        pass


def _make_strategy(cls):
    """Instantiate a test strategy — BaseStrategy takes no constructor args."""
    return cls()


def test_signal_engine_appends_candle_and_returns_signal():
    engine = SignalEngine(_AlwaysEntryStrategy(), _empty_df())
    row = _candle_row(close=105.0)
    signal = engine.on_new_candle(row)
    assert signal is not None
    assert signal.entry_price == pytest.approx(105.0)
    assert len(engine.get_dataframe()) == 1


def test_signal_engine_accumulates_multiple_candles():
    engine = SignalEngine(_NeverEntryStrategy(), _empty_df())
    for i in range(5):
        engine.on_new_candle(_candle_row(close=100.0 + i))
    assert len(engine.get_dataframe()) == 5


def test_signal_engine_set_position_size_passed_to_strategy():
    received = []

    class _CaptureStrategy(BaseStrategy):
        def on_candle(self, candles, current_idx, position_size=0):
            received.append(position_size)
            return None
        def reset(self): pass

    engine = SignalEngine(_CaptureStrategy(), _empty_df())
    engine.set_position_size(3)
    engine.on_new_candle(_candle_row())
    assert received == [3]


def test_signal_engine_get_dataframe_returns_copy():
    engine = SignalEngine(_NeverEntryStrategy(), _empty_df())
    engine.on_new_candle(_candle_row())
    df1 = engine.get_dataframe()
    df1["close"] = 999
    df2 = engine.get_dataframe()
    assert df2.iloc[0]["close"] != 999


def test_signal_engine_starts_with_seed_dataframe():
    seed = pd.DataFrame([_candle_row(close=50.0)])
    engine = SignalEngine(_NeverEntryStrategy(), seed)
    engine.on_new_candle(_candle_row(close=60.0))
    df = engine.get_dataframe()
    assert len(df) == 2
    assert float(df.iloc[0]["close"]) == pytest.approx(50.0)


# ── PaperBroker ───────────────────────────────────────────────────────────────

def test_paper_broker_place_order_creates_open_trade():
    broker = PaperBroker()
    sig = _signal()
    trade = broker.place_order(sig, quantity=2)
    assert trade is not None
    assert trade.is_open
    assert trade.quantity == 2
    assert trade.entry_price == pytest.approx(100.0)
    assert trade.stop_loss == pytest.approx(95.0)
    assert trade.target == pytest.approx(115.0)


def test_paper_broker_exit_order_closes_trade():
    broker = PaperBroker()
    trade = broker.place_order(_signal(), quantity=1)
    closed = broker.exit_order(trade, exit_price=112.0, reason=ExitReason.TARGET)
    assert not closed.is_open
    assert closed.pnl == pytest.approx(12.0)
    assert closed.exit_reason == ExitReason.TARGET


def test_paper_broker_exit_order_stop_loss_negative_pnl():
    broker = PaperBroker()
    trade = broker.place_order(_signal(), quantity=1)
    closed = broker.exit_order(trade, exit_price=93.0, reason=ExitReason.STOP_LOSS)
    assert closed.pnl == pytest.approx(-7.0)


def test_paper_broker_get_open_trades_after_multiple():
    broker = PaperBroker()
    t1 = broker.place_order(_signal(entry=100.0), quantity=1)
    t2 = broker.place_order(_signal(entry=110.0), quantity=1)
    assert len(broker.get_open_trades()) == 2
    broker.exit_order(t1, exit_price=105.0, reason=ExitReason.TARGET)
    assert len(broker.get_open_trades()) == 1
    assert broker.get_open_trades()[0].trade_id == t2.trade_id


def test_paper_broker_get_all_trades_includes_closed():
    broker = PaperBroker()
    trade = broker.place_order(_signal(), quantity=1)
    broker.exit_order(trade, exit_price=105.0, reason=ExitReason.TARGET)
    all_trades = broker.get_all_trades()
    assert len(all_trades) == 1
    assert not all_trades[0].is_open


def test_paper_broker_metadata_copied_from_signal():
    broker = PaperBroker()
    sig = _signal()
    sig.metadata["ema20"] = 98.5
    trade = broker.place_order(sig, quantity=1)
    assert trade.metadata.get("ema20") == pytest.approx(98.5)


# ── TradeManager ──────────────────────────────────────────────────────────────

def _trade_manager(max_trades: int = 5) -> tuple[TradeManager, PaperBroker]:
    broker = PaperBroker()
    portfolio = Portfolio()
    risk_mgr = RiskManager(_strategy_cfg(max_trades_per_day=max_trades))
    tm = TradeManager(broker=broker, portfolio=portfolio, risk_manager=risk_mgr, quantity=1)
    return tm, broker


def test_trade_manager_process_signal_opens_trade():
    tm, broker = _trade_manager()
    trade = tm.process_signal(_signal(), trade_date=date(2025, 6, 1))
    assert trade is not None
    assert trade.is_open
    assert len(broker.get_open_trades()) == 1


def test_trade_manager_ignores_exit_signal():
    tm, _ = _trade_manager()
    exit_sig = Signal(
        timestamp=_ts(), symbol="NIFTY", side=Side.BUY,
        signal_type=SignalType.EXIT, reason="exit",
    )
    result = tm.process_signal(exit_sig, trade_date=date(2025, 6, 1))
    assert result is None


def test_trade_manager_close_trade_records_pnl():
    tm, _ = _trade_manager()
    trade = tm.process_signal(_signal(entry=100.0, sl=95.0, tgt=115.0), trade_date=date(2025, 6, 1))
    closed = tm.close_trade(trade, exit_price=115.0, reason=ExitReason.TARGET, trade_date=date(2025, 6, 1))
    assert closed.pnl == pytest.approx(15.0)
    assert not closed.is_open


def test_trade_manager_get_open_trades_delegates_to_broker():
    tm, broker = _trade_manager()
    tm.process_signal(_signal(), trade_date=date(2025, 6, 1))
    assert len(tm.get_open_trades()) == 1


def test_trade_manager_risk_violation_returns_none():
    # Exhaust max_trades_per_day=1 with the first trade, then second is rejected.
    tm, _ = _trade_manager(max_trades=1)
    trade_date = date(2025, 6, 1)
    first = tm.process_signal(_signal(), trade_date=trade_date)
    assert first is not None
    # Close first trade so risk manager records the count
    tm.close_trade(first, exit_price=105.0, reason=ExitReason.TARGET, trade_date=trade_date)
    # Now the daily trade count is 1 >= max 1 → rejected
    result = tm.process_signal(_signal(), trade_date=trade_date)
    assert result is None


# ── ExecutionEngine ───────────────────────────────────────────────────────────

def _make_execution_engine(max_trades: int = 5) -> tuple[ExecutionEngine, _AlwaysEntryStrategy, PaperBroker]:
    cfg = _strategy_cfg(max_trades_per_day=max_trades)
    strategy = _AlwaysEntryStrategy()
    broker = PaperBroker()
    portfolio = Portfolio()
    risk_mgr = RiskManager(cfg)
    tm = TradeManager(broker=broker, portfolio=portfolio, risk_manager=risk_mgr, quantity=1)
    signal_engine = SignalEngine(strategy, _empty_df())
    engine = ExecutionEngine(signal_engine=signal_engine, trade_manager=tm, config=cfg)
    return engine, strategy, broker


def test_execution_engine_on_candle_close_opens_trade():
    engine, _, broker = _make_execution_engine()
    row = _candle_row(close=100.0, ts=_ts(10, 30))
    trade = engine.on_candle_close(row)
    assert trade is not None
    assert len(broker.get_open_trades()) == 1


def test_execution_engine_force_exit_closes_open_trades():
    engine, _, broker = _make_execution_engine()
    # Open a trade first
    engine.on_candle_close(_candle_row(close=100.0, ts=_ts(10, 30)))
    assert len(broker.get_open_trades()) == 1
    # Force-exit candle at 15:10
    engine.on_candle_close(_candle_row(close=105.0, ts=_ts(15, 10)))
    assert len(broker.get_open_trades()) == 0


def test_execution_engine_force_exit_returns_none():
    engine, _, _ = _make_execution_engine()
    row = _candle_row(close=105.0, ts=_ts(15, 15))
    result = engine.on_candle_close(row)
    assert result is None


def test_execution_engine_naive_timestamp_gets_localized():
    """A candle with a naive timestamp should not raise."""
    engine, _, _ = _make_execution_engine()
    naive_ts = datetime(2025, 6, 1, 10, 30)
    row = _candle_row(close=100.0, ts=naive_ts)
    # Should not raise; the engine localizes naive timestamps
    engine.on_candle_close(row)


def test_execution_engine_no_trade_when_no_signal():
    cfg = _strategy_cfg()
    strategy = _NeverEntryStrategy()
    broker = PaperBroker()
    portfolio = Portfolio()
    risk_mgr = RiskManager(cfg)
    tm = TradeManager(broker=broker, portfolio=portfolio, risk_manager=risk_mgr, quantity=1)
    signal_engine = SignalEngine(strategy, _empty_df())
    engine = ExecutionEngine(signal_engine=signal_engine, trade_manager=tm, config=cfg)
    result = engine.on_candle_close(_candle_row(close=100.0, ts=_ts(10, 30)))
    assert result is None
    assert len(broker.get_open_trades()) == 0
