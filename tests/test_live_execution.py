from __future__ import annotations

import csv
from datetime import date, datetime
from pathlib import Path
from threading import Thread

import pytest
import pytz

from config.settings import LiveExecutionConfig, StrategyConfig
from src.core.enums import Side, TradingMode
from src.core.exceptions import LiveTradingNotEnabledError
from src.core.models import Signal
from src.core.enums import SignalType
from src.engine.fake_order_client import FakeLiveOrderClient
from src.engine.live_audit import LiveCsvAuditLogger
from src.engine.live_execution import LatestTickStore, LiveSignalExecutor
from src.engine.live_models import MarketTick, OrderRequest
from src.engine.live_order_client import KiteOrderClient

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
        entry_wait_timeout_seconds=0.02,
        price_check_interval_ms=10,
        order_checks_per_second=20,
        entry_order_timeout_seconds=0.02,
        exit_timeout_seconds=0.02,
        max_tick_age_seconds=10**9,
        audit_log_dir=str(tmp_path),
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
        metadata={
            "ema20": 151.25,
            "ema50": 148.75,
            "pullback_high": 154.0,
            "setup_low": 145.0,
        },
    )


def _executor(tmp_path: Path) -> tuple[LiveSignalExecutor, LatestTickStore, FakeLiveOrderClient, LiveCsvAuditLogger]:
    tick_store = LatestTickStore()
    order_client = FakeLiveOrderClient()
    audit = LiveCsvAuditLogger(tmp_path, trading_day=date(2026, 6, 15), async_write=False)
    executor = LiveSignalExecutor(
        _strategy_cfg(),
        _live_cfg(tmp_path),
        tick_store,
        order_client,
        audit,
        session_id="TESTSESSION",
    )
    return executor, tick_store, order_client, audit


class RejectingEmergencyExitClient(FakeLiveOrderClient):
    def place_order(self, request: OrderRequest):
        snapshot = super().place_order(request)
        if request.side == Side.SELL and request.order_type == "MARKET":
            return self.reject_order(snapshot.order_id, "Emergency exit rejected")
        return snapshot


class FailingEntryOrderClient(FakeLiveOrderClient):
    def place_order(self, request: OrderRequest):
        if request.side == Side.BUY:
            raise RuntimeError("Kite entry placement failed")
        return super().place_order(request)


class FailingStopOrderClient(FakeLiveOrderClient):
    def place_order(self, request: OrderRequest):
        if request.order_type == "SL-M":
            raise RuntimeError("Kite stop placement failed")
        return super().place_order(request)


def _trade_rows(tmp_path: Path) -> list[dict[str, str]]:
    path = tmp_path / "2026-06-15" / "trade_audit_2026-06-15.csv"
    with path.open() as handle:
        return list(csv.DictReader(handle))


def _order_rows(tmp_path: Path) -> list[dict[str, str]]:
    path = tmp_path / "2026-06-15" / "order_audit_2026-06-15.csv"
    with path.open() as handle:
        return list(csv.DictReader(handle))


def _failure_rows(tmp_path: Path) -> list[dict[str, str]]:
    path = tmp_path / "2026-06-15" / "failure_audit_2026-06-15.csv"
    with path.open() as handle:
        return list(csv.DictReader(handle))


class TestLatestTickStore:
    def test_wait_for_match_unblocks_when_price_returns_to_entry_cap(self):
        store = LatestTickStore()
        result_holder = {}

        thread = Thread(
            target=lambda: result_holder.setdefault(
                "result",
                store.wait_for_match(12345, lambda tick: tick.executable_buy_price <= 156.5, 0.5, 10, 10**9),
            )
        )
        thread.start()
        store.update(MarketTick(12345, "TEST", last_price=157.0, best_ask=157.0, timestamp=_ts()))
        store.update(MarketTick(12345, "TEST", last_price=156.25, best_ask=156.25, timestamp=_ts()))
        thread.join(timeout=1)

        result = result_holder["result"]
        assert result.matched is True
        assert result.tick is not None
        assert result.tick.executable_buy_price == pytest.approx(156.25)


