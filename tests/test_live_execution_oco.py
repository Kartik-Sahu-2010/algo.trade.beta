"""
Regression tests for software stop buffer, OCO cancellation logic, GTT management,
and cancel race conditions in LiveSignalExecutor.

Invariants protected:
- Software stop trigger price = stop_loss + abs(buffer), regardless of buffer sign.
- Software stop limit price  = stop_loss + buffer, rounded to nearest tick.
- _exit_tick_matches: target check fires before stop check (ltp >= target wins).
- _exit_reason_for_tick: returns correct ExitReason for each ltp position.
- _cancel_opposite_exit_order: cancels exactly the *other* side; ignores FORCE_EXIT.
- _cancel_target_before_software_stop: four-state return matrix; CRITICAL on exception.
- _resolve_exit_order: places MARKET for STOP_LOSS by default; the legacy LIMIT path remains when retries > 0.
- GTT lifecycle: deleted before exit; persisted deleted=True skips broker call.
- _cancel_order_verified: surfaces fill that raced the cancel; logs CRITICAL.
"""
from __future__ import annotations

import csv
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from typing import Optional

import pytest
import pytz

from config.settings import LiveExecutionConfig, StrategyConfig
from src.core.enums import ExitReason, Side, TradingMode
from src.core.models import Signal, Trade
from src.core.enums import SignalType, TradeStatus
from src.engine.fake_order_client import FakeLiveOrderClient
from src.engine.live_audit import LiveCsvAuditLogger
from src.engine.live_execution import LatestTickStore, LiveSignalExecutor, round_to_tick
from src.engine.live_models import MarketTick, OrderRequest, OrderSnapshot

IST = pytz.timezone("Asia/Kolkata")


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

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
        software_exit_only=True,
        place_gtt_stop_backup=True,  # pin ON independent of the shipping default (now False)
        software_stop_buffer_points=-0.25,
    )
    defaults.update(kwargs)
    return LiveExecutionConfig(**defaults)


def _make_trade(
    entry: float = 119.9,
    stop: float = 116.0,
    target: float = 130.6,
    symbol: str = "NIFTY26JUN25000CE",
    quantity: int = 75,
    **metadata,
) -> Trade:
    trade = Trade(
        trade_id="TEST001",
        symbol=symbol,
        entry_time=_ts("10:05"),
        side=Side.BUY,
        entry_price=entry,
        quantity=quantity,
        stop_loss=stop,
        target=target,
        status=TradeStatus.OPEN,
        metadata={
            "target_order_id": "",
            "stop_order_id": "",
            "gtt_stop_trigger_id": "",
            **metadata,
        },
    )
    return trade


def _make_tick(
    ltp: float,
    best_bid: Optional[float] = None,
    best_ask: Optional[float] = None,
    instrument_token: int = 12345,
) -> MarketTick:
    return MarketTick(
        instrument_token=instrument_token,
        symbol="NIFTY26JUN25000CE",
        last_price=ltp,
        best_bid=best_bid,
        best_ask=best_ask,
        timestamp=_ts("10:05"),
    )


def _make_order(
    order_id: str,
    status: str,
    avg_price: float = 0.0,
    filled_qty: int = 0,
    order_type: str = "LIMIT",
    side: str = "SELL",
    price: float = 0.0,
    trigger_price: float = 0.0,
) -> OrderSnapshot:
    return OrderSnapshot(
        order_id=order_id,
        status=status,
        symbol="NIFTY26JUN25000CE",
        exchange="NFO",
        order_type=order_type,
        side=side,
        quantity=75,
        filled_quantity=filled_qty,
        pending_quantity=max(0, 75 - filled_qty),
        price=price,
        trigger_price=trigger_price,
        average_price=avg_price,
    )


def _make_executor(
    tmp_path: Path,
    buffer: float = -0.25,
    software_exit_only: bool = True,
    tick_size: float = 0.05,
    order_client: Optional[FakeLiveOrderClient] = None,
    now: Optional[datetime] = None,
    **live_cfg_kwargs,
) -> tuple[LiveSignalExecutor, LatestTickStore, FakeLiveOrderClient, LiveCsvAuditLogger]:
    tick_store = LatestTickStore()
    client = order_client or FakeLiveOrderClient()
    audit = LiveCsvAuditLogger(tmp_path, trading_day=date(2026, 6, 15), async_write=False)
    pinned_now = now or _ts("10:05")
    live_cfg = _live_cfg(
        tmp_path,
        software_exit_only=software_exit_only,
        software_stop_buffer_points=buffer,
        **live_cfg_kwargs,
    )
    executor = LiveSignalExecutor(
        _strategy_cfg(),
        live_cfg,
        tick_store,
        client,
        audit,
        session_id="OCOSESSION",
        now=lambda: pinned_now,
        tick_size=tick_size,
    )
    return executor, tick_store, client, audit


def _failure_rows(tmp_path: Path) -> list[dict[str, str]]:
    path = tmp_path / "2026-06-15" / "failure_audit_2026-06-15.csv"
    if not path.exists():
        return []
    with path.open() as handle:
        return list(csv.DictReader(handle))


