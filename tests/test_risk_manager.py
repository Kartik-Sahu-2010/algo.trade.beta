"""
Unit tests for RiskManager.
"""
import pytest
from datetime import date

from config.settings import StrategyConfig
from src.core.enums import Side, SignalType, TradingMode
from src.core.exceptions import RiskViolationError
from src.core.models import Signal
from src.engine.risk_manager import RiskManager
from datetime import datetime
import pytz

IST = pytz.timezone("Asia/Kolkata")


def _signal(**kwargs) -> Signal:
    defaults = dict(
        timestamp=IST.localize(datetime(2025, 1, 2, 9, 30)),
        symbol="TEST",
        side=Side.BUY,
        signal_type=SignalType.ENTRY,
        reason="test",
        entry_price=100.0,
        stop_loss=95.0,
        target=120.0,
    )
    defaults.update(kwargs)
    return Signal(**defaults)


def _cfg(**kwargs) -> StrategyConfig:
    defaults = dict(
        symbol="TEST",
        instrument_token=0,
        fast_ema_length=3,
        slow_ema_length=5,
        mode=TradingMode.BACKTEST,
        max_daily_loss=500.0,
        max_capital_per_trade=100000.0,
        quantity=1,
        max_trades_per_day=2,
        max_quantity=100,
    )
    defaults.update(kwargs)
    return StrategyConfig(**defaults)


class TestRiskManager:
    def test_valid_signal_passes(self):
        rm = RiskManager(_cfg())
        s = _signal()
        rm.validate_signal(s, date(2025, 1, 2), 0)  # should not raise

    def test_invalid_entry_price_raises(self):
        rm = RiskManager(_cfg())
        s = _signal(entry_price=0.0)
        with pytest.raises(RiskViolationError):
            rm.validate_signal(s, date(2025, 1, 2), 0)

    def test_stop_above_entry_raises(self):
        rm = RiskManager(_cfg())
        s = _signal(stop_loss=105.0, target=120.0)  # SL > entry
        with pytest.raises(RiskViolationError):
            rm.validate_signal(s, date(2025, 1, 2), 0)

    def test_target_below_entry_raises(self):
        rm = RiskManager(_cfg())
        s = _signal(target=99.0)  # target < entry
        with pytest.raises(RiskViolationError):
            rm.validate_signal(s, date(2025, 1, 2), 0)

    def test_open_trade_blocks_new_trade(self):
        rm = RiskManager(_cfg())
        s = _signal()
        with pytest.raises(RiskViolationError, match="Already in a trade"):
            rm.validate_signal(s, date(2025, 1, 2), open_trade_count=1)

    def test_daily_trade_limit_enforced(self):
        rm = RiskManager(_cfg(max_trades_per_day=1))
        d = date(2025, 1, 2)
        rm._daily_trade_count[d] = 1  # already 1 trade today
        s = _signal()
        with pytest.raises(RiskViolationError, match="Max trades/day"):
            rm.validate_signal(s, d, 0)

    def test_daily_loss_limit_blocks_trade(self):
        rm = RiskManager(_cfg(max_daily_loss=500.0))
        d = date(2025, 1, 2)
        rm._daily_pnl[d] = -600.0  # already lost 600
        s = _signal()
        with pytest.raises(RiskViolationError, match="Daily loss limit"):
            rm.validate_signal(s, d, 0)

    def test_capital_per_trade_limit(self):
        rm = RiskManager(_cfg(max_capital_per_trade=50.0, quantity=1))
        s = _signal(entry_price=100.0)  # 100 * 1 = 100 > 50
        with pytest.raises(RiskViolationError, match="Capital required"):
            rm.validate_signal(s, date(2025, 1, 2), 0)

    def test_quantity_limit_enforced(self):
        rm = RiskManager(_cfg(quantity=101, max_quantity=100, max_capital_per_trade=999999.0))
        s = _signal(entry_price=100.0)
        with pytest.raises(RiskViolationError, match="Quantity 101 > max_quantity 100"):
            rm.validate_signal(s, date(2025, 1, 2), 0)

    def test_record_pnl_accumulates(self):
        rm = RiskManager(_cfg())
        d = date(2025, 1, 2)
        rm.record_trade_pnl(d, 100.0)
        rm.record_trade_pnl(d, -50.0)
        assert rm.daily_pnl(d) == pytest.approx(50.0)
