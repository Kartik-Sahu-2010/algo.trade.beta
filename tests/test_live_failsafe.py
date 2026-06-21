"""Fail-safe corner-case matrix for the live/paper execution path.

This suite exercises ~100 corner cases across price rounding, tick semantics,
order-state semantics, entry flow, exit monitoring, force-exit, risk validation,
closed-candle reconciliation, the socket candle builder, and the Kite order
client safety gate. Every test is deterministic and never talks to a real broker.

The goal is money-safety: no double sells, no unprotected positions, no orders
placed when gates are closed, no lookahead, and graceful degradation on every
broker/data failure mode.
"""
from __future__ import annotations

import csv
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
import pytz

from config.settings import LiveExecutionConfig, StrategyConfig
from src.core.enums import ExitReason, Side, SignalType, TradeStatus, TradingMode
from src.core.exceptions import LiveTradingNotEnabledError, RiskViolationError
from src.core.models import Signal, Trade
from src.engine.fake_order_client import FakeLiveOrderClient
from src.engine.live_audit import LiveCsvAuditLogger
from src.engine.live_candles import (
    LiveInstrument,
    WebSocketCandleBuilder,
    build_candle_rows,
    candle_start_for_time,
    interval_minutes,
    is_closed_candle,
    reconcile_interval_seconds,
)
from src.engine.live_execution import LatestTickStore, LiveSignalExecutor, round_to_tick
from src.engine.live_models import MarketTick, OrderRequest, OrderSnapshot
from src.engine.live_order_client import KiteOrderClient
from src.engine.risk_manager import RiskManager

IST = pytz.timezone("Asia/Kolkata")
TOKEN = 12345
SYMBOL = "NIFTY26JUN25000CE"


# ---------------------------------------------------------------------------
# Shared builders
# ---------------------------------------------------------------------------
def _ts(time_str: str = "10:00") -> datetime:
    return IST.localize(datetime.strptime(f"2026-06-15 {time_str}", "%Y-%m-%d %H:%M"))


def _strategy_cfg(**kwargs) -> StrategyConfig:
    defaults = dict(
        symbol=SYMBOL,
        exchange="NFO",
        instrument_token=TOKEN,
        strategy_key="daily_reset_ema_pullback",
        fast_ema_length=9,
        slow_ema_length=21,
        risk_reward=3.0,
        mode=TradingMode.PAPER,
        quantity=75,
        max_trades_per_day=5,
        max_capital_per_trade=9_999_999,
        from_date=date(2026, 1, 1),
        to_date=date(2026, 12, 31),
    )
    defaults.update(kwargs)
    return StrategyConfig(**defaults)


def _live_cfg(tmp_path: Path, **kwargs) -> LiveExecutionConfig:
    defaults = dict(
        entry_bandwidth_points=1.5,
        max_entry_slippage_points=2.25,  # pin the entry ceiling independent of the shipping default
        max_entry_slippage_risk_fraction=0.25,
        entry_wait_timeout_seconds=0.02,
        price_check_interval_ms=10,
        order_checks_per_second=20,
        entry_order_timeout_seconds=0.02,
        exit_timeout_seconds=0.02,
        exit_retry_delay_seconds=0.05,
        target_placement_wait_seconds=0.05,  # keep the limit->market fallback fast in tests
        max_tick_age_seconds=10**9,
        audit_log_dir=str(tmp_path),
        software_exit_only=False,
    )
    defaults.update(kwargs)
    return LiveExecutionConfig(**defaults)


def _signal(side: Side = Side.BUY, entry: float = 155.0, stop: float = 145.0, target: float = 185.0) -> Signal:
    return Signal(
        timestamp=_ts(),
        symbol=SYMBOL,
        side=side,
        signal_type=SignalType.ENTRY,
        reason="test signal",
        entry_price=entry,
        stop_loss=stop,
        target=target,
        metadata={"ema20": 151.25, "ema50": 148.75, "pullback_high": 154.0, "setup_low": stop},
    )


def _executor(tmp_path, now=None, order_client=None, live_overrides=None, tick_size=0.05):
    tick_store = LatestTickStore()
    order_client = order_client or FakeLiveOrderClient()
    # Model marketable fills: a BUY LIMIT fills at the live ask (price improvement).
    order_client.tick_store = tick_store
    order_client.token = TOKEN
    audit = LiveCsvAuditLogger(tmp_path, trading_day=date(2026, 6, 15), async_write=False)
    pinned_now = now or _ts("10:00")
    executor = LiveSignalExecutor(
        _strategy_cfg(),
        _live_cfg(tmp_path, **(live_overrides or {})),
        tick_store,
        order_client,
        audit,
        session_id="FAILSAFE",
        now=lambda: pinned_now,
        tick_size=tick_size,
    )
    return executor, tick_store, order_client, audit


def _tick(price, *, bid=None, ask=None, ts=None):
    return MarketTick(TOKEN, SYMBOL, last_price=price, best_bid=bid, best_ask=ask, timestamp=ts or _ts())


def _failure_rows(tmp_path: Path) -> list[dict[str, str]]:
    path = tmp_path / "2026-06-15" / "failure_audit_2026-06-15.csv"
    if not path.exists():
        return []
    with path.open() as handle:
        return list(csv.DictReader(handle))


def _enter(executor, tick_store, price=154.0):
    tick_store.update(_tick(price, ask=price))
    result = executor.execute_signal(_signal())
    assert result.status == "OPEN", result.reason
    return result