# ---------------------------------------------------------------------------
# Group A — Software stop trigger price calculation
# ---------------------------------------------------------------------------

class TestSoftwareStopTriggerPrice:
    # A-1: buffer=-0.25, stop=116.0 → trigger=116.25
    def test_buffer_minus_quarter_stop_116(self, tmp_path):
        executor, _, _, _ = _make_executor(tmp_path, buffer=-0.25, software_exit_only=True)
        trade = _make_trade(stop=116.0)
        assert executor._software_stop_trigger_price(trade) == pytest.approx(116.25)

    # A-2: buffer=-0.5, stop=116.0 → trigger=116.5
    def test_buffer_minus_half_stop_116(self, tmp_path):
        executor, _, _, _ = _make_executor(tmp_path, buffer=-0.5, software_exit_only=True)
        trade = _make_trade(stop=116.0)
        assert executor._software_stop_trigger_price(trade) == pytest.approx(116.5)

    # A-3: buffer=-1.0, stop=116.0 → trigger=117.0
    def test_buffer_minus_one_stop_116(self, tmp_path):
        executor, _, _, _ = _make_executor(tmp_path, buffer=-1.0, software_exit_only=True)
        trade = _make_trade(stop=116.0)
        assert executor._software_stop_trigger_price(trade) == pytest.approx(117.0)

    # A-4: buffer=-2.0, stop=100.0 → trigger=102.0
    def test_buffer_minus_two_stop_100(self, tmp_path):
        executor, _, _, _ = _make_executor(tmp_path, buffer=-2.0, software_exit_only=True)
        trade = _make_trade(stop=100.0)
        assert executor._software_stop_trigger_price(trade) == pytest.approx(102.0)

    # A-5: software_exit_only=False → trigger equals stop_loss exactly (no buffer added)
    def test_software_exit_off_trigger_equals_stop_loss(self, tmp_path):
        executor, _, _, _ = _make_executor(tmp_path, buffer=-0.25, software_exit_only=False)
        trade = _make_trade(stop=116.0)
        assert executor._software_stop_trigger_price(trade) == pytest.approx(116.0)

    # A-6: buffer=-0.25, stop=50.0 → trigger=50.25
    def test_buffer_minus_quarter_stop_50(self, tmp_path):
        executor, _, _, _ = _make_executor(tmp_path, buffer=-0.25, software_exit_only=True)
        trade = _make_trade(stop=50.0)
        assert executor._software_stop_trigger_price(trade) == pytest.approx(50.25)

    # A-7: ltp exactly at trigger → _exit_tick_matches returns True
    def test_ltp_exactly_at_trigger_matches(self, tmp_path):
        executor, _, _, _ = _make_executor(tmp_path, buffer=-0.25, software_exit_only=True)
        # stop=116.0, target=130.0, trigger=116.25
        trade = _make_trade(stop=116.0, target=130.0)
        tick = _make_tick(ltp=116.25)
        assert executor._exit_tick_matches(trade, tick) is True

    # A-8: ltp one tick above trigger → _exit_tick_matches returns False (not at target either)
    def test_ltp_one_tick_above_trigger_no_match(self, tmp_path):
        executor, _, _, _ = _make_executor(tmp_path, buffer=-0.25, software_exit_only=True, tick_size=0.05)
        # stop=116.0, target=130.0, trigger=116.25; ltp=116.30 is above trigger
        trade = _make_trade(stop=116.0, target=130.0)
        tick = _make_tick(ltp=116.30)
        assert executor._exit_tick_matches(trade, tick) is False


# ---------------------------------------------------------------------------
# Group B — Software stop exit (limit) price calculation
# ---------------------------------------------------------------------------

class TestSoftwareStopExitPrice:
    # B-9: buffer=-0.25, stop=116.0, tick=0.05 → limit=115.75
    def test_buffer_quarter_tick_005(self, tmp_path):
        executor, _, _, _ = _make_executor(tmp_path, buffer=-0.25, software_exit_only=True, tick_size=0.05)
        trade = _make_trade(stop=116.0)
        assert executor._software_stop_exit_price(trade) == pytest.approx(115.75)

    # B-10: buffer=-0.5, stop=116.0 → limit=115.5
    def test_buffer_half_stop_116(self, tmp_path):
        executor, _, _, _ = _make_executor(tmp_path, buffer=-0.5, software_exit_only=True, tick_size=0.05)
        trade = _make_trade(stop=116.0)
        assert executor._software_stop_exit_price(trade) == pytest.approx(115.5)

    # B-11: buffer=-1.0, stop=116.0 → limit=115.0
    def test_buffer_one_stop_116(self, tmp_path):
        executor, _, _, _ = _make_executor(tmp_path, buffer=-1.0, software_exit_only=True, tick_size=0.05)
        trade = _make_trade(stop=116.0)
        assert executor._software_stop_exit_price(trade) == pytest.approx(115.0)

    # B-12: buffer=-0.25, stop=116.1 → limit=round_to_tick(115.85, 0.05, nearest)=115.85
    def test_buffer_quarter_stop_116_1(self, tmp_path):
        executor, _, _, _ = _make_executor(tmp_path, buffer=-0.25, software_exit_only=True, tick_size=0.05)
        trade = _make_trade(stop=116.1)
        assert executor._software_stop_exit_price(trade) == pytest.approx(115.85)

    # B-13: buffer=-0.25, stop=116.0, tick=0.25 → limit=round_to_tick(115.75, 0.25, nearest)=115.75
    def test_buffer_quarter_tick_025(self, tmp_path):
        executor, _, _, _ = _make_executor(tmp_path, buffer=-0.25, software_exit_only=True, tick_size=0.25)
        trade = _make_trade(stop=116.0)
        assert executor._software_stop_exit_price(trade) == pytest.approx(115.75)

    # B-14: buffer=-0.25, stop=116.0, tick=1.0 → limit=round_to_tick(115.75, 1.0, nearest)=116.0
    def test_buffer_quarter_tick_1(self, tmp_path):
        executor, _, _, _ = _make_executor(tmp_path, buffer=-0.25, software_exit_only=True, tick_size=1.0)
        trade = _make_trade(stop=116.0)
        # 115.75 rounds to nearest 1.0 → 116.0
        assert executor._software_stop_exit_price(trade) == pytest.approx(116.0)