class TestLiveSignalExecutor:
    def test_skips_entry_when_price_stays_above_bandwidth_and_writes_csv(self, tmp_path):
        executor, tick_store, order_client, _audit = _executor(tmp_path)
        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=157.0, best_ask=157.0, timestamp=_ts()))

        result = executor.execute_signal(_signal())

        assert result.status == "SKIPPED"
        assert "stayed above entry cap" in result.reason
        assert order_client.requests == []
        rows = _trade_rows(tmp_path)
        assert [row["event_type"] for row in rows] == ["SIGNAL", "ENTRY_WAIT", "ENTRY_SKIPPED"]
        assert rows[-1]["entry_cap"] == "156.5"
        assert rows[-1]["live_buy_price"] == "157.0"

    def test_enters_when_favorable_price_is_below_strategy_entry(self, tmp_path):
        executor, tick_store, order_client, _audit = _executor(tmp_path)
        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, timestamp=_ts()))

        result = executor.execute_signal(_signal())

        assert result.status == "OPEN"
        assert result.trade is not None
        assert result.trade.entry_price == pytest.approx(154.0)
        assert result.trade.stop_loss == pytest.approx(145.0)
        assert result.trade.target == pytest.approx(185.0)
        assert [request.order_type for request in order_client.requests] == ["LIMIT", "LIMIT", "SL-M"]
        assert order_client.requests[0].price == pytest.approx(154.0)

        order_rows = _order_rows(tmp_path)
        entry_row = next(row for row in order_rows if row["order_role"] == "ENTRY")
        stop_row = next(row for row in order_rows if row["order_role"] == "STOP")
        assert entry_row["candle_time"] == "2026-06-15T10:00:00+05:30"
        assert entry_row["strategy_entry"] == "155.0"
        assert entry_row["entry_cap"] == "156.5"
        assert entry_row["live_buy_price"] == "154.0"
        assert entry_row["stop_loss"] == "145.0"
        assert entry_row["target_price"] == "185.0"
        assert stop_row["target_order_id"]

    def test_entry_order_exception_writes_order_and_failure_audit(self, tmp_path):
        tick_store = LatestTickStore()
        order_client = FailingEntryOrderClient()
        audit = LiveCsvAuditLogger(tmp_path, trading_day=date(2026, 6, 15), async_write=False)
        executor = LiveSignalExecutor(
            _strategy_cfg(),
            _live_cfg(tmp_path),
            tick_store,
            order_client,
            audit,
            session_id="TESTSESSION",
        )
        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, timestamp=_ts()))

        result = executor.execute_signal(_signal())

        assert result.status == "ERROR"
        assert executor.active_trade is None
        assert _trade_rows(tmp_path)[-1]["event_type"] == "ENTRY_ERROR"
        order_rows = _order_rows(tmp_path)
        assert order_rows[-1]["order_role"] == "ENTRY"
        assert order_rows[-1]["status"] == "ERROR"
        assert "Kite entry placement failed" in order_rows[-1]["failure_reason"]
        failure_rows = _failure_rows(tmp_path)
        assert failure_rows[-1]["component"] == "ORDER_MANAGER"
        assert failure_rows[-1]["reason"] == "ENTRY order placement failed"

    def test_stop_order_exception_keeps_trade_active_and_audits_failure(self, tmp_path):
        tick_store = LatestTickStore()
        order_client = FailingStopOrderClient()
        audit = LiveCsvAuditLogger(tmp_path, trading_day=date(2026, 6, 15), async_write=False)
        executor = LiveSignalExecutor(
            _strategy_cfg(),
            _live_cfg(tmp_path),
            tick_store,
            order_client,
            audit,
            session_id="TESTSESSION",
        )
        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, timestamp=_ts()))

        result = executor.execute_signal(_signal())

        assert result.status == "OPEN"
        assert result.trade is not None
        assert result.stop_order is None
        assert executor.active_trade is result.trade
        assert "one or more exit orders failed" in result.reason
        order_rows = _order_rows(tmp_path)
        assert order_rows[-1]["order_role"] == "STOP"
        assert order_rows[-1]["status"] == "ERROR"
        failure_rows = _failure_rows(tmp_path)
        assert failure_rows[-1]["component"] == "ORDER_MANAGER"
        assert failure_rows[-1]["reason"] == "STOP order placement failed"

    def test_enters_when_price_returns_into_range_during_wait(self, tmp_path):
        executor, tick_store, _order_client, _audit = _executor(tmp_path)
        signal = _signal()
        result_holder = {}

        tick_store.update(MarketTick(12345, signal.symbol, last_price=157.0, best_ask=157.0, timestamp=_ts()))
        thread = Thread(target=lambda: result_holder.setdefault("result", executor.execute_signal(signal)))
        thread.start()
        tick_store.update(MarketTick(12345, signal.symbol, last_price=156.5, best_ask=156.5, timestamp=_ts()))
        thread.join(timeout=1)

        result = result_holder["result"]
        assert result.status == "OPEN"
        assert result.tick is not None
        assert result.tick.executable_buy_price == pytest.approx(156.5)

    def test_monitor_trade_closes_on_target_and_clears_active_state(self, tmp_path):
        executor, tick_store, order_client, _audit = _executor(tmp_path)
        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, timestamp=_ts()))
        entry_result = executor.execute_signal(_signal())
        assert entry_result.trade is not None
        target_order_id = entry_result.trade.metadata["target_order_id"]
        order_client.complete_order(str(target_order_id), average_price=185.0)

        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=185.0, best_bid=185.0, timestamp=_ts()))
        exit_result = executor.monitor_trade_until_exit(entry_result.trade, timeout_seconds=0.2)

        assert exit_result.status == "CLOSED"
        assert exit_result.reason == "TARGET"
        assert entry_result.trade.is_open is False
        assert executor.active_trade is None
        assert str(entry_result.trade.metadata["stop_order_id"]) in order_client.cancelled_order_ids
        rows = _trade_rows(tmp_path)
        assert rows[-1]["event_type"] == "TARGET_HIT"
        assert rows[-1]["exit_reason"] == "TARGET"

    def test_target_rejection_falls_back_to_emergency_market_exit(self, tmp_path):
        executor, tick_store, order_client, _audit = _executor(tmp_path)
        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, timestamp=_ts()))
        entry_result = executor.execute_signal(_signal())
        assert entry_result.trade is not None
        target_order_id = str(entry_result.trade.metadata["target_order_id"])
        order_client.reject_order(target_order_id, "Target limit rejected")

        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=185.0, best_bid=185.0, timestamp=_ts()))
        exit_result = executor.monitor_trade_until_exit(entry_result.trade, timeout_seconds=0.3)

        assert exit_result.status == "CLOSED"
        assert exit_result.trade is not None
        assert exit_result.trade.is_open is False
        assert any(request.order_type == "MARKET" and request.side == Side.SELL for request in order_client.requests)
        assert str(entry_result.trade.metadata["stop_order_id"]) in order_client.cancelled_order_ids

    def test_failed_emergency_exit_keeps_trade_open_and_reports_pending(self, tmp_path):
        tick_store = LatestTickStore()
        order_client = RejectingEmergencyExitClient()
        audit = LiveCsvAuditLogger(tmp_path, trading_day=date(2026, 6, 15), async_write=False)
        executor = LiveSignalExecutor(
            _strategy_cfg(),
            _live_cfg(tmp_path, exit_timeout_seconds=0.01, exit_retry_delay_seconds=0.05),
            tick_store,
            order_client,
            audit,
            session_id="TESTSESSION",
        )
        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, timestamp=_ts()))
        entry_result = executor.execute_signal(_signal())
        assert entry_result.trade is not None
        order_client.reject_order(str(entry_result.trade.metadata["target_order_id"]), "Target limit rejected")

        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=185.0, best_bid=185.0, timestamp=_ts()))
        exit_result = executor.monitor_trade_until_exit(entry_result.trade, timeout_seconds=0.05)

        assert exit_result.status == "EXIT_PENDING"
        assert entry_result.trade.is_open is True
        assert executor.active_trade is entry_result.trade
        rows = _trade_rows(tmp_path)
        assert rows[-1]["event_type"] == "EXIT_RETRY"

    def test_monitor_trade_closes_on_stop_loss(self, tmp_path):
        executor, tick_store, order_client, _audit = _executor(tmp_path)
        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, timestamp=_ts()))
        entry_result = executor.execute_signal(_signal())
        assert entry_result.trade is not None
        stop_order_id = entry_result.trade.metadata["stop_order_id"]
        order_client.complete_order(str(stop_order_id), average_price=145.0)

        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=145.0, best_bid=145.0, timestamp=_ts()))
        exit_result = executor.monitor_trade_until_exit(entry_result.trade, timeout_seconds=0.2)

        assert exit_result.status == "CLOSED"
        assert exit_result.reason == "STOP_LOSS"
        assert entry_result.trade.exit_price == pytest.approx(145.0)
        assert executor.active_trade is None
        assert str(entry_result.trade.metadata["target_order_id"]) in order_client.cancelled_order_ids


class TestKiteOrderClientSafety:
    def test_live_order_client_blocks_without_live_gate(self):
        client = KiteOrderClient(kite=object(), mode=TradingMode.PAPER, enable_live_trading=False)
        request = OrderRequest(
            symbol="TEST",
            exchange="NFO",
            side=Side.BUY,
            order_type="LIMIT",
            quantity=1,
            product="MIS",
            price=100.0,
        )

        with pytest.raises(LiveTradingNotEnabledError):
            client.place_order(request)