# ---------------------------------------------------------------------------
# Fake order clients for specific failure modes
# ---------------------------------------------------------------------------
class NeverFillsEntryClient(FakeLiveOrderClient):
    def place_order(self, request: OrderRequest):
        snapshot = super().place_order(request)
        if request.side == Side.BUY:
            pending = replace(snapshot, status="OPEN", filled_quantity=0, pending_quantity=request.quantity, average_price=0.0)
            self.orders[snapshot.order_id] = pending
            return pending
        return snapshot

    def modify_order(self, order_id: str, *, price: float, variety: str = "regular"):
        # Broker never fills — a reprice only updates the price, the order stays OPEN.
        self.modified_orders.append((order_id, float(price)))
        snapshot = self.orders.get(order_id)
        if snapshot is not None:
            self.orders[order_id] = replace(snapshot, price=float(price))
            return self.orders[order_id]
        return super().modify_order(order_id, price=price, variety=variety)


class RejectingEntryClient(FakeLiveOrderClient):
    def place_order(self, request: OrderRequest):
        snapshot = super().place_order(request)
        if request.side == Side.BUY:
            rejected = replace(snapshot, status="REJECTED", filled_quantity=0, pending_quantity=0, status_message="margin shortfall")
            self.orders[snapshot.order_id] = rejected
            return rejected
        return snapshot


class RejectingEmergencyExitClient(FakeLiveOrderClient):
    def place_order(self, request: OrderRequest):
        snapshot = super().place_order(request)
        if request.side == Side.SELL and request.order_type == "MARKET":
            return self.reject_order(snapshot.order_id, "Emergency exit rejected")
        return snapshot


class FailingStopOrderClient(FakeLiveOrderClient):
    def place_order(self, request: OrderRequest):
        if request.order_type == "SL-M":
            raise RuntimeError("Kite stop placement failed")
        return super().place_order(request)


class FailingTargetOrderClient(FakeLiveOrderClient):
    def place_order(self, request: OrderRequest):
        if request.order_type == "LIMIT" and request.side == Side.SELL:
            raise RuntimeError("Kite target placement failed")
        return super().place_order(request)


class StopFillsDuringCancelClient(FakeLiveOrderClient):
    def cancel_order(self, order_id: str, variety: str = "regular"):
        snapshot = self.orders.get(order_id)
        if snapshot is not None and snapshot.order_type == "SL-M":
            self.cancelled_order_ids.append(order_id)
            return self.complete_order(order_id, average_price=snapshot.trigger_price or snapshot.price)
        return super().cancel_order(order_id, variety)


class StopCancelRaisesAfterFillClient(FakeLiveOrderClient):
    def cancel_order(self, order_id: str, variety: str = "regular"):
        snapshot = self.orders.get(order_id)
        if snapshot is not None and snapshot.order_type == "SL-M":
            self.cancelled_order_ids.append(order_id)
            self.complete_order(order_id, average_price=snapshot.trigger_price or snapshot.price)
            raise RuntimeError("Kite cancel rejected: order is already complete")
        return super().cancel_order(order_id, variety)


class ForceExitMarketFailsClient(FakeLiveOrderClient):
    def place_order(self, request: OrderRequest):
        if request.side == Side.SELL and request.order_type == "MARKET":
            raise RuntimeError("force-exit market order failed")
        return super().place_order(request)


class ZeroAvgExitClient(FakeLiveOrderClient):
    """Resting target completes but the broker reports no average price."""

    def complete_order(self, order_id, average_price=None):
        return super().complete_order(order_id, average_price=0.0)


# ===========================================================================
# A. round_to_tick — 18 cases
# ===========================================================================
@pytest.mark.parametrize(
    "price,tick,mode,expected",
    [
        (154.03, 0.05, "down", 154.00),
        (154.00, 0.05, "down", 154.00),
        (154.049, 0.05, "down", 154.00),
        (154.05, 0.05, "down", 154.05),
        (154.99, 0.05, "down", 154.95),
        (185.13, 0.05, "nearest", 185.15),
        (145.07, 0.05, "nearest", 145.05),
        (154.125, 0.05, "nearest", 154.15),
        (99.99, 0.05, "nearest", 100.00),
        (101.3, 0.5, "nearest", 101.5),
        (101.3, 0.5, "down", 101.0),
        (2.4, 1.0, "nearest", 2.0),
        (2.5, 1.0, "nearest", 3.0),
        (1.0, 1.0, "nearest", 1.0),
        (100.0, 0.0, "down", 100.0),
        (100.0, -0.05, "nearest", 100.0),
        (0.0, 0.05, "down", 0.0),
        (-5.0, 0.05, "nearest", -5.0),
    ],
)
def test_round_to_tick(price, tick, mode, expected):
    assert round_to_tick(price, tick, mode) == pytest.approx(expected)


@pytest.mark.parametrize("tick", [0.05, 0.5, 1.0])
@pytest.mark.parametrize("price", [100.01, 250.37, 999.93])
def test_round_to_tick_lands_on_grid(price, tick):
    for mode in ("down", "nearest"):
        rounded = round_to_tick(price, tick, mode)
        assert abs((rounded / tick) - round(rounded / tick)) < 1e-9


def test_round_down_never_exceeds_input():
    for price in (154.03, 154.049, 200.99, 12.34):
        assert round_to_tick(price, 0.05, "down") <= price + 1e-9