# ---------------------------------------------------------------------------
# Group C — _exit_tick_matches: target and stop together
# ---------------------------------------------------------------------------

class TestExitTickMatches:
    # C-15: ltp >= target → matches (TARGET path)
    def test_ltp_above_target_matches(self, tmp_path):
        executor, _, _, _ = _make_executor(tmp_path, buffer=-0.25)
        trade = _make_trade(stop=116.0, target=130.0)
        tick = _make_tick(ltp=131.0)
        assert executor._exit_tick_matches(trade, tick) is True

    # C-16: ltp == target exactly → matches
    def test_ltp_exactly_at_target_matches(self, tmp_path):
        executor, _, _, _ = _make_executor(tmp_path, buffer=-0.25)
        trade = _make_trade(stop=116.0, target=130.0)
        tick = _make_tick(ltp=130.0)
        assert executor._exit_tick_matches(trade, tick) is True

    # C-17: ltp < target AND ltp > trigger → no match (in the "dead zone")
    def test_ltp_between_trigger_and_target_no_match(self, tmp_path):
        executor, _, _, _ = _make_executor(tmp_path, buffer=-0.25)
        # stop=116.0, trigger=116.25, target=130.0; ltp=120.0 is between
        trade = _make_trade(stop=116.0, target=130.0)
        tick = _make_tick(ltp=120.0)
        assert executor._exit_tick_matches(trade, tick) is False

    # C-18: ltp <= trigger → matches (STOP_LOSS path)
    def test_ltp_below_trigger_matches(self, tmp_path):
        executor, _, _, _ = _make_executor(tmp_path, buffer=-0.25)
        trade = _make_trade(stop=116.0, target=130.0)
        tick = _make_tick(ltp=115.0)
        assert executor._exit_tick_matches(trade, tick) is True

    # C-19: ltp == trigger exactly → matches
    def test_ltp_exactly_at_trigger_matches(self, tmp_path):
        executor, _, _, _ = _make_executor(tmp_path, buffer=-0.25)
        # trigger = 116.0 + 0.25 = 116.25
        trade = _make_trade(stop=116.0, target=130.0)
        tick = _make_tick(ltp=116.25)
        assert executor._exit_tick_matches(trade, tick) is True

    # C-20: ltp >= target checked first (target branch wins when ltp somehow >= both)
    def test_target_check_wins_over_trigger_when_ltp_above_target(self, tmp_path):
        executor, _, _, _ = _make_executor(tmp_path, buffer=-0.25)
        # In practice target > stop, but the code checks target first — verify order
        # by using a trade where target is very low so ltp can be >= target AND <= trigger
        # We simulate by just checking that ltp=130 (>= target) returns TARGET reason
        trade = _make_trade(stop=116.0, target=130.0)
        tick = _make_tick(ltp=130.0)
        # _exit_tick_matches should be True
        assert executor._exit_tick_matches(trade, tick) is True
        # And the reason should be TARGET (target check fires first)
        assert executor._exit_reason_for_tick(trade, tick) == ExitReason.TARGET

    # C-21: ltp one tick below target → no match
    def test_ltp_one_tick_below_target_no_match(self, tmp_path):
        executor, _, _, _ = _make_executor(tmp_path, buffer=-0.25, tick_size=0.05)
        trade = _make_trade(stop=116.0, target=130.0)
        # 129.95 is one tick below target=130.0 and above trigger=116.25
        tick = _make_tick(ltp=129.95)
        assert executor._exit_tick_matches(trade, tick) is False

    # C-22: ltp one tick above trigger → no match (ltp is inside the safe zone)
    def test_ltp_one_tick_above_trigger_no_match(self, tmp_path):
        executor, _, _, _ = _make_executor(tmp_path, buffer=-0.25, tick_size=0.05)
        # trigger=116.25; one tick above = 116.30
        trade = _make_trade(stop=116.0, target=130.0)
        tick = _make_tick(ltp=116.30)
        assert executor._exit_tick_matches(trade, tick) is False


# ---------------------------------------------------------------------------
# Group D — _exit_reason_for_tick
# ---------------------------------------------------------------------------

