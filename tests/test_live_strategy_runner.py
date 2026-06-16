from __future__ import annotations

import csv
from datetime import date, datetime
from pathlib import Path
from typing import Optional

import pandas as pd
import pytz

from config.settings import LiveExecutionConfig, StrategyConfig
from src.core.enums import Side, SignalType, TradingMode
from src.core.models import Signal, Trade
from src.engine.live_models import LiveExecutionResult
from src.engine.fake_order_client import FakeLiveOrderClient
from src.engine.live_audit import LiveCsvAuditLogger
from src.engine.live_candles import LiveInstrument
from src.engine.live_execution import LatestTickStore, LiveSignalExecutor
from src.engine.live_models import MarketTick
from src.engine.live_strategy_runner import LiveInstrumentRuntime, LiveStrategyRunner
from src.engine.risk_manager import RiskManager
from src.strategies.base import BaseStrategy

IST = pytz.timezone("Asia/Kolkata")


class CloseAboveStrategy(BaseStrategy):
    def __init__(self, config: StrategyConfig, threshold: float) -> None:
        self.config = config
        self.threshold = threshold

    def on_candle(self, candles: pd.DataFrame, current_idx: int, position_size: int = 0) -> Optional[Signal]:
        row = candles.iloc[current_idx]
        close = float(row["close"])
        if close <= self.threshold or position_size > 0:
            return None
        return Signal(
            timestamp=row["timestamp"].to_pydatetime(),
            symbol=self.config.symbol,
            side=Side.BUY,
            signal_type=SignalType.ENTRY,
            reason="test close threshold",
            entry_price=close,
            stop_loss=close - 5,
            target=close + 10,
            metadata={"setup_low": close - 5, "pullback_high": close - 1},
        )


class BrokenStrategy(BaseStrategy):
    def on_candle(self, candles: pd.DataFrame, current_idx: int, position_size: int = 0) -> Optional[Signal]:
        raise RuntimeError("strategy calculation failed")


class PendingExitExecutor:
    session_id = "RUNNERTEST"

    def monitor_trade_until_exit(self, trade: Trade, instrument_token: int, timeout_seconds=None) -> LiveExecutionResult:
        return LiveExecutionResult(status="EXIT_PENDING", reason="force exit pending", trade_id=trade.trade_id, trade=trade)


def _strategy_cfg(**kwargs) -> StrategyConfig:
    defaults = dict(
        symbol="NIFTY26JUN25000CE",
        exchange="NFO",
        instrument_token=111,
        strategy_key="daily_reset_ema_pullback",
        fast_ema_length=3,
        slow_ema_length=5,
        risk_reward=2.0,
        mode=TradingMode.PAPER,
        quantity=75,
        max_trades_per_day=5,
        max_capital_per_trade=9999999,
        from_date=date(2026, 1, 1),
        to_date=date(2026, 12, 31),
        wait_minutes_after_open=0,
    )
    defaults.update(kwargs)
    return StrategyConfig(**defaults)


def _live_cfg(tmp_path: Path) -> LiveExecutionConfig:
    return LiveExecutionConfig(
        entry_bandwidth_points=1.0,
        entry_wait_timeout_seconds=0.05,
        price_check_interval_ms=10,
        order_checks_per_second=20,
        entry_order_timeout_seconds=0.05,
        max_tick_age_seconds=10**9,
        audit_log_dir=str(tmp_path),
        software_exit_only=False,
    )


def _row(time_str: str, close: float) -> dict[str, object]:
    ts = IST.localize(datetime.strptime(f"2026-06-15 {time_str}", "%Y-%m-%d %H:%M"))
    return {
        "reconcile_time": IST.localize(datetime(2026, 6, 15, 9, 30)).isoformat(),
        "instrument_token": 111,
        "symbol": "NIFTY26JUN25000CE",
        "timestamp": ts.isoformat(),
        "open": close - 1,
        "high": close + 2,
        "low": close - 3,
        "close": close,
        "volume": 1000,
        "oi": 500,
    }


def _failure_rows(tmp_path: Path) -> list[dict[str, str]]:
    path = tmp_path / "2026-06-15" / "failure_audit_2026-06-15.csv"
    with path.open() as handle:
        return list(csv.DictReader(handle))


def _trade_rows(tmp_path: Path) -> list[dict[str, str]]:
    path = tmp_path / "2026-06-15" / "trade_audit_2026-06-15.csv"
    with path.open() as handle:
        return list(csv.DictReader(handle))