# ===========================================================================
# B. MarketTick semantics — 11 cases
# ===========================================================================
@pytest.mark.parametrize(
    "last,ask,expected",
    [(156.0, 157.0, 157.0), (156.0, None, 156.0), (156.0, 0.0, 156.0), (156.0, -1.0, 156.0)],
)
def test_executable_buy_price(last, ask, expected):
    assert _tick(last, ask=ask).executable_buy_price == pytest.approx(expected)


@pytest.mark.parametrize(
    "last,bid,expected",
    [(156.0, 155.0, 155.0), (156.0, None, 156.0), (156.0, 0.0, 156.0), (156.0, -1.0, 156.0)],
)
def test_executable_sell_price(last, bid, expected):
    assert _tick(last, bid=bid).executable_sell_price == pytest.approx(expected)


def test_tick_age_positive_for_past_tick():
    tick = MarketTick(TOKEN, SYMBOL, 100.0, timestamp=_ts("10:00"))
    assert tick.age_seconds(now=_ts("10:00") + timedelta(seconds=10)) == pytest.approx(10.0, abs=0.01)


def test_tick_age_clamped_for_future_tick():
    tick = MarketTick(TOKEN, SYMBOL, 100.0, timestamp=_ts("10:00"))
    assert tick.age_seconds(now=_ts("10:00") - timedelta(seconds=5)) == 0.0


def test_tick_age_zero_at_same_instant():
    tick = MarketTick(TOKEN, SYMBOL, 100.0, timestamp=_ts("10:00"))
    assert tick.age_seconds(now=_ts("10:00")) == pytest.approx(0.0, abs=0.01)


# ===========================================================================
# C. OrderSnapshot status semantics — 14 cases
# ===========================================================================
@pytest.mark.parametrize(
    "status,terminal,success,failed",
    [
        ("COMPLETE", True, True, False),
        ("complete", True, True, False),
        ("REJECTED", True, False, True),
        ("CANCELLED", True, False, True),
        ("OPEN", False, False, False),
        ("PENDING", False, False, False),
        ("TRIGGER PENDING", False, False, False),
        ("PUT ORDER REQ RECEIVED", False, False, False),
    ],
)
def test_order_status_semantics(status, terminal, success, failed):
    snap = OrderSnapshot(order_id="x", status=status)
    assert snap.is_terminal is terminal
    assert snap.is_success is success
    assert snap.is_failed is failed


def test_from_kite_order_parses_fields():
    snap = OrderSnapshot.from_kite_order(
        {
            "order_id": 42,
            "status": "COMPLETE",
            "tradingsymbol": SYMBOL,
            "exchange": "NFO",
            "order_type": "LIMIT",
            "transaction_type": "SELL",
            "quantity": 75,
            "filled_quantity": 75,
            "pending_quantity": 0,
            "price": 185.0,
            "trigger_price": 0.0,
            "average_price": 185.2,
            "status_message": "ok",
        }
    )
    assert snap.order_id == "42"
    assert snap.is_success and snap.side == "SELL"
    assert snap.filled_quantity == 75
    assert snap.average_price == pytest.approx(185.2)


def test_from_kite_order_defaults_when_missing():
    snap = OrderSnapshot.from_kite_order({"order_id": "9"})
    assert snap.order_id == "9"
    assert snap.status == "PENDING"
    assert snap.quantity == 0 and snap.average_price == 0.0


@pytest.mark.parametrize("raw_none_field", ["filled_quantity", "pending_quantity", "price", "average_price"])
def test_from_kite_order_handles_none_numerics(raw_none_field):
    raw = {"order_id": "1", "status": "OPEN", raw_none_field: None}
    snap = OrderSnapshot.from_kite_order(raw)
    assert snap.order_id == "1"


# ===========================================================================
# D. Entry cap (risk-relative slippage) — 6 cases
# ===========================================================================
@pytest.mark.parametrize(
    "entry,stop,fraction,expected_cap",
    [
        (155.0, 145.0, 0.25, 157.5),   # risk 10 -> 0.25*10=2.5 > 1.5 floor
        (155.0, 150.0, 0.25, 156.5),   # risk 5 -> 1.25 < 1.5 floor
        (100.0, 99.0, 0.25, 101.5),    # risk 1 -> floor
        (155.0, 155.0, 0.25, 156.5),   # risk 0 -> floor
        (155.0, 160.0, 0.25, 156.5),   # negative risk clamped -> floor
        (200.0, 180.0, 0.50, 210.0),   # risk 20 -> 0.5*20=10
    ],
)
def test_entry_cap_risk_relative(tmp_path, entry, stop, fraction, expected_cap):
    executor, *_ = _executor(tmp_path, live_overrides={"max_entry_slippage_risk_fraction": fraction})
    cap = executor._entry_cap(_signal(entry=entry, stop=stop))
    assert cap == pytest.approx(expected_cap)


# ===========================================================================
# E. Entry flow corner cases — 9 cases
# ===========================================================================
def test_entry_open_on_favorable_price(tmp_path):
    executor, tick_store, order_client, _ = _executor(tmp_path)
    result = _enter(executor, tick_store, price=154.0)
    assert [r.order_type for r in order_client.requests] == ["LIMIT", "LIMIT", "SL-M"]
    assert result.trade.entry_price == pytest.approx(154.0)