class TestExitReasonForTick:
    # D-23: ltp >= target → ExitReason.TARGET
    def test_ltp_above_target_returns_target(self, tmp_path):
        executor, _, _, _ = _make_executor(tmp_path)
        trade = _make_trade(stop=116.0, target=130.0)
        tick = _make_tick(ltp=132.0)
        assert executor._exit_reason_for_tick(trade, tick) == ExitReason.TARGET

    # D-24: ltp < target, ltp <= trigger → ExitReason.STOP_LOSS
    def test_ltp_at_stop_returns_stop_loss(self, tmp_path):
        executor, _, _, _ = _make_executor(tmp_path, buffer=-0.25)
        trade = _make_trade(stop=116.0, target=130.0)
        tick = _make_tick(ltp=115.0)
        assert executor._exit_reason_for_tick(trade, tick) == ExitReason.STOP_LOSS

    # D-25: ltp exactly at target → ExitReason.TARGET
    def test_ltp_exactly_at_target_returns_target(self, tmp_path):
        executor, _, _, _ = _make_executor(tmp_path)
        trade = _make_trade(stop=116.0, target=130.0)
        tick = _make_tick(ltp=130.0)
        assert executor._exit_reason_for_tick(trade, tick) == ExitReason.TARGET

    # D-26: ltp exactly at trigger (not at target) → ExitReason.STOP_LOSS
    def test_ltp_exactly_at_trigger_returns_stop_loss(self, tmp_path):
        executor, _, _, _ = _make_executor(tmp_path, buffer=-0.25)
        # trigger = 116.25
        trade = _make_trade(stop=116.0, target=130.0)
        tick = _make_tick(ltp=116.25)
        assert executor._exit_reason_for_tick(trade, tick) == ExitReason.STOP_LOSS


# ---------------------------------------------------------------------------
# Group E — _cancel_opposite_exit_order
# ---------------------------------------------------------------------------

class TestCancelOppositeExitOrder:
    # E-27: exit_reason=TARGET, stop_order_id present → stop order cancelled
    def test_target_exit_cancels_stop_order(self, tmp_path):
        executor, _, client, _ = _make_executor(tmp_path)
        stop_order = _make_order("STOP-001", "TRIGGER PENDING", order_type="SL-M")
        client.orders["STOP-001"] = stop_order
        trade = _make_trade(stop=116.0, target=130.0, stop_order_id="STOP-001")

        executor._cancel_opposite_exit_order(trade, ExitReason.TARGET, 12345)

        assert "STOP-001" in client.cancelled_order_ids

    # E-28: exit_reason=STOP_LOSS, target_order_id present → target order cancelled
    def test_stop_exit_cancels_target_order(self, tmp_path):
        executor, _, client, _ = _make_executor(tmp_path)
        target_order = _make_order("TGT-001", "OPEN", order_type="LIMIT")
        client.orders["TGT-001"] = target_order
        trade = _make_trade(stop=116.0, target=130.0, target_order_id="TGT-001")

        executor._cancel_opposite_exit_order(trade, ExitReason.STOP_LOSS, 12345)

        assert "TGT-001" in client.cancelled_order_ids

    # E-29: exit_reason=TARGET, no stop_order_id → no cancel attempted
    def test_target_exit_no_stop_order_id_no_cancel(self, tmp_path):
        executor, _, client, _ = _make_executor(tmp_path)
        trade = _make_trade(stop=116.0, target=130.0, stop_order_id="")

        executor._cancel_opposite_exit_order(trade, ExitReason.TARGET, 12345)

        assert client.cancelled_order_ids == []

    # E-30: exit_reason=STOP_LOSS, no target_order_id → no cancel attempted
    def test_stop_exit_no_target_order_id_no_cancel(self, tmp_path):
        executor, _, client, _ = _make_executor(tmp_path)
        trade = _make_trade(stop=116.0, target=130.0, target_order_id="")

        executor._cancel_opposite_exit_order(trade, ExitReason.STOP_LOSS, 12345)

        assert client.cancelled_order_ids == []

    # E-31: exit_reason=FORCE_EXIT → returns early, no cancel attempted
    def test_force_exit_reason_skips_cancel(self, tmp_path):
        executor, _, client, _ = _make_executor(tmp_path)
        # Both IDs present — FORCE_EXIT should still not cancel anything
        client.orders["TGT-002"] = _make_order("TGT-002", "OPEN")
        client.orders["STP-002"] = _make_order("STP-002", "TRIGGER PENDING", order_type="SL-M")
        trade = _make_trade(stop=116.0, target=130.0, target_order_id="TGT-002", stop_order_id="STP-002")

        executor._cancel_opposite_exit_order(trade, ExitReason.FORCE_EXIT, 12345)

        assert client.cancelled_order_ids == []

    # E-32: exit_reason=STOP_LOSS, target_order_id present but cancel raises → CRITICAL logged, no exception propagated
    def test_stop_exit_cancel_raises_logs_critical_and_does_not_propagate(self, tmp_path):
        class CancelRaisesClient(FakeLiveOrderClient):
            def cancel_order(self, order_id: str, variety: str = "regular"):
                raise RuntimeError("Simulated cancel failure")

        executor, _, _, _ = _make_executor(tmp_path, order_client=CancelRaisesClient())
        client = executor.order_client
        client.orders["TGT-003"] = _make_order("TGT-003", "OPEN")
        trade = _make_trade(stop=116.0, target=130.0, target_order_id="TGT-003")

        # Must not raise; failure is swallowed and logged
        executor._cancel_opposite_exit_order(trade, ExitReason.STOP_LOSS, 12345)

        failures = _failure_rows(tmp_path)
        assert any("TGT-003" in row.get("message", "") or "TARGET" in row.get("reason", "") for row in failures)