def test_live_strategy_runner_warms_up_then_executes_new_signal(tmp_path):
    cfg = _strategy_cfg()
    live_cfg = _live_cfg(tmp_path)
    tick_store = LatestTickStore()
    tick_store.update(
        MarketTick(
            instrument_token=111,
            symbol=cfg.symbol,
            last_price=106.0,
            best_ask=106.0,
            timestamp=IST.localize(datetime(2026, 6, 15, 9, 24)),
        )
    )
    order_client = FakeLiveOrderClient()
    audit = LiveCsvAuditLogger(tmp_path, trading_day=date(2026, 6, 15), async_write=False)
    executor = LiveSignalExecutor(cfg, live_cfg, tick_store, order_client, audit, session_id="RUNNERTEST")
    runtime = LiveInstrumentRuntime(
        instrument=LiveInstrument(111, cfg.symbol, "NFO", "CE"),
        strategy_config=cfg,
        strategy=CloseAboveStrategy(cfg, threshold=100.0),
        executor=executor,
    )
    status_updates: list[dict[str, object]] = []
    runner = LiveStrategyRunner(
        [runtime],
        RiskManager(cfg),
        audit,
        live_cfg,
        status_callback=status_updates.append,
        start_exit_monitor=False,
    )

    first_results = runner.process_snapshot([_row("09:15", 105.0)])
    second_results = runner.process_snapshot([_row("09:15", 105.0), _row("09:18", 106.0)])

    assert first_results == []
    assert len(order_client.requests) == 3
    assert [request.order_type for request in order_client.requests] == ["LIMIT", "LIMIT", "SL-M"]
    assert second_results[0].status == "OPEN"
    assert runtime.warmed_up is True
    assert status_updates[-1]["last_strategy_event"] == "SIGNAL_OPEN"


def test_live_strategy_runner_audits_strategy_exception_and_continues(tmp_path):
    cfg = _strategy_cfg()
    live_cfg = _live_cfg(tmp_path)
    tick_store = LatestTickStore()
    order_client = FakeLiveOrderClient()
    audit = LiveCsvAuditLogger(tmp_path, trading_day=date(2026, 6, 15), async_write=False)
    executor = LiveSignalExecutor(cfg, live_cfg, tick_store, order_client, audit, session_id="RUNNERTEST")
    runtime = LiveInstrumentRuntime(
        instrument=LiveInstrument(111, cfg.symbol, "NFO", "CE"),
        strategy_config=cfg,
        strategy=BrokenStrategy(),
        executor=executor,
    )
    status_updates: list[dict[str, object]] = []
    runner = LiveStrategyRunner(
        [runtime],
        RiskManager(cfg),
        audit,
        live_cfg,
        status_callback=status_updates.append,
        start_exit_monitor=False,
    )

    results = runner.process_snapshot([_row("09:15", 105.0)])

    assert results == []
    assert runtime.warmed_up is True
    assert order_client.requests == []
    assert status_updates[-1]["last_strategy_event"] == "WARMUP_ERROR"
    failure_rows = _failure_rows(tmp_path)
    assert failure_rows[-1]["component"] == "STRATEGY"
    assert failure_rows[-1]["reason"] == "Strategy failed while processing closed candle"
    assert "strategy calculation failed" in failure_rows[-1]["message"]


def test_live_strategy_runner_audits_no_signal_closed_candle(tmp_path):
    cfg = _strategy_cfg()
    live_cfg = _live_cfg(tmp_path)
    tick_store = LatestTickStore()
    order_client = FakeLiveOrderClient()
    audit = LiveCsvAuditLogger(tmp_path, trading_day=date(2026, 6, 15), async_write=False)
    executor = LiveSignalExecutor(cfg, live_cfg, tick_store, order_client, audit, session_id="RUNNERTEST")
    runtime = LiveInstrumentRuntime(
        instrument=LiveInstrument(111, cfg.symbol, "NFO", "CE"),
        strategy_config=cfg,
        strategy=CloseAboveStrategy(cfg, threshold=999.0),
        executor=executor,
    )
    runner = LiveStrategyRunner(
        [runtime],
        RiskManager(cfg),
        audit,
        live_cfg,
        start_exit_monitor=False,
    )

    results = runner.process_snapshot([_row("09:15", 105.0)])

    assert results == []
    assert order_client.requests == []
    rows = _trade_rows(tmp_path)
    assert rows[-1]["event_type"] == "NO_SIGNAL"
    assert rows[-1]["reason"] == "Strategy returned no entry signal for processed closed candle"
    assert rows[-1]["strategy_state"]
    assert rows[-1]["position_size"] == "0"


def test_live_strategy_runner_marks_error_and_halts_on_exit_pending(tmp_path):
    cfg = _strategy_cfg()
    live_cfg = _live_cfg(tmp_path)
    audit = LiveCsvAuditLogger(tmp_path, trading_day=date(2026, 6, 15), async_write=False)
    runtime = LiveInstrumentRuntime(
        instrument=LiveInstrument(111, cfg.symbol, "NFO", "CE"),
        strategy_config=cfg,
        strategy=CloseAboveStrategy(cfg, threshold=100.0),
        executor=PendingExitExecutor(),
    )
    status_updates: list[dict[str, object]] = []
    halted: list[bool] = []
    runner = LiveStrategyRunner(
        [runtime],
        RiskManager(cfg),
        audit,
        live_cfg,
        status_callback=status_updates.append,
        halt_callback=lambda: halted.append(True),
    )
    trade = Trade(symbol=cfg.symbol)

    runner._start_monitor_thread(runtime, trade)
    assert runtime.monitor_thread is not None
    runtime.monitor_thread.join(timeout=1)

    assert halted == [True]
    assert status_updates[-1]["status"] == "ERROR"
    assert status_updates[-1]["last_strategy_event"] == "TRADE_EXIT_PENDING"
