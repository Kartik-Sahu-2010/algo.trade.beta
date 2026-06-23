"""Live/paper parity for the configurable T1 level and the time-based re-bracket."""
from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

import pytz

from config.settings import LiveExecutionConfig, StrategyConfig
from src.core.enums import Side, SignalType, TradingMode
from src.core.models import Signal
from src.engine.fake_order_client import FakeLiveOrderClient
from src.engine.live_audit import LiveCsvAuditLogger
from src.engine.live_execution import LatestTickStore, LiveSignalExecutor
from src.engine.live_models import MarketTick

IST = pytz.timezone("Asia/Kolkata")


def _ts(time_str: str = "10:00") -> datetime:
    return IST.localize(datetime.strptime(f"2026-06-15 {time_str}", "%Y-%m-%d %H:%M"))


def _strategy_cfg(**kwargs) -> StrategyConfig:
    defaults = dict(
        symbol="NIFTY26JUN25000CE",
        exchange="NFO",
        instrument_token=12345,
        strategy_key="daily_reset_ema_pullback",
        fast_ema_length=9,
        slow_ema_length=21,
        risk_reward=3.0,
        mode=TradingMode.PAPER,
        quantity=75,
        max_trades_per_day=5,
        max_capital_per_trade=9999999,
        from_date=date(2026, 1, 1),
        to_date=date(2026, 12, 31),
    )
    defaults.update(kwargs)
    return StrategyConfig(**defaults)


def _live_cfg(tmp_path: Path, **kwargs) -> LiveExecutionConfig:
    defaults = dict(
        entry_bandwidth_points=1.5,
        max_entry_slippage_points=2.25,
        software_stop_buffer_points=-1.0,
        entry_wait_timeout_seconds=0.02,
        price_check_interval_ms=10,
        order_checks_per_second=20,
        entry_order_timeout_seconds=0.02,
        exit_timeout_seconds=0.02,
        target_placement_wait_seconds=0.05,
        place_gtt_stop_backup=True,
        max_tick_age_seconds=10**9,
        audit_log_dir=str(tmp_path),
        software_exit_only=True,
    )
    defaults.update(kwargs)
    return LiveExecutionConfig(**defaults)


def _signal() -> Signal:
    return Signal(
        timestamp=_ts(),
        symbol="NIFTY26JUN25000CE",
        side=Side.BUY,
        signal_type=SignalType.ENTRY,
        reason="test signal",
        entry_price=155.0,
        stop_loss=145.0,
        target=185.0,
        metadata={"ema20": 151.25, "ema50": 148.75, "pullback_high": 154.0, "setup_low": 145.0},
    )


def _executor(tmp_path: Path, strategy_cfg: StrategyConfig, clock: list[datetime]):
    tick_store = LatestTickStore()
    order_client = FakeLiveOrderClient()
    order_client.tick_store = tick_store
    order_client.token = 12345
    audit = LiveCsvAuditLogger(tmp_path, trading_day=date(2026, 6, 15), async_write=False)
    executor = LiveSignalExecutor(
        strategy_cfg,
        _live_cfg(tmp_path),
        tick_store,
        order_client,
        audit,
        session_id="TESTSESSION",
        now=lambda: clock[0],
    )
    return executor, tick_store, order_client


def test_live_configurable_t1_level(tmp_path):
    """dual_target_t1_r moves the resting T1 limit (default would be R/2)."""
    clock = [_ts("10:00")]
    cfg = _strategy_cfg(dual_target=True, dual_target_t1_r=1.0)  # 1.0R of risk=10 -> entry+10
    executor, tick_store, order_client = _executor(tmp_path, cfg, clock)
    tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=155.0, best_ask=155.0, timestamp=_ts()))

    result = executor.execute_signal(_signal())
    assert result.status == "OPEN"
    trade = result.trade
    # T1 at 1.0R: entry 155 + (1.0/3)*(185-155) = 165 (vs 170 at the R/2 default).
    assert float(trade.metadata["scale_out_target"]) == 165.0
    t1_id = trade.metadata["target1_order_id"]
    assert float(order_client.orders[t1_id].price) == 165.0


def test_live_time_rebracket_modifies_one_target_cancels_other(tmp_path):
    """After N min without T1: modify T1 to entry+buffer (full qty), cancel T2, stop->entry."""
    clock = [_ts("10:00")]
    cfg = _strategy_cfg(
        dual_target=True,
        time_breakeven_enabled=True,
        time_breakeven_minutes=5,
        breakeven_buffer_r=0.9,
    )
    executor, tick_store, order_client = _executor(tmp_path, cfg, clock)
    tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=155.0, best_ask=155.0, timestamp=_ts()))

    entry = executor.execute_signal(_signal())
    assert entry.status == "OPEN"
    trade = entry.trade
    t1_id = trade.metadata["target1_order_id"]
    t2_id = trade.metadata["target2_order_id"]
    assert order_client.orders[t1_id].quantity == 75
    assert order_client.orders[t2_id].quantity == 75

    # Advance the clock past the 5-minute re-bracket threshold; price between new stop/target.
    clock[0] = _ts("10:06")
    tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=160.0, best_bid=160.0, best_ask=160.0, timestamp=_ts("10:06")))
    result = executor.monitor_trade_until_exit(trade, timeout_seconds=0.2)

    # Re-bracket applied: target dropped to entry+0.9R (164), stop raised to entry (155).
    assert bool(trade.metadata["time_rebracket_applied"]) is True
    assert float(trade.target) == 164.0
    assert float(trade.stop_loss) == 155.0
    assert bool(trade.metadata["breakeven_applied"]) is True
    assert int(trade.metadata["scale_out_qty"]) == 0
    # One leg modified in place to the reduced target for the full 2-lot size; the other cancelled.
    assert (t1_id, 164.0) in order_client.modified_orders
    assert order_client.orders[t1_id].quantity == 150
    assert t2_id in order_client.cancelled_order_ids
    assert order_client.orders[t2_id].status == "CANCELLED"
    # Trade stays open on a non-crossing tick (monitor just times out).
    assert result.status in {"TIMEOUT", "CLOSED"}


def test_live_time_rebracket_exit_at_reduced_target(tmp_path):
    """After re-bracket, a tick at the reduced target books the win at entry+buffer."""
    clock = [_ts("10:00")]
    cfg = _strategy_cfg(
        dual_target=True,
        time_breakeven_enabled=True,
        time_breakeven_minutes=5,
        breakeven_buffer_r=0.9,
    )
    executor, tick_store, order_client = _executor(tmp_path, cfg, clock)
    tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=155.0, best_ask=155.0, timestamp=_ts()))
    entry = executor.execute_signal(_signal())
    trade = entry.trade

    clock[0] = _ts("10:06")
    # A tick at/above the reduced target (164) after the threshold.
    tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=164.0, best_bid=164.0, best_ask=164.0, timestamp=_ts("10:06")))
    result = executor.monitor_trade_until_exit(trade, timeout_seconds=0.5)

    assert result.status == "CLOSED"
    assert bool(trade.metadata["time_rebracket_applied"]) is True
    assert float(trade.target) == 164.0