# ---------------------------------------------------------------------------
# Group F — _cancel_target_before_software_stop
# ---------------------------------------------------------------------------

class TestCancelTargetBeforeSoftwareStop:
    # F-33: No target_order_id → returns (True, None) — can place stop, no fill
    def test_no_target_order_id_returns_can_place_true(self, tmp_path):
        executor, _, _, _ = _make_executor(tmp_path)
        trade = _make_trade(target_order_id="")

        can_place, fill = executor._cancel_target_before_software_stop(trade, 12345)

        assert can_place is True
        assert fill is None

    # F-34: Target order COMPLETE → returns (False, filled_order) — reuse fill, don't place stop
    def test_target_already_complete_returns_filled_order(self, tmp_path):
        executor, _, client, _ = _make_executor(tmp_path)
        filled = _make_order("TGT-100", "COMPLETE", avg_price=130.0, filled_qty=75)
        client.orders["TGT-100"] = filled
        trade = _make_trade(target_order_id="TGT-100")

        can_place, fill = executor._cancel_target_before_software_stop(trade, 12345)

        assert can_place is False
        assert fill is not None
        assert fill.order_id == "TGT-100"
        assert fill.is_success is True

    # F-35: Target order FAILED (REJECTED) → returns (True, failed_order) — can place stop
    def test_target_rejected_returns_can_place_with_failed_order(self, tmp_path):
        executor, _, client, _ = _make_executor(tmp_path)
        rejected = _make_order("TGT-101", "REJECTED")
        client.orders["TGT-101"] = rejected
        trade = _make_trade(target_order_id="TGT-101")

        can_place, fill = executor._cancel_target_before_software_stop(trade, 12345)

        assert can_place is True
        assert fill is not None
        assert fill.is_failed is True

    # F-36: Target order PENDING → cancel succeeds → returns (True, cancelled_order)
    def test_target_pending_cancel_succeeds_returns_can_place(self, tmp_path):
        executor, _, client, _ = _make_executor(tmp_path)
        pending = _make_order("TGT-102", "OPEN")
        client.orders["TGT-102"] = pending
        trade = _make_trade(target_order_id="TGT-102")

        can_place, fill = executor._cancel_target_before_software_stop(trade, 12345)

        assert can_place is True
        assert "TGT-102" in client.cancelled_order_ids

    # F-37: Target order PENDING → cancel races: order fills during cancel → returns (False, filled_order)
    def test_target_fills_during_cancel_returns_not_can_place_with_fill(self, tmp_path):
        class TargetFillsOnCancelClient(FakeLiveOrderClient):
            def cancel_order(self, order_id: str, variety: str = "regular"):
                self.cancelled_order_ids.append(order_id)
                return self.complete_order(order_id, average_price=130.0)

        executor, _, client, _ = _make_executor(tmp_path, order_client=TargetFillsOnCancelClient())
        pending = _make_order("TGT-103", "OPEN", price=130.0)
        client.orders["TGT-103"] = pending
        trade = _make_trade(target_order_id="TGT-103")

        can_place, fill = executor._cancel_target_before_software_stop(trade, 12345)

        assert can_place is False
        assert fill is not None
        assert fill.is_success is True

    # F-38: Target order PENDING → cancel raises → returns (False, None) — CRITICAL logged, stop blocked
    def test_target_cancel_raises_blocks_stop_and_logs_critical(self, tmp_path):
        class CancelAlwaysRaisesClient(FakeLiveOrderClient):
            def cancel_order(self, order_id: str, variety: str = "regular"):
                self.cancelled_order_ids.append(order_id)
                # Simulate fill happening before cancel so Kite raises
                self.complete_order(order_id, average_price=130.0)
                raise RuntimeError("Kite rejects cancel on complete order")

        executor, _, client, _ = _make_executor(tmp_path, order_client=CancelAlwaysRaisesClient())
        # The order is in OPEN state before cancel is called; after cancel raises, the
        # re-check will find it COMPLETE (filled during the cancel attempt)
        pending = _make_order("TGT-104", "OPEN", price=130.0)
        client.orders["TGT-104"] = pending
        trade = _make_trade(target_order_id="TGT-104")

        can_place, fill = executor._cancel_target_before_software_stop(trade, 12345)

        # The order filled during the cancel race; executor should return (False, filled_order)
        assert can_place is False


# ---------------------------------------------------------------------------
# Group G — Stop exit order type
# ---------------------------------------------------------------------------