def test_entry_skipped_above_cap(tmp_path):
    # breakout 155, max_entry_slippage_points 2.25 -> ceiling 157.25. ask 158 is
    # above it, so the resting limit (157.25) never fills and the trade is skipped.
    executor, tick_store, order_client, _ = _executor(tmp_path)
    tick_store.update(_tick(158.0, ask=158.0))
    result = executor.execute_signal(_signal())
    assert result.status == "SKIPPED"
    # A resting limit WAS placed (capped at the ceiling) but did not fill.
    assert [r.order_type for r in order_client.requests] == ["LIMIT"]
    assert order_client.requests[0].price == pytest.approx(157.25)


def test_entry_skipped_no_tick(tmp_path):
    executor, _tick_store, order_client, _ = _executor(tmp_path)
    result = executor.execute_signal(_signal())
    assert result.status == "SKIPPED"
    assert order_client.requests == []


def test_entry_skipped_when_tick_is_stale(tmp_path):
    executor, tick_store, order_client, _ = _executor(tmp_path, live_overrides={"max_tick_age_seconds": 0.001})
    tick_store.update(_tick(154.0, ask=154.0, ts=_ts("09:30")))  # far in the past -> stale
    result = executor.execute_signal(_signal())
    assert result.status == "SKIPPED"
    assert order_client.requests == []


def test_entry_blocked_when_active_trade_open(tmp_path):
    executor, tick_store, order_client, _ = _executor(tmp_path)
    executor.active_trade = Trade(symbol=SYMBOL, status=TradeStatus.OPEN, quantity=75)
    tick_store.update(_tick(154.0, ask=154.0))
    result = executor.execute_signal(_signal())
    assert result.status == "SKIPPED"
    assert "duplicate" in result.reason.lower() or "open trade" in result.reason.lower()
    assert order_client.requests == []


def test_entry_blocked_for_non_buy_signal(tmp_path):
    executor, tick_store, order_client, _ = _executor(tmp_path)
    tick_store.update(_tick(154.0, ask=154.0))
    result = executor.execute_signal(_signal(side=Side.SELL, entry=155.0, stop=165.0, target=125.0))
    assert result.status == "SKIPPED"
    assert order_client.requests == []


def test_entry_order_exception_returns_error(tmp_path):
    class FailingEntry(FakeLiveOrderClient):
        def place_order(self, request):
            if request.side == Side.BUY:
                raise RuntimeError("entry placement failed")
            return super().place_order(request)

    executor, tick_store, _oc, _ = _executor(tmp_path, order_client=FailingEntry())
    tick_store.update(_tick(154.0, ask=154.0))
    result = executor.execute_signal(_signal())
    assert result.status == "ERROR"
    assert executor.active_trade is None


def test_entry_rejected_is_skipped_no_position(tmp_path):
    executor, tick_store, _oc, _ = _executor(tmp_path, order_client=RejectingEntryClient())
    tick_store.update(_tick(154.0, ask=154.0))
    result = executor.execute_signal(_signal())
    assert result.status == "SKIPPED"
    assert executor.active_trade is None


def test_entry_never_fills_is_cancelled_and_skipped(tmp_path):
    executor, tick_store, order_client, _ = _executor(tmp_path, order_client=NeverFillsEntryClient())
    tick_store.update(_tick(154.0, ask=154.0))
    result = executor.execute_signal(_signal())
    assert result.status == "SKIPPED"
    assert executor.active_trade is None
    assert order_client.cancelled_order_ids  # pending entry was cancelled


# ===========================================================================
# F. Protection placement degradation — 3 cases
# ===========================================================================
def test_stop_placement_failure_keeps_trade_open(tmp_path):
    executor, tick_store, _oc, _ = _executor(tmp_path, order_client=FailingStopOrderClient())
    tick_store.update(_tick(154.0, ask=154.0))
    result = executor.execute_signal(_signal())
    assert result.status == "OPEN"
    assert result.stop_order is None
    assert "exit orders failed" in result.reason


def test_target_placement_failure_flattens_at_market(tmp_path):
    # New policy: if the target LIMIT cannot be placed within the wait window, the lot
    # is squared off at MARKET and the trade is closed (rather than left running on the
    # tick monitor with no resting take-profit).
    executor, tick_store, order_client, _ = _executor(tmp_path, order_client=FailingTargetOrderClient())
    tick_store.update(_tick(154.0, ask=154.0, bid=153.0))
    result = executor.execute_signal(_signal())
    assert result.status == "CLOSED"
    assert executor.active_trade is None
    market_sells = [r for r in order_client.requests if r.side == Side.SELL and r.order_type == "MARKET"]
    assert len(market_sells) == 1
    assert result.trade is not None
    assert market_sells[0].quantity == result.trade.quantity


def test_disabled_protection_orders_are_not_sent(tmp_path):
    executor, tick_store, order_client, _ = _executor(
        tmp_path, live_overrides={"place_target_order": False, "place_protective_stop": False}
    )
    tick_store.update(_tick(154.0, ask=154.0))
    result = executor.execute_signal(_signal())
    assert result.status == "OPEN"
    assert [r.order_type for r in order_client.requests] == ["LIMIT"]  # entry only


# ===========================================================================
# G. Exit monitor corner cases — 10 cases
# ===========================================================================
def test_exit_on_target_via_resting_order(tmp_path):
    executor, tick_store, order_client, _ = _executor(tmp_path)
    entry = _enter(executor, tick_store)
    order_client.complete_order(str(entry.trade.metadata["target_order_id"]), average_price=185.0)
    tick_store.update(_tick(185.0, bid=185.0))
    result = executor.monitor_trade_until_exit(entry.trade, timeout_seconds=0.3)
    assert result.status == "CLOSED" and result.reason == "TARGET"
    assert executor.active_trade is None
    assert str(entry.trade.metadata["stop_order_id"]) in order_client.cancelled_order_ids