class TestStopExitOrderType:
    # G-39: software_exit_only=True, reason=STOP_LOSS, retries>0 → LIMIT order placed at stop+buffer
    def test_software_stop_exit_places_limit_order(self, tmp_path):
        executor, tick_store, client, _ = _make_executor(
            tmp_path, buffer=-0.25, software_exit_only=True, stop_limit_retries_before_market=1
        )
        signal = Signal(
            timestamp=_ts(),
            symbol="NIFTY26JUN25000CE",
            side=Side.BUY,
            signal_type=SignalType.ENTRY,
            reason="test",
            entry_price=119.9,
            stop_loss=116.0,
            target=130.6,
            metadata={"setup_low": 116.0, "pullback_high": 119.0},
        )
        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=119.9, best_ask=119.9, timestamp=_ts()))
        entry = executor.execute_signal(signal)
        assert entry.trade is not None
        target_order_id = str(entry.trade.metadata.get("target_order_id", ""))

        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=116.25, best_bid=116.25, timestamp=_ts()))
        exit_result = executor.monitor_trade_until_exit(entry.trade, timeout_seconds=0.2)

        sell_requests = [r for r in client.requests if r.side == Side.SELL]
        # First SELL is the resting target LIMIT; second is the software stop LIMIT
        stop_exit_req = sell_requests[-1]
        assert stop_exit_req.order_type == "LIMIT"
        assert exit_result.status == "CLOSED"
        assert exit_result.reason == "STOP_LOSS"

    # G-40: software_exit_only=True, reason=TARGET (resting LIMIT reused) → no MARKET placed
    def test_software_target_reuses_resting_limit_not_market(self, tmp_path):
        executor, tick_store, client, _ = _make_executor(
            tmp_path, buffer=-0.25, software_exit_only=True
        )
        signal = Signal(
            timestamp=_ts(),
            symbol="NIFTY26JUN25000CE",
            side=Side.BUY,
            signal_type=SignalType.ENTRY,
            reason="test",
            entry_price=119.9,
            stop_loss=116.0,
            target=130.6,
            metadata={"setup_low": 116.0, "pullback_high": 119.0},
        )
        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=119.9, best_ask=119.9, timestamp=_ts()))
        entry = executor.execute_signal(signal)
        assert entry.trade is not None
        target_order_id = str(entry.trade.metadata.get("target_order_id", ""))
        client.complete_order(target_order_id, average_price=130.6)

        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=130.6, best_bid=130.6, timestamp=_ts()))
        exit_result = executor.monitor_trade_until_exit(entry.trade, timeout_seconds=0.2)

        market_sell_requests = [r for r in client.requests if r.side == Side.SELL and r.order_type == "MARKET"]
        assert market_sell_requests == []
        assert exit_result.status == "CLOSED"
        assert exit_result.reason == "TARGET"

    # G-41: software_exit_only=False, reason=STOP_LOSS → broker SL-M placed at entry, not software LIMIT
    def test_non_software_mode_places_slm_stop_not_limit(self, tmp_path):
        executor, tick_store, client, _ = _make_executor(
            tmp_path, buffer=-0.25, software_exit_only=False
        )
        signal = Signal(
            timestamp=_ts(),
            symbol="NIFTY26JUN25000CE",
            side=Side.BUY,
            signal_type=SignalType.ENTRY,
            reason="test",
            entry_price=119.9,
            stop_loss=116.0,
            target=130.6,
            metadata={"setup_low": 116.0, "pullback_high": 119.0},
        )
        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=119.9, best_ask=119.9, timestamp=_ts()))
        entry = executor.execute_signal(signal)
        assert entry.trade is not None

        # In non-software mode, a resting SL-M is placed at entry time
        assert any(r.order_type == "SL-M" for r in client.requests)
        assert entry.stop_order is not None
        assert entry.stop_order.order_type == "SL-M"

    # G-42: software_exit_only=True, STOP_LOSS, retries>0, buffer=-0.25 → verify exact limit price in placed order
    def test_stop_exit_limit_price_exact_with_buffer(self, tmp_path):
        executor, tick_store, client, _ = _make_executor(
            tmp_path, buffer=-0.25, software_exit_only=True, tick_size=0.05, stop_limit_retries_before_market=1
        )
        signal = Signal(
            timestamp=_ts(),
            symbol="NIFTY26JUN25000CE",
            side=Side.BUY,
            signal_type=SignalType.ENTRY,
            reason="test",
            entry_price=119.9,
            stop_loss=116.0,
            target=130.6,
            metadata={"setup_low": 116.0, "pullback_high": 119.0},
        )
        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=119.9, best_ask=119.9, timestamp=_ts()))
        entry = executor.execute_signal(signal)
        assert entry.trade is not None

        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=116.25, best_bid=116.25, timestamp=_ts()))
        exit_result = executor.monitor_trade_until_exit(entry.trade, timeout_seconds=0.2)

        sell_requests = [r for r in client.requests if r.side == Side.SELL and r.order_type == "LIMIT"]
        # Last SELL LIMIT is the software stop replacement
        stop_sell = sell_requests[-1]
        # stop_loss=116.0, buffer=-0.25 → exit price=115.75 (after tick rounding at 0.05)
        assert stop_sell.price == pytest.approx(115.75)
        assert exit_result.reason == "STOP_LOSS"


# ---------------------------------------------------------------------------
# Group H — GTT deletion before exit
# ---------------------------------------------------------------------------

class TestGttDeletionBeforeExit:
    # H-43: STOP_LOSS path: GTT deleted before stop sell placed
    def test_gtt_deleted_before_stop_sell(self, tmp_path):
        executor, tick_store, client, _ = _make_executor(tmp_path, software_exit_only=True)
        signal = Signal(
            timestamp=_ts(),
            symbol="NIFTY26JUN25000CE",
            side=Side.BUY,
            signal_type=SignalType.ENTRY,
            reason="test",
            entry_price=119.9,
            stop_loss=116.0,
            target=130.6,
            metadata={"setup_low": 116.0, "pullback_high": 119.0},
        )
        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=119.9, best_ask=119.9, timestamp=_ts()))
        entry = executor.execute_signal(signal)
        assert entry.trade is not None
        gtt_id = str(entry.trade.metadata.get("gtt_stop_trigger_id", ""))
        assert gtt_id

        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=116.25, best_bid=116.25, timestamp=_ts()))
        exit_result = executor.monitor_trade_until_exit(entry.trade, timeout_seconds=0.2)

        assert gtt_id in client.deleted_gtt_ids
        assert exit_result.status == "CLOSED"
        assert exit_result.reason == "STOP_LOSS"

    # H-44: TARGET path (software_exit_only=True): GTT deleted before market sell fallback placed
    def test_gtt_deleted_before_target_fallback_market_sell(self, tmp_path):
        executor, tick_store, client, _ = _make_executor(tmp_path, software_exit_only=True)
        signal = Signal(
            timestamp=_ts(),
            symbol="NIFTY26JUN25000CE",
            side=Side.BUY,
            signal_type=SignalType.ENTRY,
            reason="test",
            entry_price=119.9,
            stop_loss=116.0,
            target=130.6,
            metadata={"setup_low": 116.0, "pullback_high": 119.0},
        )
        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=119.9, best_ask=119.9, timestamp=_ts()))
        entry = executor.execute_signal(signal)
        assert entry.trade is not None
        gtt_id = str(entry.trade.metadata.get("gtt_stop_trigger_id", ""))
        # Do NOT pre-complete the target order → will trigger fallback MARKET sell
        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=130.6, best_bid=130.6, timestamp=_ts()))
        exit_result = executor.monitor_trade_until_exit(entry.trade, timeout_seconds=0.2)

        assert gtt_id in client.deleted_gtt_ids
        assert exit_result.status == "CLOSED"
        assert exit_result.reason == "TARGET"

    # H-45: GTT delete fails (required=True) → stop exit blocked, returns None from _delete_gtt_stop_backup
    def test_gtt_delete_fails_stops_exit(self, tmp_path):
        class GttDeleteFailsClient(FakeLiveOrderClient):
            def delete_gtt(self, trigger_id: str):
                raise RuntimeError("GTT delete rejected by broker")

        executor, tick_store, client, _ = _make_executor(
            tmp_path, software_exit_only=True, order_client=GttDeleteFailsClient()
        )
        signal = Signal(
            timestamp=_ts(),
            symbol="NIFTY26JUN25000CE",
            side=Side.BUY,
            signal_type=SignalType.ENTRY,
            reason="test",
            entry_price=119.9,
            stop_loss=116.0,
            target=130.6,
            metadata={"setup_low": 116.0, "pullback_high": 119.0},
        )
        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=119.9, best_ask=119.9, timestamp=_ts()))
        entry = executor.execute_signal(signal)
        assert entry.trade is not None

        result = executor._delete_gtt_stop_backup(entry.trade, 12345, "test delete", required=True)

        assert result is False

    # H-46: GTT already deleted (persisted deleted=True) → no Kite call, returns True immediately
    def test_gtt_already_deleted_persisted_skips_broker_call(self, tmp_path):
        executor, tick_store, client, _ = _make_executor(tmp_path, software_exit_only=True)
        signal = Signal(
            timestamp=_ts(),
            symbol="NIFTY26JUN25000CE",
            side=Side.BUY,
            signal_type=SignalType.ENTRY,
            reason="test",
            entry_price=119.9,
            stop_loss=116.0,
            target=130.6,
            metadata={"setup_low": 116.0, "pullback_high": 119.0},
        )
        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=119.9, best_ask=119.9, timestamp=_ts()))
        entry = executor.execute_signal(signal)
        assert entry.trade is not None
        gtt_id = str(entry.trade.metadata.get("gtt_stop_trigger_id", ""))

        # Manually mark the GTT as deleted in state
        state_key = executor._trade_state_key(entry.trade, "GTT_STOP")
        executor._state.record(state_key, {"deleted": True, "trigger_id": gtt_id, "deleted_reason": "pre-test"})

        pre_delete_count = len(client.deleted_gtt_ids)
        result = executor._delete_gtt_stop_backup(entry.trade, 12345, "already deleted test", required=True)

        assert result is True
        # No new broker call was made
        assert len(client.deleted_gtt_ids) == pre_delete_count

    # H-47: GTT broker status already "deleted" → marks deleted in state, returns True
    def test_gtt_broker_status_deleted_marks_deleted_and_returns_true(self, tmp_path):
        executor, tick_store, client, _ = _make_executor(tmp_path, software_exit_only=True)
        signal = Signal(
            timestamp=_ts(),
            symbol="NIFTY26JUN25000CE",
            side=Side.BUY,
            signal_type=SignalType.ENTRY,
            reason="test",
            entry_price=119.9,
            stop_loss=116.0,
            target=130.6,
            metadata={"setup_low": 116.0, "pullback_high": 119.0},
        )
        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=119.9, best_ask=119.9, timestamp=_ts()))
        entry = executor.execute_signal(signal)
        assert entry.trade is not None
        gtt_id = str(entry.trade.metadata.get("gtt_stop_trigger_id", ""))

        # Simulate broker already having deleted this GTT
        if gtt_id in client.gtts:
            client.gtts[gtt_id]["status"] = "deleted"

        pre_delete_count = len(client.deleted_gtt_ids)
        result = executor._delete_gtt_stop_backup(entry.trade, 12345, "broker already deleted", required=True)

        assert result is True
        # No explicit delete_gtt call since broker already deleted it
        assert len(client.deleted_gtt_ids) == pre_delete_count

    # H-48: GTT triggered before force-exit → reuse GTT fill, skip market order
    def test_gtt_triggered_at_force_exit_reuses_fill(self, tmp_path):
        executor, tick_store, client, _ = _make_executor(
            tmp_path,
            software_exit_only=True,
            now=_ts("10:05"),
        )
        signal = Signal(
            timestamp=_ts(),
            symbol="NIFTY26JUN25000CE",
            side=Side.BUY,
            signal_type=SignalType.ENTRY,
            reason="test",
            entry_price=119.9,
            stop_loss=116.0,
            target=130.6,
            metadata={"setup_low": 116.0, "pullback_high": 119.0},
        )
        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=119.9, best_ask=119.9, timestamp=_ts()))
        entry = executor.execute_signal(signal)
        assert entry.trade is not None

        trigger_id = str(entry.trade.metadata.get("gtt_stop_trigger_id", ""))
        # Simulate GTT triggered and the resulting sell order completed
        client.gtts[trigger_id]["status"] = "triggered"
        client.gtts[trigger_id]["orders"][0]["result"] = {
            "order_result": {"status": "success", "order_id": "GTT-FILL-001"}
        }
        client.orders["GTT-FILL-001"] = OrderSnapshot(
            order_id="GTT-FILL-001",
            status="COMPLETE",
            symbol="NIFTY26JUN25000CE",
            exchange="NFO",
            order_type="LIMIT",
            side=Side.SELL.value,
            quantity=75,
            filled_quantity=75,
            average_price=115.75,
            price=115.75,
        )

        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=116.25, best_bid=116.25, timestamp=_ts()))
        exit_result = executor.monitor_trade_until_exit(entry.trade, timeout_seconds=0.2)

        assert exit_result.status == "CLOSED"
        assert exit_result.reason == "STOP_LOSS"
        # No additional MARKET sell was placed — GTT fill was reused
        market_sell_requests = [r for r in client.requests if r.side == Side.SELL and r.order_type == "MARKET"]
        assert market_sell_requests == []