def test_exit_on_stop_via_resting_order(tmp_path):
    executor, tick_store, order_client, _ = _executor(tmp_path)
    entry = _enter(executor, tick_store)
    order_client.complete_order(str(entry.trade.metadata["stop_order_id"]), average_price=145.0)
    tick_store.update(_tick(145.0, bid=145.0))
    result = executor.monitor_trade_until_exit(entry.trade, timeout_seconds=0.3)
    assert result.status == "CLOSED" and result.reason == "STOP_LOSS"
    assert entry.trade.exit_price == pytest.approx(145.0)
    assert str(entry.trade.metadata["target_order_id"]) in order_client.cancelled_order_ids


def test_exit_target_rejected_falls_back_to_market(tmp_path):
    executor, tick_store, order_client, _ = _executor(tmp_path)
    entry = _enter(executor, tick_store)
    order_client.reject_order(str(entry.trade.metadata["target_order_id"]), "rejected")
    tick_store.update(_tick(185.0, bid=185.0))
    result = executor.monitor_trade_until_exit(entry.trade, timeout_seconds=0.3)
    assert result.status == "CLOSED"
    assert any(r.order_type == "MARKET" and r.side == Side.SELL for r in order_client.requests)


def test_exit_stop_rejected_falls_back_to_market(tmp_path):
    executor, tick_store, order_client, _ = _executor(tmp_path)
    entry = _enter(executor, tick_store)
    order_client.reject_order(str(entry.trade.metadata["stop_order_id"]), "rejected")
    tick_store.update(_tick(145.0, bid=145.0))
    result = executor.monitor_trade_until_exit(entry.trade, timeout_seconds=0.3)
    assert result.status == "CLOSED"
    assert any(r.order_type == "MARKET" and r.side == Side.SELL for r in order_client.requests)


def test_exit_resting_fill_during_cancel_not_double_sold(tmp_path):
    executor, tick_store, order_client, _ = _executor(tmp_path, order_client=StopFillsDuringCancelClient())
    entry = _enter(executor, tick_store)
    tick_store.update(_tick(145.0, bid=145.0))
    result = executor.monitor_trade_until_exit(entry.trade, timeout_seconds=0.4)
    assert result.status == "CLOSED" and result.reason == "STOP_LOSS"
    assert not any(r.order_type == "MARKET" and r.side == Side.SELL for r in order_client.requests)
    assert any("possible double sell" in row["reason"] for row in _failure_rows(tmp_path))


def test_exit_cancel_raises_after_fill_not_double_sold(tmp_path):
    executor, tick_store, order_client, _ = _executor(tmp_path, order_client=StopCancelRaisesAfterFillClient())
    entry = _enter(executor, tick_store)
    tick_store.update(_tick(145.0, bid=145.0))
    result = executor.monitor_trade_until_exit(entry.trade, timeout_seconds=0.4)
    assert result.status == "CLOSED" and result.reason == "STOP_LOSS"
    assert entry.trade.exit_price == pytest.approx(145.0)
    assert not any(r.order_type == "MARKET" and r.side == Side.SELL for r in order_client.requests)
    assert any("possible double sell" in row["reason"] for row in _failure_rows(tmp_path))


def test_exit_emergency_market_rejected_reports_pending(tmp_path):
    executor, tick_store, order_client, _ = _executor(
        tmp_path, order_client=RejectingEmergencyExitClient(),
        live_overrides={"exit_timeout_seconds": 0.01, "exit_retry_delay_seconds": 0.05},
    )
    entry = _enter(executor, tick_store)
    order_client.reject_order(str(entry.trade.metadata["target_order_id"]), "rejected")
    tick_store.update(_tick(185.0, bid=185.0))
    result = executor.monitor_trade_until_exit(entry.trade, timeout_seconds=0.05)
    assert result.status == "EXIT_PENDING"
    assert entry.trade.is_open is True
    assert executor.active_trade is entry.trade


def test_exit_immediate_on_gap_through_target(tmp_path):
    executor, tick_store, order_client, _ = _executor(tmp_path)
    entry = _enter(executor, tick_store)
    order_client.complete_order(str(entry.trade.metadata["target_order_id"]), average_price=200.0)
    tick_store.update(_tick(200.0, bid=200.0))  # gapped far beyond target
    result = executor.monitor_trade_until_exit(entry.trade, timeout_seconds=0.3)
    assert result.status == "CLOSED" and result.reason == "TARGET"


def test_monitor_no_trigger_times_out(tmp_path):
    executor, tick_store, _oc, _ = _executor(tmp_path)
    entry = _enter(executor, tick_store)
    tick_store.update(_tick(160.0, bid=160.0))  # between stop and target
    result = executor.monitor_trade_until_exit(entry.trade, timeout_seconds=0.1)
    assert result.status == "TIMEOUT"
    assert entry.trade.is_open is True


def test_monitor_returns_closed_for_already_closed_trade(tmp_path):
    executor, _tick_store, _oc, _ = _executor(tmp_path)
    trade = Trade(symbol=SYMBOL, status=TradeStatus.OPEN, quantity=75, entry_price=154.0, stop_loss=145.0, target=185.0)
    trade.close_trade(185.0, _ts("11:00"), ExitReason.TARGET, TradeStatus.CLOSED)
    result = executor.monitor_trade_until_exit(trade, timeout_seconds=0.1)
    assert result.status == "CLOSED"


def test_exit_zero_average_price_falls_back_to_reference(tmp_path):
    executor, tick_store, order_client, _ = _executor(tmp_path, order_client=ZeroAvgExitClient())
    entry = _enter(executor, tick_store)
    order_client.complete_order(str(entry.trade.metadata["target_order_id"]))  # avg forced to 0
    tick_store.update(_tick(185.0, bid=185.0))
    result = executor.monitor_trade_until_exit(entry.trade, timeout_seconds=0.3)
    assert result.status == "CLOSED"
    assert entry.trade.exit_price == pytest.approx(entry.trade.target)


# ===========================================================================
# H. Force-exit (15:10 square-off) — 5 cases
# ===========================================================================
def test_force_exit_squares_off_after_cutoff(tmp_path):
    executor, tick_store, order_client, _ = _executor(tmp_path, now=_ts("15:15"))
    tick_store.update(_tick(154.0, bid=154.0, ask=154.0, ts=_ts("15:15")))
    entry = executor.execute_signal(_signal())
    assert entry.status == "OPEN"
    result = executor.monitor_trade_until_exit(entry.trade, timeout_seconds=0.5)
    assert result.status == "CLOSED" and result.reason == "FORCE_EXIT"
    assert str(entry.trade.metadata["target_order_id"]) in order_client.cancelled_order_ids
    assert str(entry.trade.metadata["stop_order_id"]) in order_client.cancelled_order_ids
    assert any(r.order_type == "MARKET" and r.side == Side.SELL for r in order_client.requests)


def test_force_exit_reuses_protective_fill(tmp_path):
    executor, tick_store, order_client, _ = _executor(tmp_path, now=_ts("15:15"))
    tick_store.update(_tick(154.0, bid=154.0, ask=154.0, ts=_ts("15:15")))
    entry = executor.execute_signal(_signal())
    order_client.complete_order(str(entry.trade.metadata["target_order_id"]), average_price=185.0)
    result = executor.monitor_trade_until_exit(entry.trade, timeout_seconds=0.5)
    assert result.status == "CLOSED" and result.reason == "TARGET"
    assert not any(r.order_type == "MARKET" and r.side == Side.SELL for r in order_client.requests)


def test_force_exit_market_failure_reports_pending_critical(tmp_path):
    executor, tick_store, _oc, _ = _executor(tmp_path, now=_ts("15:15"), order_client=ForceExitMarketFailsClient())
    tick_store.update(_tick(154.0, bid=154.0, ask=154.0, ts=_ts("15:15")))
    entry = executor.execute_signal(_signal())
    result = executor.monitor_trade_until_exit(entry.trade, timeout_seconds=0.5)
    assert result.status == "EXIT_PENDING"
    assert any(row["severity"] == "CRITICAL" for row in _failure_rows(tmp_path))


def test_no_force_exit_before_cutoff(tmp_path):
    executor, tick_store, order_client, _ = _executor(tmp_path, now=_ts("11:00"))
    tick_store.update(_tick(154.0, ask=154.0, ts=_ts("11:00")))
    entry = executor.execute_signal(_signal())
    order_client.complete_order(str(entry.trade.metadata["target_order_id"]), average_price=185.0)
    tick_store.update(_tick(185.0, bid=185.0, ts=_ts("11:00")))
    result = executor.monitor_trade_until_exit(entry.trade, timeout_seconds=0.3)
    assert result.reason == "TARGET"  # normal exit, not force exit


def test_force_exit_datetime_uses_configured_cutoff(tmp_path):
    executor, _tick_store, _oc, _ = _executor(tmp_path, now=_ts("15:15"))
    trade = Trade(symbol=SYMBOL, entry_time=_ts("10:00"), status=TradeStatus.OPEN, quantity=75)
    cutoff = executor._force_exit_datetime(trade)
    assert cutoff.hour == 15 and cutoff.minute == 10
    assert cutoff.date() == date(2026, 6, 15)


# ===========================================================================
# I. Risk manager validation — 13 cases
# ===========================================================================
def _risk(**cfg):
    base = dict(quantity=1, max_capital_per_trade=100_000)
    base.update(cfg)
    return RiskManager(_strategy_cfg(**base))


def test_risk_valid_signal_passes():
    _risk().validate_signal(_signal(entry=155, stop=145, target=185), date(2026, 6, 15), 0)


@pytest.mark.parametrize(
    "entry,stop,target",
    [
        (0.0, 145.0, 185.0),       # entry <= 0
        (float("nan"), 145, 185),  # entry NaN
        (155.0, 0.0, 185.0),       # stop <= 0
        (155.0, 145.0, 0.0),       # target <= 0
        (155.0, 156.0, 185.0),     # stop >= entry
        (155.0, 145.0, 150.0),     # target <= entry
        (155.0, 155.0, 185.0),     # zero risk (stop == entry)
    ],
)
def test_risk_rejects_invalid_levels(entry, stop, target):
    with pytest.raises(RiskViolationError):
        _risk().validate_signal(_signal(entry=entry, stop=stop, target=target), date(2026, 6, 15), 0)


def test_risk_rejects_duplicate_open_trade():
    with pytest.raises(RiskViolationError):
        _risk().validate_signal(_signal(), date(2026, 6, 15), open_trade_count=1)