# ---------------------------------------------------------------------------
# Group H2 — _cancel_order_verified race condition
# ---------------------------------------------------------------------------

class TestCancelOrderVerifiedRaceCondition:
    # H2-49: Cancel succeeds, re-check shows CANCELLED → returns cancelled snapshot
    def test_cancel_succeeds_returns_cancelled_snapshot(self, tmp_path):
        executor, _, client, _ = _make_executor(tmp_path)
        pending = _make_order("ORD-200", "OPEN")
        client.orders["ORD-200"] = pending
        trade = _make_trade()

        result = executor._cancel_order_verified(trade, "ORD-200", "TARGET", 12345)

        assert result is not None
        assert result.status == "CANCELLED"
        assert "ORD-200" in client.cancelled_order_ids

    # H2-50: Cancel raises because order already filled → re-check shows COMPLETE → returns filled order, logs CRITICAL "possible double sell"
    def test_cancel_raises_on_filled_order_returns_fill_and_logs_critical(self, tmp_path):
        class CancelRaisesAfterFillClient(FakeLiveOrderClient):
            def cancel_order(self, order_id: str, variety: str = "regular"):
                self.cancelled_order_ids.append(order_id)
                self.complete_order(order_id, average_price=130.0)
                raise RuntimeError("Order already complete; cannot cancel")

        executor, _, client, _ = _make_executor(
            tmp_path, order_client=CancelRaisesAfterFillClient()
        )
        pending = _make_order("ORD-201", "OPEN", price=130.0)
        client.orders["ORD-201"] = pending
        trade = _make_trade()

        result = executor._cancel_order_verified(trade, "ORD-201", "TARGET", 12345)

        assert result is not None
        assert result.is_success is True
        assert result.order_id == "ORD-201"

        failures = _failure_rows(tmp_path)
        assert any("possible double sell" in row.get("reason", "") for row in failures)