def test_risk_rejects_when_daily_trade_limit_reached():
    rm = _risk(max_trades_per_day=1)
    rm.record_trade_pnl(date(2026, 6, 15), 100.0)
    with pytest.raises(RiskViolationError):
        rm.validate_signal(_signal(), date(2026, 6, 15), 0)


def test_risk_rejects_when_daily_loss_limit_breached():
    rm = _risk(max_daily_loss=5000)
    rm.record_trade_pnl(date(2026, 6, 15), -6000.0)
    with pytest.raises(RiskViolationError):
        rm.validate_signal(_signal(), date(2026, 6, 15), 0)


def test_risk_rejects_when_capital_exceeded():
    rm = RiskManager(_strategy_cfg(quantity=75, max_capital_per_trade=1000))
    with pytest.raises(RiskViolationError):
        rm.validate_signal(_signal(entry=155, stop=145, target=185), date(2026, 6, 15), 0)


def test_risk_daily_counters_isolated_per_date():
    rm = _risk(max_trades_per_day=1)
    rm.record_trade_pnl(date(2026, 6, 15), 100.0)
    rm.validate_signal(_signal(), date(2026, 6, 16), 0)  # next day is fresh


# ===========================================================================
# J. Closed-candle reconciliation (no lookahead) — 14 cases
# ===========================================================================
@pytest.mark.parametrize(
    "interval,minutes",
    [("minute", 1), ("3minute", 3), ("5minute", 5), ("15minute", 15), ("30minute", 30), ("60minute", 60), ("weird", 1)],
)
def test_interval_minutes(interval, minutes):
    assert interval_minutes(interval) == minutes


@pytest.mark.parametrize(
    "interval,expected",
    [("minute", 60), ("3minute", 180), ("5minute", 300), ("60minute", 3600)],
)
def test_reconcile_interval_seconds(interval, expected):
    assert reconcile_interval_seconds(interval) == expected


@pytest.mark.parametrize(
    "candle,now,interval,closed",
    [
        ("10:00", "10:02", "3minute", False),  # still forming
        ("10:00", "10:03", "3minute", True),   # exactly closed
        ("10:00", "10:04", "3minute", True),   # well past
        ("10:00", "10:04", "5minute", False),  # 5min not closed yet
        ("10:00", "10:05", "5minute", True),   # 5min closed
    ],
)
def test_is_closed_candle(candle, now, interval, closed):
    assert is_closed_candle(_ts(candle), interval, _ts(now)) is closed


@pytest.mark.parametrize(
    "tick_time,interval,expected_start",
    [
        ("10:01", "3minute", "10:00"),
        ("10:02", "3minute", "10:00"),
        ("10:03", "3minute", "10:03"),
        ("10:06", "5minute", "10:05"),
        ("09:15", "5minute", "09:15"),
    ],
)
def test_candle_start_for_time(tick_time, interval, expected_start):
    assert candle_start_for_time(_ts(tick_time), interval) == _ts(expected_start)


def test_build_candle_rows_drops_in_progress_candle():
    inst = LiveInstrument(TOKEN, SYMBOL, "NFO")
    raw = [
        {"date": _ts("10:00"), "open": 1, "high": 2, "low": 0.5, "close": 1.5, "volume": 10},
        {"date": _ts("10:03"), "open": 1.5, "high": 2.5, "low": 1.0, "close": 2.0, "volume": 12},  # still forming at 10:04
    ]
    rows = build_candle_rows(raw, inst, "3minute", _ts("10:04"))
    assert [r["timestamp"] for r in rows] == [_ts("10:00").isoformat()]


def test_build_candle_rows_keeps_all_closed():
    inst = LiveInstrument(TOKEN, SYMBOL, "NFO")
    raw = [
        {"date": _ts("10:00"), "open": 1, "high": 2, "low": 0.5, "close": 1.5, "volume": 10},
        {"date": _ts("10:03"), "open": 1.5, "high": 2.5, "low": 1.0, "close": 2.0, "volume": 12},
    ]
    rows = build_candle_rows(raw, inst, "3minute", _ts("10:10"))
    assert len(rows) == 2
    assert all(r["source"] == "KITE_HISTORICAL_RECONCILE" for r in rows)


# ===========================================================================
# K. WebSocket candle builder — 7 cases
# ===========================================================================
def _builder():
    return WebSocketCandleBuilder([LiveInstrument(TOKEN, SYMBOL, "NFO")], "3minute")


def test_socket_first_tick_opens_no_close():
    assert _builder().update(_tick(100.0, ts=_ts("10:00"))) == []


def test_socket_same_bucket_tick_updates_no_close():
    b = _builder()
    b.update(_tick(100.0, ts=_ts("10:00")))
    assert b.update(_tick(101.0, ts=_ts("10:01"))) == []


def test_socket_next_bucket_closes_prior_candle():
    b = _builder()
    b.update(_tick(100.0, ts=_ts("10:00")))
    b.update(_tick(105.0, ts=_ts("10:01")))
    b.update(_tick(95.0, ts=_ts("10:02")))
    rows = b.update(_tick(102.0, ts=_ts("10:03")))
    assert len(rows) == 1
    row = rows[0]
    assert row["timestamp"] == _ts("10:00").isoformat()
    # close is the last tick WITHIN the 10:00 bucket (95.0 @ 10:02); the 10:03 tick opens a new candle.
    assert row["open"] == 100.0 and row["high"] == 105.0 and row["low"] == 95.0 and row["close"] == 95.0


def test_socket_old_tick_ignored():
    b = _builder()
    b.update(_tick(100.0, ts=_ts("10:03")))
    assert b.update(_tick(99.0, ts=_ts("10:00"))) == []


def test_socket_nonpositive_price_ignored():
    b = _builder()
    assert b.update(_tick(0.0, ts=_ts("10:00"))) == []


def test_socket_unknown_token_ignored():
    b = _builder()
    assert b.update(MarketTick(999, "OTHER", last_price=100.0, timestamp=_ts("10:00"))) == []


def test_socket_volume_is_delta():
    b = _builder()
    b.update(MarketTick(TOKEN, SYMBOL, 100.0, timestamp=_ts("10:00"), volume=1000.0))
    b.update(MarketTick(TOKEN, SYMBOL, 101.0, timestamp=_ts("10:01"), volume=1500.0))
    rows = b.update(MarketTick(TOKEN, SYMBOL, 102.0, timestamp=_ts("10:03"), volume=1500.0))
    assert rows[0]["volume"] == pytest.approx(500.0)


# ===========================================================================
# L. KiteOrderClient safety gate & param building — 11 cases
# ===========================================================================
class FakeKite:
    ORDER_TYPE_SLM = "SL-M"

    def __init__(self):
        self.placed: list[dict] = []
        self.cancelled: list[dict] = []
        self._orders: list[dict] = []

    def place_order(self, **params):
        self.placed.append(params)
        order = {"order_id": "K123", "status": "COMPLETE", "tradingsymbol": params["tradingsymbol"]}
        self._orders.append(order)
        return "K123"

    def cancel_order(self, variety, order_id):
        self.cancelled.append({"variety": variety, "order_id": order_id})
        return order_id

    def orders(self):
        return self._orders

    def positions(self):
        return {"net": []}


def _buy_request(**kwargs):
    defaults = dict(symbol=SYMBOL, exchange="NFO", side=Side.BUY, order_type="LIMIT", quantity=75, product="MIS", price=154.0)
    defaults.update(kwargs)
    return OrderRequest(**defaults)


@pytest.mark.parametrize(
    "mode,enable,dry_run,should_raise",
    [
        (TradingMode.PAPER, False, False, True),
        (TradingMode.LIVE, False, False, True),
        (TradingMode.BACKTEST, True, False, True),
        (TradingMode.LIVE, True, False, False),
        (TradingMode.PAPER, False, True, False),  # dry_run bypasses gate
    ],
)
def test_kite_order_gate(mode, enable, dry_run, should_raise):
    client = KiteOrderClient(kite=FakeKite(), mode=mode, enable_live_trading=enable, dry_run=dry_run)
    if should_raise:
        with pytest.raises(LiveTradingNotEnabledError):
            client.place_order(_buy_request())
    else:
        snap = client.place_order(_buy_request())
        assert snap.order_id


def test_kite_place_order_builds_params():
    kite = FakeKite()
    client = KiteOrderClient(kite=kite, mode=TradingMode.LIVE, enable_live_trading=True)
    client.place_order(_buy_request(tag="ATBSESSIONENTRYEXTRALONGTAG"))
    params = kite.placed[-1]
    assert params["variety"] == "regular"
    assert params["exchange"] == "NFO"
    assert params["tradingsymbol"] == SYMBOL
    assert params["transaction_type"] == "BUY"
    assert params["product"] == "MIS"
    assert params["order_type"] == "LIMIT"
    assert params["price"] == 154.0
    assert len(params["tag"]) <= 20


def test_kite_slm_order_type_mapping():
    kite = FakeKite()
    client = KiteOrderClient(kite=kite, mode=TradingMode.LIVE, enable_live_trading=True)
    req = _buy_request(side=Side.SELL, order_type="SL-M", price=None, trigger_price=145.0, market_protection=2.0)
    client.place_order(req)
    assert kite.placed[-1]["order_type"] == "SL-M"
    assert kite.placed[-1]["trigger_price"] == 145.0
    assert kite.placed[-1]["market_protection"] == 2.0


def test_kite_market_order_includes_market_protection():
    kite = FakeKite()
    client = KiteOrderClient(kite=kite, mode=TradingMode.LIVE, enable_live_trading=True)
    req = _buy_request(side=Side.SELL, order_type="MARKET", price=None, market_protection=2.0)
    client.place_order(req)
    assert kite.placed[-1]["order_type"] == "MARKET"
    assert kite.placed[-1]["market_protection"] == 2.0


def test_kite_dry_run_does_not_call_broker():
    kite = FakeKite()
    client = KiteOrderClient(kite=kite, mode=TradingMode.LIVE, enable_live_trading=True, dry_run=True)
    snap = client.place_order(_buy_request())
    assert snap.is_success
    assert kite.placed == []


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("123", "123"),
        ({"order_id": "456"}, "456"),
        ([{"order_id": "789"}], "789"),
        (321, "321"),
    ],
)
def test_kite_extract_order_id(raw, expected):
    assert KiteOrderClient._extract_order_id(raw) == expected


def test_kite_get_order_reads_order_book():
    kite = FakeKite()
    client = KiteOrderClient(kite=kite, mode=TradingMode.LIVE, enable_live_trading=True)
    client.place_order(_buy_request())
    snap = client.get_order("K123")
    assert snap is not None and snap.order_id == "K123" and snap.is_success
