from __future__ import annotations

import csv
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from threading import Thread

import pytest
import pytz

from config.settings import LiveExecutionConfig, StrategyConfig
from src.core.enums import ExitReason, Side, TradingMode, TradeStatus
from src.core.exceptions import LiveTradingNotEnabledError
from src.core.models import Signal, Trade
from src.core.enums import SignalType
from src.engine.fake_order_client import FakeLiveOrderClient
from src.engine.live_audit import LiveCsvAuditLogger
from src.engine.live_execution import LatestTickStore, LiveSignalExecutor, round_to_tick
from src.engine.live_models import MarketTick, OrderRequest, OrderSnapshot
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
        max_entry_slippage_points=2.25,  # pin the entry ceiling so tests don't track the shipping default
        software_stop_buffer_points=-1.0,  # pin the stop buffer so tests don't track the shipping default
        entry_wait_timeout_seconds=0.02,
        price_check_interval_ms=10,
        order_checks_per_second=20,
        entry_order_timeout_seconds=0.02,
        exit_timeout_seconds=0.02,
        target_placement_wait_seconds=0.05,  # keep the limit->market fallback fast in tests
        place_gtt_stop_backup=True,  # pin ON independent of the shipping default (now False)
        max_tick_age_seconds=10**9,
        audit_log_dir=str(tmp_path),
        software_exit_only=False,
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


def _executor(
    tmp_path: Path,
    now: datetime | None = None,
    order_client: FakeLiveOrderClient | None = None,
) -> tuple[LiveSignalExecutor, LatestTickStore, FakeLiveOrderClient, LiveCsvAuditLogger]:
    tick_store = LatestTickStore()
    order_client = order_client or FakeLiveOrderClient()
    # Model marketable fills: a BUY LIMIT fills at the live ask (price improvement).
    order_client.tick_store = tick_store
    order_client.token = 12345
    audit = LiveCsvAuditLogger(tmp_path, trading_day=date(2026, 6, 15), async_write=False)
    pinned_now = now or _ts("10:00")
    executor = LiveSignalExecutor(
        _strategy_cfg(),
        _live_cfg(tmp_path),
        tick_store,
        order_client,
        audit,
        session_id="TESTSESSION",
        now=lambda: pinned_now,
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


class PartiallyFilledEntryOrderClient(FakeLiveOrderClient):
    def place_order(self, request: OrderRequest):
        snapshot = super().place_order(request)
        if request.side == Side.BUY:
            partial = replace(
                snapshot,
                status="OPEN",
                filled_quantity=25,
                pending_quantity=request.quantity - 25,
                average_price=float(request.price or 0.0),
            )
            self.orders[snapshot.order_id] = partial
            return partial
        return snapshot

    def cancel_order(self, order_id: str, variety: str = "regular"):
        self.cancelled_order_ids.append(order_id)
        snapshot = self.orders[order_id]
        cancelled = replace(snapshot, status="CANCELLED", pending_quantity=0)
        self.orders[order_id] = cancelled
        return cancelled


class SparseCancelPartialEntryOrderClient(PartiallyFilledEntryOrderClient):
    def cancel_order(self, order_id: str, variety: str = "regular"):
        self.cancelled_order_ids.append(order_id)
        snapshot = self.orders[order_id]
        cancelled = replace(snapshot, status="CANCELLED", filled_quantity=0, pending_quantity=0)
        self.orders[order_id] = cancelled
        return cancelled


class StopFillsDuringCancelClient(FakeLiveOrderClient):
    """Resting SL-M actually fills at the broker at the instant we try to cancel it."""

    def cancel_order(self, order_id: str, variety: str = "regular"):
        snapshot = self.orders.get(order_id)
        if snapshot is not None and snapshot.order_type == "SL-M":
            self.cancelled_order_ids.append(order_id)
            return self.complete_order(order_id, average_price=snapshot.trigger_price or snapshot.price)
        return super().cancel_order(order_id, variety)


class StopCancelRaisesAfterFillClient(FakeLiveOrderClient):
    """SL-M fills at the broker, so the cancel call itself is rejected (raises).

    Mirrors Kite refusing to cancel an order that has already moved to COMPLETE.
    The order store reflects the fill, so a status re-check after the failed cancel
    must surface it instead of letting the executor send a duplicate market sell.
    """

    def cancel_order(self, order_id: str, variety: str = "regular"):
        snapshot = self.orders.get(order_id)
        if snapshot is not None and snapshot.order_type == "SL-M":
            self.cancelled_order_ids.append(order_id)
            self.complete_order(order_id, average_price=snapshot.trigger_price or snapshot.price)
            raise RuntimeError("Kite cancel rejected: order is already complete")
        return super().cancel_order(order_id, variety)


class TargetFillsDuringCancelClient(FakeLiveOrderClient):
    def cancel_order(self, order_id: str, variety: str = "regular"):
        snapshot = self.orders.get(order_id)
        if snapshot is not None and snapshot.order_type == "LIMIT" and snapshot.side == Side.SELL.value:
            self.cancelled_order_ids.append(order_id)
            return self.complete_order(order_id, average_price=snapshot.price)
        return super().cancel_order(order_id, variety)


class MarketExitStaysOpenClient(FakeLiveOrderClient):
    def place_order(self, request: OrderRequest):
        snapshot = super().place_order(request)
        if request.side == Side.SELL and (request.order_type == "MARKET" or (request.tag and request.tag.endswith("EXT"))):
            pending = replace(
                snapshot,
                status="OPEN",
                filled_quantity=0,
                pending_quantity=request.quantity,
                average_price=0.0,
            )
            self.orders[snapshot.order_id] = pending
            return pending
        return snapshot


class ExistingPositionClient(FakeLiveOrderClient):
    def get_positions(self):
        return {"net": [{"exchange": "NFO", "tradingsymbol": "NIFTY26JUN25000CE", "quantity": 75}]}


class TargetLimitRejectedClient(FakeLiveOrderClient):
    """Every resting target SELL LIMIT is rejected by the broker, so the executor's
    'limit -> wait -> market' fallback must square the position off at market."""

    def place_order(self, request: OrderRequest):
        snapshot = super().place_order(request)
        if request.side == Side.SELL and request.order_type == "LIMIT":
            return self.reject_order(snapshot.order_id, "Target limit rejected")
        return snapshot


class FirstTargetLimitRejectedClient(FakeLiveOrderClient):
    """Only the first resting target SELL LIMIT (T1) is rejected; T2 is accepted.

    Exercises the 'one leg failed → flatten everything and cancel the leg that DID
    place' path so a half-protected dual-target position is never left running.
    """

    def __init__(self) -> None:
        super().__init__()
        self._sell_limit_count = 0

    def place_order(self, request: OrderRequest):
        snapshot = super().place_order(request)
        if request.side == Side.SELL and request.order_type == "LIMIT":
            self._sell_limit_count += 1
            if self._sell_limit_count == 1:
                return self.reject_order(snapshot.order_id, "T1 limit rejected")
        return snapshot


class GttModifyRaisesClient(FakeLiveOrderClient):
    """modify_gtt always raises, so reducing the GTT after a partial must fail-soft:
    the partial still books and the runner keeps running."""

    def modify_gtt(self, *args, **kwargs):
        raise RuntimeError("Kite GTT modify failed")


class EntryFillsDuringTimeoutCancelClient(FakeLiveOrderClient):
    """BUY limit stays OPEN through the entry timeout, then fills at the broker exactly
    as the executor cancels it. The verified cancel must surface the fill and open the
    trade instead of leaking an unmonitored long with no stop/target."""

    def place_order(self, request: OrderRequest):
        snapshot = super().place_order(request)
        if request.side == Side.BUY:
            pending = replace(snapshot, status="OPEN", filled_quantity=0, pending_quantity=request.quantity, average_price=0.0)
            self.orders[snapshot.order_id] = pending
            return pending
        return snapshot

    def modify_order(self, order_id: str, *, price: float, variety: str = "regular"):
        # Broker still isn't filling — a reprice just changes the price, stays OPEN,
        # so the entry timeout + cancel-race path is what gets exercised.
        self.modified_orders.append((order_id, float(price)))
        snapshot = self.orders.get(order_id)
        if snapshot is not None:
            self.orders[order_id] = replace(snapshot, price=float(price))
            return self.orders[order_id]
        return super().modify_order(order_id, price=price, variety=variety)

    def cancel_order(self, order_id: str, variety: str = "regular"):
        snapshot = self.orders.get(order_id)
        if snapshot is not None and snapshot.side == Side.BUY.value:
            self.cancelled_order_ids.append(order_id)
            return self.complete_order(order_id, average_price=snapshot.price)
        return super().cancel_order(order_id, variety)


class EntryCancelRaisesAfterFillClient(EntryFillsDuringTimeoutCancelClient):
    """The BUY fills at the broker, so the cancel call itself is rejected (raises).

    Mirrors Kite refusing to cancel an order that already moved to COMPLETE. A status
    re-check after the failed cancel must surface the fill and open the trade.
    """

    def cancel_order(self, order_id: str, variety: str = "regular"):
        snapshot = self.orders.get(order_id)
        if snapshot is not None and snapshot.side == Side.BUY.value:
            self.cancelled_order_ids.append(order_id)
            self.complete_order(order_id, average_price=snapshot.price)
            raise RuntimeError("Kite cancel rejected: order is already complete")
        return super().cancel_order(order_id, variety)


class ForceExitRejectsThenFillsClient(FakeLiveOrderClient):
    """First force-exit market square-off is rejected; the retry fills."""

    def __init__(self) -> None:
        super().__init__()
        self.force_exit_attempts = 0

    def place_order(self, request: OrderRequest):
        snapshot = super().place_order(request)
        if request.side == Side.SELL and request.order_type == "MARKET":
            self.force_exit_attempts += 1
            if self.force_exit_attempts == 1:
                return self.reject_order(snapshot.order_id, "Force-exit rejected once")
        return snapshot


class ForceExitAlwaysRejectsClient(FakeLiveOrderClient):
    """Every force-exit market square-off is rejected by the broker."""

    def place_order(self, request: OrderRequest):
        snapshot = super().place_order(request)
        if request.side == Side.SELL and request.order_type == "MARKET":
            return self.reject_order(snapshot.order_id, "Force-exit rejected")
        return snapshot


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


def _broker_rows(tmp_path: Path) -> list[dict[str, str]]:
    path = tmp_path / "2026-06-15" / "broker_audit_2026-06-15.csv"
    with path.open() as handle:
        return list(csv.DictReader(handle))


def test_round_to_tick_down_and_nearest():
    # round DOWN (BUY limit: never exceed the cap)
    assert round_to_tick(154.03, 0.05, "down") == pytest.approx(154.00)
    assert round_to_tick(154.00, 0.05, "down") == pytest.approx(154.00)
    # round NEAREST (target/stop), ties go up
    assert round_to_tick(185.13, 0.05, "nearest") == pytest.approx(185.15)
    assert round_to_tick(145.07, 0.05, "nearest") == pytest.approx(145.05)
    assert round_to_tick(154.125, 0.05, "nearest") == pytest.approx(154.15)
    # other tick sizes
    assert round_to_tick(101.3, 0.5, "nearest") == pytest.approx(101.5)
    assert round_to_tick(101.3, 0.5, "down") == pytest.approx(101.0)
    # tick <= 0 leaves the price untouched
    assert round_to_tick(100.0, 0.0, "down") == pytest.approx(100.0)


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
    def test_skips_entry_when_price_runs_above_max_slippage(self, tmp_path):
        # breakout 155, max_entry_slippage_points 2.25 -> hard ceiling 157.25.
        # ask 158 is above the ceiling, so the resting limit (157.25) never fills
        # and the trade is skipped on the fill timeout (no chasing into a bad fill).
        executor, tick_store, order_client, _audit = _executor(tmp_path)
        order_client.market_ask = 158.0
        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=158.0, best_ask=158.0, timestamp=_ts()))

        result = executor.execute_signal(_signal())

        assert result.status == "SKIPPED"
        # A resting limit WAS placed (capped at breakout + 2.25), then cancelled.
        assert len(order_client.requests) == 1
        assert order_client.requests[0].order_type == "LIMIT"
        assert order_client.requests[0].price == pytest.approx(157.25)
        rows = _trade_rows(tmp_path)
        assert [row["event_type"] for row in rows] == ["SIGNAL", "ENTRY_PLACED", "ENTRY_SKIPPED"]

    def test_marketable_limit_fills_when_ask_bounces_within_bandwidth(self, tmp_path):
        # #8 regression: priced off a dip ask (154), but the ask bounces to 155.0
        # before the order lands. The OLD code (limit = the dip ask, 154) would miss
        # the fill; the new limit (dip 154 + 1.5 bandwidth = 155.5) clears the
        # bounced ask, so it fills at 155.0.
        executor, tick_store, order_client, _audit = _executor(tmp_path)
        order_client.market_ask = 155.0
        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, timestamp=_ts()))

        result = executor.execute_signal(_signal())

        assert result.status == "OPEN"
        assert result.trade is not None
        assert order_client.requests[0].price == pytest.approx(155.5)   # dip ask 154 + 1.5 bandwidth
        assert result.trade.entry_price == pytest.approx(155.0)         # filled at the bounced ask

    def test_enters_when_favorable_price_is_below_strategy_entry(self, tmp_path):
        executor, tick_store, order_client, _audit = _executor(tmp_path)
        order_client.market_ask = 154.0
        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, timestamp=_ts()))

        result = executor.execute_signal(_signal())

        assert result.status == "OPEN"
        assert result.trade is not None
        assert result.trade.entry_price == pytest.approx(154.0)
        assert result.trade.stop_loss == pytest.approx(145.0)
        assert result.trade.target == pytest.approx(185.0)
        assert [request.order_type for request in order_client.requests] == ["LIMIT", "LIMIT", "SL-M"]
        # limit = min(ask 154 + 1.5, breakout 155 + 2.25) = 155.5; fills at ask 154.
        assert order_client.requests[0].price == pytest.approx(155.5)

        order_rows = _order_rows(tmp_path)
        entry_row = next(row for row in order_rows if row["order_role"] == "ENTRY")
        stop_row = next(row for row in order_rows if row["order_role"] == "STOP")
        assert entry_row["candle_time"] == "2026-06-15T10:00:00+05:30"
        assert entry_row["strategy_entry"] == "155.0"
        assert entry_row["entry_cap"] == "157.5"
        assert entry_row["live_buy_price"] == "154.0"
        assert entry_row["stop_loss"] == "145.0"
        assert entry_row["target_price"] == "185.0"
        assert stop_row["market_protection"] == "2.0"
        assert stop_row["target_order_id"]
        broker_rows = _broker_rows(tmp_path)
        event_types = [row["event_type"] for row in broker_rows]
        assert "ENTRY_ORDER_PLACED" in event_types
        assert "TARGET_ORDER_PLACED" in event_types
        assert "STOP_ORDER_PLACED" in event_types
        assert broker_rows[-1]["orders_count_today"]
        assert broker_rows[-1]["positions_json"]

    def test_software_exit_entry_places_resting_target_but_no_resting_stop(self, tmp_path):
        executor, tick_store, order_client, _audit = _executor(
            tmp_path,
            order_client=FakeLiveOrderClient(),
        )
        executor.live_config = _live_cfg(tmp_path, software_exit_only=True)
        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, timestamp=_ts()))

        result = executor.execute_signal(_signal())

        assert result.status == "OPEN"
        assert [request.order_type for request in order_client.requests] == ["LIMIT", "LIMIT"]
        assert result.target_order is not None
        assert result.stop_order is None
        assert result.trade is not None
        assert result.trade.metadata["target_order_id"]
        assert result.trade.metadata["stop_order_id"] == ""
        assert result.trade.metadata["gtt_stop_trigger_id"]
        gtt = order_client.gtts[result.trade.metadata["gtt_stop_trigger_id"]]
        assert gtt["condition"]["exchange"] == "NFO"
        assert gtt["condition"]["trigger_values"] == [145.0]
        assert gtt["orders"][0]["order_type"] == "MARKET"
        assert "price" not in gtt["orders"][0]
        assert gtt["orders"][0]["product"] == "MIS"
        assert "target submitted" in result.reason
        assert "software stop" in result.reason

    def test_software_exit_target_hit_uses_resting_target_fill(self, tmp_path):
        executor, tick_store, order_client, _audit = _executor(tmp_path)
        executor.live_config = _live_cfg(tmp_path, software_exit_only=True)
        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, timestamp=_ts()))
        entry_result = executor.execute_signal(_signal())
        assert entry_result.trade is not None
        target_order_id = str(entry_result.trade.metadata["target_order_id"])
        gtt_trigger_id = str(entry_result.trade.metadata["gtt_stop_trigger_id"])
        order_client.complete_order(target_order_id, average_price=185.0)

        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=185.0, best_bid=185.0, timestamp=_ts()))
        exit_result = executor.monitor_trade_until_exit(entry_result.trade, timeout_seconds=0.2)

        assert exit_result.status == "CLOSED"
        assert exit_result.reason == "TARGET"
        sell_requests = [request for request in order_client.requests if request.side == Side.SELL]
        assert len(sell_requests) == 1
        assert sell_requests[0].order_type == "LIMIT"
        assert order_client.cancelled_order_ids == []
        assert gtt_trigger_id in order_client.deleted_gtt_ids

    def test_software_target_fallback_deletes_gtt_before_emergency_sell(self, tmp_path):
        executor, tick_store, order_client, _audit = _executor(tmp_path)
        executor.live_config = _live_cfg(tmp_path, software_exit_only=True)
        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, timestamp=_ts()))
        entry_result = executor.execute_signal(_signal())
        assert entry_result.trade is not None
        gtt_trigger_id = str(entry_result.trade.metadata["gtt_stop_trigger_id"])

        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=185.0, best_bid=185.0, timestamp=_ts()))
        exit_result = executor.monitor_trade_until_exit(entry_result.trade, timeout_seconds=0.2)

        assert exit_result.status == "CLOSED"
        assert exit_result.reason == "TARGET"
        assert gtt_trigger_id in order_client.deleted_gtt_ids
        sell_requests = [request for request in order_client.requests if request.side == Side.SELL]
        assert [request.order_type for request in sell_requests] == ["LIMIT", "MARKET"]

    def test_software_exit_stop_buffer_cancels_target_then_places_market_sell(self, tmp_path):
        executor, tick_store, order_client, _audit = _executor(tmp_path)
        executor.live_config = _live_cfg(tmp_path, software_exit_only=True)
        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, timestamp=_ts()))
        entry_result = executor.execute_signal(_signal())
        assert entry_result.trade is not None
        target_order_id = str(entry_result.trade.metadata["target_order_id"])
        gtt_trigger_id = str(entry_result.trade.metadata["gtt_stop_trigger_id"])

        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=146.0, best_bid=146.0, timestamp=_ts()))
        exit_result = executor.monitor_trade_until_exit(entry_result.trade, timeout_seconds=0.2)

        assert exit_result.status == "CLOSED"
        assert exit_result.reason == "STOP_LOSS"
        sell_requests = [request for request in order_client.requests if request.side == Side.SELL]
        assert [request.order_type for request in sell_requests] == ["LIMIT", "MARKET"]
        assert sell_requests[-1].price is None
        assert entry_result.trade.exit_price == pytest.approx(144.0)
        assert target_order_id in order_client.cancelled_order_ids
        assert gtt_trigger_id in order_client.deleted_gtt_ids
        assert any(trigger["status"] == "deleted" for trigger in order_client.gtts.values())

    def test_software_stop_cancels_resting_target_even_when_metadata_lost(self, tmp_path):
        # Regression for the 2026-06-24 live incident: the resting target SELL was never
        # cancelled before the stop SELL, so target(65) + stop(65) > long(65) and Kite
        # rejected the stop as a margin short ("Insufficient funds") in an endless retry
        # loop — the stop never executed. Here we simulate the bookkeeping that let the
        # target slip through (metadata id dropped) and assert the order-book sweep still
        # cancels the resting target so the stop is not a net short.
        executor, tick_store, order_client, _audit = _executor(tmp_path)
        executor.live_config = _live_cfg(tmp_path, software_exit_only=True)
        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, timestamp=_ts()))
        entry_result = executor.execute_signal(_signal())
        assert entry_result.trade is not None
        target_order_id = str(entry_result.trade.metadata["target_order_id"])
        # The metadata path can no longer find the resting target; only the order book can.
        entry_result.trade.metadata["target_order_id"] = ""
        assert order_client.orders[target_order_id].status == "OPEN"

        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=146.0, best_bid=146.0, timestamp=_ts()))
        exit_result = executor.monitor_trade_until_exit(entry_result.trade, timeout_seconds=0.2)

        assert exit_result.status == "CLOSED"
        assert exit_result.reason == "STOP_LOSS"
        assert target_order_id in order_client.cancelled_order_ids
        assert order_client.orders[target_order_id].status == "CANCELLED"

    def test_software_stop_reuses_target_fill_during_cancel(self, tmp_path):
        executor, tick_store, order_client, _audit = _executor(tmp_path, order_client=TargetFillsDuringCancelClient())
        executor.live_config = _live_cfg(tmp_path, software_exit_only=True)
        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, timestamp=_ts()))
        entry_result = executor.execute_signal(_signal())
        assert entry_result.trade is not None

        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=146.0, best_bid=146.0, timestamp=_ts()))
        exit_result = executor.monitor_trade_until_exit(entry_result.trade, timeout_seconds=0.2)

        assert exit_result.status == "CLOSED"
        assert exit_result.reason == "TARGET"
        assert entry_result.trade.exit_price == pytest.approx(185.0)
        assert not any(request.order_type == "MARKET" and request.side == Side.SELL for request in order_client.requests)
        assert any(trigger["status"] == "deleted" for trigger in order_client.gtts.values())

    def test_software_stop_reuses_completed_gtt_stop_fill(self, tmp_path):
        executor, tick_store, order_client, _audit = _executor(tmp_path)
        executor.live_config = _live_cfg(tmp_path, software_exit_only=True)
        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, timestamp=_ts()))
        entry_result = executor.execute_signal(_signal())
        assert entry_result.trade is not None
        trigger_id = str(entry_result.trade.metadata["gtt_stop_trigger_id"])
        order_client.gtts[trigger_id]["status"] = "triggered"
        order_client.gtts[trigger_id]["orders"][0]["result"] = {
            "order_result": {"status": "success", "order_id": "GTT-SELL-1"}
        }
        order_client.orders["GTT-SELL-1"] = OrderSnapshot(
            order_id="GTT-SELL-1",
            status="COMPLETE",
            symbol="NIFTY26JUN25000CE",
            exchange="NFO",
            order_type="LIMIT",
            side=Side.SELL.value,
            quantity=75,
            filled_quantity=75,
            average_price=144.0,
            price=144.0,
        )

        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=146.0, best_bid=146.0, timestamp=_ts()))
        exit_result = executor.monitor_trade_until_exit(entry_result.trade, timeout_seconds=0.2)

        assert exit_result.status == "CLOSED"
        assert exit_result.reason == "STOP_LOSS"
        assert exit_result.exit_order is not None
        assert exit_result.exit_order.order_id == "GTT-SELL-1"
        sell_requests = [request for request in order_client.requests if request.side == Side.SELL]
        assert [request.order_type for request in sell_requests] == ["LIMIT"]

    def test_software_stop_gtt_pending_sell_does_not_place_duplicate_sell(self, tmp_path):
        executor, tick_store, order_client, _audit = _executor(tmp_path)
        executor.live_config = _live_cfg(tmp_path, software_exit_only=True, exit_timeout_seconds=0.01, exit_retry_delay_seconds=0.05)
        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, timestamp=_ts()))
        entry_result = executor.execute_signal(_signal())
        assert entry_result.trade is not None
        trigger_id = str(entry_result.trade.metadata["gtt_stop_trigger_id"])
        order_client.gtts[trigger_id]["status"] = "triggered"
        order_client.gtts[trigger_id]["orders"][0]["result"] = {
            "order_result": {"status": "success", "order_id": "GTT-SELL-OPEN"}
        }
        order_client.orders["GTT-SELL-OPEN"] = OrderSnapshot(
            order_id="GTT-SELL-OPEN",
            status="OPEN",
            symbol="NIFTY26JUN25000CE",
            exchange="NFO",
            order_type="LIMIT",
            side=Side.SELL.value,
            quantity=75,
            pending_quantity=75,
            price=144.0,
        )

        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=146.0, best_bid=146.0, timestamp=_ts()))
        exit_result = executor.monitor_trade_until_exit(entry_result.trade, timeout_seconds=0.02)

        assert exit_result.status == "EXIT_PENDING"
        assert exit_result.exit_order is not None
        assert exit_result.exit_order.order_id == "GTT-SELL-OPEN"
        sell_requests = [request for request in order_client.requests if request.side == Side.SELL]
        assert [request.order_type for request in sell_requests] == ["LIMIT"]

    def test_software_exit_reuses_persisted_entry_target_and_gtt(self, tmp_path):
        state_path = tmp_path / "order_state.json"
        tick_store = LatestTickStore()
        order_client = FakeLiveOrderClient()
        audit = LiveCsvAuditLogger(tmp_path, trading_day=date(2026, 6, 15), async_write=False)
        executor = LiveSignalExecutor(
            _strategy_cfg(),
            _live_cfg(tmp_path, software_exit_only=True),
            tick_store,
            order_client,
            audit,
            session_id="TESTSESSION",
            now=lambda: _ts("10:00"),
            state_path=state_path,
        )
        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, timestamp=_ts()))

        first = executor.execute_signal(_signal())
        assert first.trade is not None
        first_request_count = len(order_client.requests)
        first_gtt_count = len(order_client.gtts)
        executor.active_trade = None

        second = executor.execute_signal(_signal())

        assert second.status == "OPEN"
        assert second.trade is not None
        assert second.trade.trade_id == first.trade.trade_id
        assert len(order_client.requests) == first_request_count
        assert len(order_client.gtts) == first_gtt_count

    def test_existing_broker_position_blocks_duplicate_entry(self, tmp_path):
        executor, tick_store, order_client, _audit = _executor(tmp_path, order_client=ExistingPositionClient())
        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, timestamp=_ts()))

        result = executor.execute_signal(_signal())

        assert result.status == "SKIPPED"
        assert "Broker position already exists" in result.reason
        assert order_client.requests == []

    def test_software_oco_pending_exit_is_cancelled_before_retry(self, tmp_path):
        executor, tick_store, order_client, _audit = _executor(tmp_path, order_client=MarketExitStaysOpenClient())
        executor.live_config = _live_cfg(tmp_path, software_exit_only=True, exit_timeout_seconds=0.01, exit_retry_delay_seconds=0.05)
        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, timestamp=_ts()))
        entry_result = executor.execute_signal(_signal())
        assert entry_result.trade is not None
        target_order_id = str(entry_result.trade.metadata["target_order_id"])

        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=146.0, best_bid=146.0, timestamp=_ts()))
        exit_result = executor.monitor_trade_until_exit(entry_result.trade, timeout_seconds=0.02)

        assert exit_result.status == "EXIT_PENDING"
        sell_requests = [request for request in order_client.requests if request.side == Side.SELL]
        assert [request.order_type for request in sell_requests] == ["LIMIT", "MARKET"]
        assert sell_requests[-1].price is None
        assert target_order_id in order_client.cancelled_order_ids
        assert str(exit_result.exit_order.order_id) in order_client.cancelled_order_ids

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
        broker_rows = _broker_rows(tmp_path)
        assert broker_rows[-1]["event_type"] == "ENTRY_ORDER_PLACEMENT_FAILED"
        assert broker_rows[-1]["severity"] == "ERROR"
        assert broker_rows[-1]["symbol"] == "NIFTY26JUN25000CE"
        assert "Kite entry placement failed" in broker_rows[-1]["status_message"]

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
        stop_rows = [row for row in order_rows if row["order_role"] == "STOP"]
        assert stop_rows[-1]["status"] == "ERROR"
        failure_rows = _failure_rows(tmp_path)
        assert failure_rows[-1]["component"] == "ORDER_MANAGER"
        assert failure_rows[-1]["reason"] == "STOP order placement failed"

    def test_partial_entry_fill_opens_trade_for_filled_quantity(self, tmp_path):
        executor, tick_store, order_client, _audit = _executor(tmp_path, order_client=PartiallyFilledEntryOrderClient())
        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, timestamp=_ts()))

        result = executor.execute_signal(_signal())

        assert result.status == "OPEN"
        assert result.trade is not None
        assert result.entry_order is not None
        assert result.entry_order.status == "CANCELLED"
        assert result.entry_order.filled_quantity == 25
        assert result.trade.quantity == 25
        assert executor.active_trade is result.trade
        assert order_client.requests[0].quantity == 75
        assert order_client.requests[1].quantity == 25
        assert order_client.requests[2].quantity == 25
        assert str(result.entry_order.order_id) in order_client.cancelled_order_ids
        rows = _trade_rows(tmp_path)
        assert rows[-1]["event_type"] == "ENTRY_FILLED"
        assert rows[-1]["quantity"] == "25"
        assert rows[-1]["filled_quantity"] == "25"
        assert "partially filled" in rows[-1]["reason"]

    def test_partial_entry_fill_survives_sparse_cancel_snapshot(self, tmp_path):
        executor, tick_store, order_client, _audit = _executor(tmp_path, order_client=SparseCancelPartialEntryOrderClient())
        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, timestamp=_ts()))

        result = executor.execute_signal(_signal())

        assert result.status == "OPEN"
        assert result.trade is not None
        assert result.entry_order is not None
        assert result.entry_order.status == "CANCELLED"
        assert result.entry_order.filled_quantity == 25
        assert result.trade.quantity == 25
        assert order_client.requests[1].quantity == 25
        assert order_client.requests[2].quantity == 25

    def test_enters_when_price_returns_into_range_during_wait(self, tmp_path):
        executor, tick_store, _order_client, _audit = _executor(tmp_path)
        signal = _signal()
        result_holder = {}

        # cap = 157.5; first tick is above cap, then price returns into range
        tick_store.update(MarketTick(12345, signal.symbol, last_price=158.0, best_ask=158.0, timestamp=_ts()))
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
        emergency_request = next(request for request in order_client.requests if request.order_type == "MARKET" and request.side == Side.SELL)
        assert emergency_request.market_protection == pytest.approx(2.0)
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
            now=lambda: _ts("10:00"),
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

    def test_entry_within_breakout_plus_max_slippage_fills(self, tmp_path):
        # New pricing: hard ceiling = breakout 155 + max_entry_slippage_points 2.25
        # = 157.25. ask 156.8 is inside the ceiling, so it enters and fills at the ask.
        executor, tick_store, order_client, _audit = _executor(tmp_path)
        order_client.market_ask = 156.8
        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=156.8, best_ask=156.8, timestamp=_ts()))

        result = executor.execute_signal(_signal())

        assert result.status == "OPEN"
        assert result.trade is not None
        assert result.trade.entry_price == pytest.approx(156.8)
        # limit = min(156.8 + 1.5, 155 + 2.25) = 157.25 — the hard ceiling binds.
        assert order_client.requests[0].price == pytest.approx(157.25)

    def test_order_prices_are_rounded_to_valid_ticks(self, tmp_path):
        tick_store = LatestTickStore()
        order_client = FakeLiveOrderClient()
        audit = LiveCsvAuditLogger(tmp_path, trading_day=date(2026, 6, 15), async_write=False)
        executor = LiveSignalExecutor(
            _strategy_cfg(),
            _live_cfg(tmp_path, entry_bandwidth_points=1.53),
            tick_store,
            order_client,
            audit,
            session_id="TESTSESSION",
            now=lambda: _ts("10:00"),
            tick_size=0.05,
        )
        order_client.market_ask = 154.00
        signal = Signal(
            timestamp=_ts(),
            symbol="NIFTY26JUN25000CE",
            side=Side.BUY,
            signal_type=SignalType.ENTRY,
            reason="tick rounding",
            entry_price=155.0,
            stop_loss=145.07,   # off-grid
            target=185.13,      # off-grid
            metadata={"setup_low": 145.07, "pullback_high": 154.0},
        )
        tick_store.update(MarketTick(12345, signal.symbol, last_price=154.00, best_ask=154.00, timestamp=_ts()))

        result = executor.execute_signal(signal)

        assert result.status == "OPEN"
        assert result.trade is not None
        # Exit levels rounded to nearest tick (used by resting orders, monitor, and PnL).
        assert result.trade.stop_loss == pytest.approx(145.05)
        assert result.trade.target == pytest.approx(185.15)

        entry_req = order_client.requests[0]
        target_req = next(r for r in order_client.requests if r.order_type == "LIMIT" and r.side == Side.SELL)
        stop_req = next(r for r in order_client.requests if r.order_type == "SL-M")
        # Entry BUY limit = min(154 + 1.53, 155 + 2.25) = 155.53, rounded DOWN to a
        # valid tick (155.53 -> 155.50); never above the raw price.
        assert entry_req.order_type == "LIMIT" and entry_req.side == Side.BUY
        assert entry_req.price == pytest.approx(155.50)
        assert target_req.price == pytest.approx(185.15)
        assert stop_req.trigger_price == pytest.approx(145.05)
        assert stop_req.market_protection == pytest.approx(2.0)
        for value in (entry_req.price, target_req.price, stop_req.trigger_price):
            assert abs((value / 0.05) - round(value / 0.05)) < 1e-9

    def test_force_exit_squares_off_open_trade_at_cutoff(self, tmp_path):
        executor, tick_store, order_client, _audit = _executor(tmp_path, now=_ts("15:15"))
        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, best_bid=154.0, timestamp=_ts("15:15")))
        entry_result = executor.execute_signal(_signal())
        assert entry_result.trade is not None
        assert entry_result.trade.is_open is True

        exit_result = executor.monitor_trade_until_exit(entry_result.trade, timeout_seconds=0.5)

        assert exit_result.status == "CLOSED"
        assert exit_result.reason == "FORCE_EXIT"
        assert entry_result.trade.is_open is False
        assert entry_result.trade.exit_reason is not None and entry_result.trade.exit_reason.value == "FORCE_EXIT"
        assert executor.active_trade is None
        # Resting target and stop were cancelled before the market square-off.
        assert str(entry_result.trade.metadata["target_order_id"]) in order_client.cancelled_order_ids
        assert str(entry_result.trade.metadata["stop_order_id"]) in order_client.cancelled_order_ids
        force_exit_request = next(request for request in order_client.requests if request.order_type == "MARKET" and request.side == Side.SELL)
        assert force_exit_request.market_protection == pytest.approx(2.0)
        rows = _trade_rows(tmp_path)
        assert rows[-1]["event_type"] == "FORCE_EXIT"
        order_rows = _order_rows(tmp_path)
        force_exit_row = next(row for row in order_rows if row["order_role"] == "FORCE_EXIT")
        assert force_exit_row["market_protection"] == "2.0"

    def test_force_exit_retry_reuses_pending_square_off_order(self, tmp_path):
        executor, tick_store, order_client, _audit = _executor(tmp_path, now=_ts("15:15"), order_client=MarketExitStaysOpenClient())
        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, best_bid=154.0, timestamp=_ts("15:15")))
        entry_result = executor.execute_signal(_signal())
        assert entry_result.trade is not None

        first = executor.monitor_trade_until_exit(entry_result.trade, timeout_seconds=0.2)
        second = executor.monitor_trade_until_exit(entry_result.trade, timeout_seconds=0.2)

        assert first.status == "EXIT_PENDING"
        assert second.status == "EXIT_PENDING"
        force_exit_requests = [request for request in order_client.requests if request.order_type == "MARKET" and request.side == Side.SELL]
        assert len(force_exit_requests) == 1
        assert first.exit_order is not None and second.exit_order is not None
        assert first.exit_order.order_id == second.exit_order.order_id

    def test_force_exit_uses_protective_fill_and_avoids_double_sell(self, tmp_path):
        executor, tick_store, order_client, _audit = _executor(tmp_path, now=_ts("15:15"))
        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, best_bid=154.0, timestamp=_ts("15:15")))
        entry_result = executor.execute_signal(_signal())
        assert entry_result.trade is not None
        # A protective order already filled exactly at the cutoff.
        order_client.complete_order(str(entry_result.trade.metadata["target_order_id"]), average_price=185.0)

        exit_result = executor.monitor_trade_until_exit(entry_result.trade, timeout_seconds=0.5)

        assert exit_result.status == "CLOSED"
        assert exit_result.reason == "TARGET"
        assert entry_result.trade.exit_price == pytest.approx(185.0)
        # No emergency market square-off was placed because the position was already flat.
        assert not any(request.order_type == "MARKET" and request.side == Side.SELL for request in order_client.requests)

    def test_resting_exit_fill_during_cancel_is_not_double_sold(self, tmp_path):
        executor, tick_store, order_client, _audit = _executor(tmp_path, order_client=StopFillsDuringCancelClient())
        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, timestamp=_ts()))
        entry_result = executor.execute_signal(_signal())
        assert entry_result.trade is not None

        # Stop SL-M stays TRIGGER PENDING; price hits the stop and the resting order
        # fills at the broker just as the monitor tries to cancel it.
        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=145.0, best_bid=145.0, timestamp=_ts()))
        exit_result = executor.monitor_trade_until_exit(entry_result.trade, timeout_seconds=0.5)

        assert exit_result.status == "CLOSED"
        assert exit_result.reason == "STOP_LOSS"
        assert entry_result.trade.exit_price == pytest.approx(145.0)
        # The resting fill was reused — no duplicate emergency market sell was sent.
        assert not any(request.order_type == "MARKET" and request.side == Side.SELL for request in order_client.requests)
        failures = _failure_rows(tmp_path)
        assert any("possible double sell" in row["reason"] for row in failures)

    def test_exit_fill_when_cancel_raises_is_not_double_sold(self, tmp_path):
        executor, tick_store, order_client, _audit = _executor(tmp_path, order_client=StopCancelRaisesAfterFillClient())
        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, timestamp=_ts()))
        entry_result = executor.execute_signal(_signal())
        assert entry_result.trade is not None

        # Stop SL-M stays TRIGGER PENDING; price hits the stop and the resting order
        # fills at the broker, so the cancel attempt is rejected (raises). The executor
        # must re-check, recognise the fill, and NOT send a second market sell.
        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=145.0, best_bid=145.0, timestamp=_ts()))
        exit_result = executor.monitor_trade_until_exit(entry_result.trade, timeout_seconds=0.5)

        assert exit_result.status == "CLOSED"
        assert exit_result.reason == "STOP_LOSS"
        assert entry_result.trade.exit_price == pytest.approx(145.0)
        assert executor.active_trade is None
        # No duplicate emergency market sell despite the cancel raising.
        assert not any(request.order_type == "MARKET" and request.side == Side.SELL for request in order_client.requests)
        failures = _failure_rows(tmp_path)
        assert any("possible double sell" in row["reason"] for row in failures)

    def test_entry_fill_during_timeout_cancel_is_adopted_not_leaked(self, tmp_path):
        executor, tick_store, order_client, _audit = _executor(tmp_path, order_client=EntryFillsDuringTimeoutCancelClient())
        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, timestamp=_ts()))

        # BUY stays OPEN through the entry timeout, then fills at the broker as we cancel it.
        result = executor.execute_signal(_signal())

        # The raced fill must be adopted as an open trade — never returned SKIPPED with a
        # naked, unmonitored long sitting at the broker.
        assert result.status == "OPEN"
        assert result.trade is not None
        assert result.trade.quantity == 75
        assert executor.active_trade is not None
        assert str(result.trade.metadata["entry_order_id"]) in order_client.cancelled_order_ids
        # Protective target + stop were placed against the adopted fill.
        assert any(r.order_type == "LIMIT" and r.side == Side.SELL for r in order_client.requests)
        assert any(r.order_type == "SL-M" for r in order_client.requests)

    def test_entry_fill_when_timeout_cancel_raises_is_adopted(self, tmp_path):
        executor, tick_store, order_client, _audit = _executor(tmp_path, order_client=EntryCancelRaisesAfterFillClient())
        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, timestamp=_ts()))

        # The fill makes the cancel call itself raise; a status re-check must surface it.
        result = executor.execute_signal(_signal())

        assert result.status == "OPEN"
        assert result.trade is not None
        assert executor.active_trade is not None
        assert any(r.order_type == "LIMIT" and r.side == Side.SELL for r in order_client.requests)
        failures = _failure_rows(tmp_path)
        assert any("Entry order timeout cancellation failed" in row["reason"] for row in failures)

    def test_force_exit_retries_after_rejection_then_squares_off(self, tmp_path):
        order_client = ForceExitRejectsThenFillsClient()
        tick_store = LatestTickStore()
        audit = LiveCsvAuditLogger(tmp_path, trading_day=date(2026, 6, 15), async_write=False)
        executor = LiveSignalExecutor(
            _strategy_cfg(),
            _live_cfg(tmp_path, force_exit_max_attempts=3, exit_retry_delay_seconds=0.05),
            tick_store,
            order_client,
            audit,
            session_id="TESTSESSION",
            now=lambda: _ts("15:15"),
        )
        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, best_bid=154.0, timestamp=_ts("15:15")))
        entry_result = executor.execute_signal(_signal())
        assert entry_result.trade is not None

        exit_result = executor.monitor_trade_until_exit(entry_result.trade, timeout_seconds=0.5)

        assert exit_result.status == "CLOSED"
        assert exit_result.reason == "FORCE_EXIT"
        assert executor.active_trade is None
        # First square-off rejected, the retry filled — exactly two market sells attempted.
        force_exit_requests = [r for r in order_client.requests if r.order_type == "MARKET" and r.side == Side.SELL]
        assert len(force_exit_requests) == 2
        trade_rows = _trade_rows(tmp_path)
        assert any(row["event_type"] == "FORCE_EXIT_RETRY" for row in trade_rows)
        assert trade_rows[-1]["event_type"] == "FORCE_EXIT"

    def test_force_exit_surfaces_pending_after_exhausting_retries(self, tmp_path):
        order_client = ForceExitAlwaysRejectsClient()
        tick_store = LatestTickStore()
        audit = LiveCsvAuditLogger(tmp_path, trading_day=date(2026, 6, 15), async_write=False)
        executor = LiveSignalExecutor(
            _strategy_cfg(),
            _live_cfg(tmp_path, force_exit_max_attempts=3, exit_retry_delay_seconds=0.05),
            tick_store,
            order_client,
            audit,
            session_id="TESTSESSION",
            now=lambda: _ts("15:15"),
        )
        tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, best_bid=154.0, timestamp=_ts("15:15")))
        entry_result = executor.execute_signal(_signal())
        assert entry_result.trade is not None

        exit_result = executor.monitor_trade_until_exit(entry_result.trade, timeout_seconds=0.5)

        assert exit_result.status == "EXIT_PENDING"
        force_exit_requests = [r for r in order_client.requests if r.order_type == "MARKET" and r.side == Side.SELL]
        assert len(force_exit_requests) == 3
        failures = _failure_rows(tmp_path)
        assert any(row["component"] == "FORCE_EXIT" and "3 attempt" in row["reason"] for row in failures)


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

    def test_kite_gtt_methods_call_broker_api(self):
        class FakeKiteGtt:
            def __init__(self):
                self.placed_gtts = []
                self.deleted_gtts = []

            def place_gtt(self, **kwargs):
                self.placed_gtts.append(kwargs)
                return {"trigger_id": "G123"}

            def delete_gtt(self, trigger_id):
                self.deleted_gtts.append(trigger_id)
                return {"trigger_id": trigger_id}

            def get_gtt(self, trigger_id):
                return {"id": trigger_id, "status": "active"}

        kite = FakeKiteGtt()
        client = KiteOrderClient(kite=kite, mode=TradingMode.LIVE, enable_live_trading=True)
        orders = [
            {
                "exchange": "NFO",
                "tradingsymbol": "NIFTY26JUN25000CE",
                "transaction_type": "SELL",
                "quantity": 75,
                "order_type": "LIMIT",
                "product": "MIS",
                "price": 144.0,
            }
        ]

        trigger_id = client.place_gtt("single", "NIFTY26JUN25000CE", "NFO", [145.0], 154.0, orders)
        deleted = client.delete_gtt(trigger_id)

        assert trigger_id == "G123"
        assert kite.placed_gtts[-1]["exchange"] == "NFO"
        assert kite.placed_gtts[-1]["trigger_values"] == [145.0]
        assert kite.placed_gtts[-1]["orders"] == orders
        assert deleted["trigger_id"] == "G123"
        assert kite.deleted_gtts == ["G123"]

def test_software_stop_escalates_to_market_after_unfilled_limit_retries(tmp_path):
    """A software stop-limit that can't fill (gap-down) escalates to a MARKET sell
    after `stop_limit_retries_before_market` retries, instead of resting unfilled
    at the fixed stop+buffer price until the 15:15 force-exit."""
    tick_store = LatestTickStore()
    order_client = FakeLiveOrderClient()
    audit = LiveCsvAuditLogger(tmp_path, trading_day=date(2026, 6, 15), async_write=False)
    live_cfg = _live_cfg(tmp_path, software_exit_only=True, stop_limit_retries_before_market=2)
    executor = LiveSignalExecutor(
        _strategy_cfg(), live_cfg, tick_store, order_client, audit,
        session_id="TESTSESSION", now=lambda: _ts("10:00"),
    )
    tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, timestamp=_ts()))
    trade = executor.execute_signal(_signal()).trade
    assert trade is not None

    from src.core.enums import ExitReason
    # Fewer retries than the threshold -> still a LIMIT exit.
    trade.metadata["stop_limit_attempts"] = 0
    assert executor._stop_exit_should_escalate_to_market(trade, ExitReason.STOP_LOSS) is False
    trade.metadata["stop_limit_attempts"] = 1
    assert executor._stop_exit_should_escalate_to_market(trade, ExitReason.STOP_LOSS) is False
    # At/after the threshold -> escalate to MARKET.
    trade.metadata["stop_limit_attempts"] = 2
    assert executor._stop_exit_should_escalate_to_market(trade, ExitReason.STOP_LOSS) is True
    # Target never escalates via this path.
    assert executor._stop_exit_should_escalate_to_market(trade, ExitReason.TARGET) is False


def test_stop_loss_market_exit_escalates_immediately_when_retries_zero(tmp_path):
    """`stop_limit_retries_before_market=0` (the 'Stop-loss MARKET exit' UI toggle)
    escalates to a protected MARKET sell on the very first stop attempt, so a fast
    gap-down exits at market instead of resting an unfillable limit."""
    tick_store = LatestTickStore()
    order_client = FakeLiveOrderClient()
    audit = LiveCsvAuditLogger(tmp_path, trading_day=date(2026, 6, 15), async_write=False)
    live_cfg = _live_cfg(tmp_path, software_exit_only=True, stop_limit_retries_before_market=0)
    executor = LiveSignalExecutor(
        _strategy_cfg(), live_cfg, tick_store, order_client, audit,
        session_id="TESTSESSION", now=lambda: _ts("10:00"),
    )
    tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, timestamp=_ts()))
    trade = executor.execute_signal(_signal()).trade
    assert trade is not None

    from src.core.enums import ExitReason
    trade.metadata["stop_limit_attempts"] = 0
    assert executor._stop_exit_should_escalate_to_market(trade, ExitReason.STOP_LOSS) is True


def test_opposite_cancel_persists_terminal_status_to_state_file(tmp_path):
    """A resting target cancelled during a stop exit is marked CANCELLED in the
    persisted order_state, not left at its stale placement status."""
    executor, tick_store, order_client, _audit = _executor(tmp_path)
    tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, timestamp=_ts()))
    trade = executor.execute_signal(_signal()).trade
    assert trade is not None
    target_id = trade.metadata["target_order_id"]
    target_key = executor._trade_state_key(trade, "TARGET")
    assert executor._state.get(target_key)["status"] != "CANCELLED"

    from src.core.enums import ExitReason
    executor._cancel_opposite_exit_order(trade, ExitReason.STOP_LOSS, 12345)

    assert target_id in order_client.cancelled_order_ids
    assert executor._state.get(target_key)["status"] == "CANCELLED"


def test_opposite_cancel_skips_already_terminal_order_without_false_failure(tmp_path):
    """When the target was already cancelled earlier in the stop flow, the post-fill
    opposite-cancel must NOT re-cancel it (Kite rejects that and logs a false ERROR).
    It records the terminal status instead and logs no failure."""
    executor, tick_store, order_client, _audit = _executor(tmp_path)
    tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, timestamp=_ts()))
    trade = executor.execute_signal(_signal()).trade
    assert trade is not None
    target_id = trade.metadata["target_order_id"]
    target_key = executor._trade_state_key(trade, "TARGET")

    # Target already cancelled at the broker (mirrors the cancel earlier in the stop flow).
    order_client.cancel_order(target_id)
    order_client.cancelled_order_ids.clear()

    from src.core.enums import ExitReason
    executor._cancel_opposite_exit_order(trade, ExitReason.STOP_LOSS, 12345)

    assert target_id not in order_client.cancelled_order_ids        # no redundant cancel attempted
    assert executor._state.get(target_key)["status"] == "CANCELLED"  # state still reconciled
    failure_path = tmp_path / "2026-06-15" / "failure_audit_2026-06-15.csv"
    assert not failure_path.exists() or _failure_rows(tmp_path) == []


def test_entry_reprices_to_ceiling_and_fills_via_modify(tmp_path):
    """Stage-1 tight limit doesn't fill (ask bounced above it) but the ask is still
    within breakout + 2.25; the entry is MODIFIED up to the ceiling and fills there,
    instead of being skipped."""
    executor, tick_store, order_client, _audit = _executor(tmp_path)
    # Ask seen for limit calc / reprice check = 154 -> stage-1 limit = min(155.5, 157.25) = 155.5.
    tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, timestamp=_ts()))
    # Actual fill ask = 156: stage-1 (155.5) can't fill, but the ceiling (157.25) can.
    order_client.market_ask = 156.0

    result = executor.execute_signal(_signal())

    assert result.status == "OPEN"
    assert result.trade is not None
    assert result.trade.entry_price == pytest.approx(156.0)        # filled at the bounced ask
    # It MODIFIED (not cancelled+replaced) the single entry order to the ceiling.
    assert len(order_client.modified_orders) == 1
    assert order_client.modified_orders[0][1] == pytest.approx(157.25)  # breakout 155 + 2.25
    buy_orders = [r for r in order_client.requests if r.side == Side.BUY]
    assert len(buy_orders) == 1                                    # only one entry order placed


# --------------------------------------------------------------------------- #
# Dual-target (scale-out) live execution
#
# Reference signal: entry 155, stop 145 (risk 10), target 185, R/2 = 170.
# Dual-target takes two lots (75 each → 150), rests T1 @ 170 and T2 @ 185, and
# books the first lot as a partial. Break-even can move the runner stop after T1 books.
# --------------------------------------------------------------------------- #
def _dual_executor(tmp_path, now=None, **strategy_kwargs):
    executor, tick_store, order_client, audit = _executor(tmp_path, now=now)
    executor.strategy_config = _strategy_cfg(dual_target=True, **strategy_kwargs)
    executor.live_config = _live_cfg(tmp_path, software_exit_only=True)
    return executor, tick_store, order_client, audit


def test_dual_target_entry_doubles_qty_and_rests_two_targets(tmp_path):
    executor, tick_store, order_client, _audit = _dual_executor(tmp_path)
    tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, timestamp=_ts()))

    result = executor.execute_signal(_signal())

    assert result.status == "OPEN"
    assert result.trade is not None
    assert result.trade.quantity == 150                         # two lots of 75
    sells = [r for r in order_client.requests if r.side == Side.SELL]
    assert [r.order_type for r in sells] == ["LIMIT", "LIMIT"]  # T1 and T2 rest simultaneously
    assert sells[0].quantity == 75 and sells[0].price == pytest.approx(170.0)  # T1 at R/2
    assert sells[1].quantity == 75 and sells[1].price == pytest.approx(185.0)  # T2 at full target
    assert result.trade.metadata["target1_order_id"]
    assert result.trade.metadata["target2_order_id"]
    # The "final" target id points at T2 so the existing monitor treats T2 as the target.
    assert result.trade.metadata["target_order_id"] == result.trade.metadata["target2_order_id"]
    # GTT stop backup covers both lots at entry.
    gtt = order_client.gtts[result.trade.metadata["gtt_stop_trigger_id"]]
    assert gtt["orders"][0]["quantity"] == 150
    assert gtt["orders"][0]["order_type"] == "MARKET"
    assert "price" not in gtt["orders"][0]


def test_dual_target_risk_cap_takes_single_lot_when_risk_exceeds(tmp_path):
    # Signal risk = entry 155 - stop 145 = 10 points; cap at 5 => too wide => single lot.
    executor, tick_store, order_client, _audit = _dual_executor(
        tmp_path,
        dual_target_risk_cap_enabled=True,
        dual_target_max_risk_points=5.0,
    )
    tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, timestamp=_ts()))

    result = executor.execute_signal(_signal())

    assert result.status == "OPEN"
    assert result.trade is not None
    assert result.trade.quantity == 75                          # one lot, not doubled
    # Exactly one resting sell (the single full target), so buy qty == rested sell qty.
    sells = [r for r in order_client.requests if r.side == Side.SELL]
    assert [r.order_type for r in sells] == ["LIMIT"]
    assert sells[0].quantity == 75 and sells[0].price == pytest.approx(185.0)
    # No scale-out machinery is armed.
    assert int(result.trade.metadata.get("scale_out_qty", 0)) == 0
    assert not result.trade.metadata.get("target1_order_id")
    assert not result.trade.metadata.get("target2_order_id")
    gtt = order_client.gtts[result.trade.metadata["gtt_stop_trigger_id"]]
    assert gtt["orders"][0]["quantity"] == 75


def test_dual_target_risk_cap_keeps_dual_when_risk_within(tmp_path):
    # Same 10-point risk, but threshold 20 (>= risk) leaves dual-target intact.
    executor, tick_store, order_client, _audit = _dual_executor(
        tmp_path,
        dual_target_risk_cap_enabled=True,
        dual_target_max_risk_points=20.0,
    )
    tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, timestamp=_ts()))

    result = executor.execute_signal(_signal())

    assert result.trade.quantity == 150
    sells = [r for r in order_client.requests if r.side == Side.SELL]
    assert [r.order_type for r in sells] == ["LIMIT", "LIMIT"]
    assert int(result.trade.metadata["scale_out_qty"]) == 75


def test_dual_target_books_partial_and_reduces_gtt_to_one_lot(tmp_path):
    executor, tick_store, order_client, _audit = _dual_executor(tmp_path)
    tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, timestamp=_ts()))
    entry = executor.execute_signal(_signal())
    trade = entry.trade
    first_gtt = str(trade.metadata["gtt_stop_trigger_id"])
    # The resting T1 limit fills at R/2; price tags 170 but not the full target.
    order_client.complete_order(str(trade.metadata["target1_order_id"]), average_price=170.0)
    tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=170.0, best_bid=170.0, timestamp=_ts()))

    result = executor.monitor_trade_until_exit(trade, timeout_seconds=0.1)

    # The runner lot is still open — the monitor timed out, it did not close the trade.
    assert result.status == "TIMEOUT"
    assert trade.is_open
    assert trade.metadata["scale_out_done"] is True
    assert trade.metadata["partial_exit_price"] == pytest.approx(170.0)
    assert trade.metadata["partial_pnl"] == pytest.approx((170.0 - trade.entry_price) * 75)
    assert executor._open_quantity(trade) == 75
    assert trade.stop_loss == pytest.approx(145.0)
    assert trade.metadata.get("breakeven_applied") is not True
    # The two-lot GTT was modified in place (same trigger id, no delete/re-place) to one lot.
    assert first_gtt in order_client.modified_gtt_ids
    assert first_gtt not in order_client.deleted_gtt_ids
    assert str(trade.metadata["gtt_stop_trigger_id"]) == first_gtt
    gtt = order_client.gtts[first_gtt]
    assert gtt["orders"][0]["quantity"] == 75
    assert gtt["orders"][0]["order_type"] == "MARKET"
    assert "price" not in gtt["orders"][0]
    assert gtt["condition"]["trigger_values"] == [trade.stop_loss]  # stop level preserved, only qty changed


def test_dual_target_breakeven_moves_runner_stop_after_partial(tmp_path):
    executor, tick_store, order_client, _audit = _dual_executor(
        tmp_path,
        dual_target_breakeven=True,
        breakeven_buffer_r=0.5,
    )
    tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, timestamp=_ts()))
    entry = executor.execute_signal(_signal())
    trade = entry.trade
    original_stop = trade.stop_loss
    expected_stop = round_to_tick(trade.entry_price + 0.5 * (trade.entry_price - original_stop), executor.tick_size, "nearest")
    order_client.complete_order(str(trade.metadata["target1_order_id"]), average_price=170.0)

    booked = executor._book_live_partial(
        trade,
        12345,
        MarketTick(12345, "NIFTY26JUN25000CE", last_price=170.0, best_bid=170.0, timestamp=_ts()),
    )

    assert booked is True
    assert trade.stop_loss == pytest.approx(expected_stop)
    assert trade.metadata["breakeven_applied"] is True
    assert trade.metadata["breakeven_stop"] == pytest.approx(expected_stop)
    assert trade.metadata["original_stop_loss"] == pytest.approx(original_stop)


def test_dual_target_breakeven_clamps_runner_stop_to_t1(tmp_path):
    executor, tick_store, order_client, _audit = _dual_executor(
        tmp_path,
        dual_target_breakeven=True,
        breakeven_buffer_r=10.0,
    )
    tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, timestamp=_ts()))
    entry = executor.execute_signal(_signal())
    trade = entry.trade
    order_client.complete_order(str(trade.metadata["target1_order_id"]), average_price=170.0)

    executor._book_live_partial(
        trade,
        12345,
        MarketTick(12345, "NIFTY26JUN25000CE", last_price=170.0, best_bid=170.0, timestamp=_ts()),
    )

    assert trade.stop_loss == pytest.approx(float(trade.metadata["scale_out_target"]))


def test_dual_target_breakeven_reduces_gtt_and_moves_trigger_in_one_modify(tmp_path):
    executor, tick_store, order_client, _audit = _dual_executor(
        tmp_path,
        dual_target_breakeven=True,
        breakeven_buffer_r=0.5,
    )
    tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, timestamp=_ts()))
    entry = executor.execute_signal(_signal())
    trade = entry.trade
    first_gtt = str(trade.metadata["gtt_stop_trigger_id"])
    order_client.complete_order(str(trade.metadata["target1_order_id"]), average_price=170.0)

    executor._book_live_partial(
        trade,
        12345,
        MarketTick(12345, "NIFTY26JUN25000CE", last_price=170.0, best_bid=170.0, timestamp=_ts()),
    )

    assert order_client.modified_gtt_ids == [first_gtt]
    assert first_gtt not in order_client.deleted_gtt_ids
    gtt = order_client.gtts[first_gtt]
    assert gtt["condition"]["trigger_values"] == [trade.stop_loss]
    assert gtt["orders"][0]["quantity"] == 75
    assert gtt["orders"][0]["order_type"] == "MARKET"
    assert "price" not in gtt["orders"][0]


def test_dual_target_breakeven_off_leaves_runner_stop_unchanged(tmp_path):
    executor, tick_store, order_client, _audit = _dual_executor(tmp_path, dual_target_breakeven=False, breakeven_buffer_r=0.5)
    tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, timestamp=_ts()))
    entry = executor.execute_signal(_signal())
    trade = entry.trade
    original_stop = trade.stop_loss
    order_client.complete_order(str(trade.metadata["target1_order_id"]), average_price=170.0)

    executor._book_live_partial(
        trade,
        12345,
        MarketTick(12345, "NIFTY26JUN25000CE", last_price=170.0, best_bid=170.0, timestamp=_ts()),
    )

    assert trade.stop_loss == pytest.approx(original_stop)
    assert trade.metadata.get("breakeven_applied") is not True


def test_sell_side_breakeven_moves_stop_down_from_entry(tmp_path):
    executor, _tick_store, _order_client, _audit = _executor(tmp_path)
    trade = Trade(
        symbol="TEST",
        side=Side.SELL,
        entry_price=100.0,
        quantity=2,
        stop_loss=110.0,
        target=70.0,
        status=TradeStatus.OPEN,
        metadata={
            "scale_out_target": 85.0,
            "scale_out_qty": 1,
            "scale_out_done": True,
            "breakeven_on_partial": True,
            "breakeven_buffer_r": 0.25,
        },
    )

    executor._apply_breakeven_after_partial(
        trade,
        12345,
        MarketTick(12345, "TEST", last_price=85.0, best_bid=85.0, timestamp=_ts()),
    )

    assert trade.stop_loss == pytest.approx(97.5)
    assert trade.metadata["original_stop_loss"] == pytest.approx(110.0)
    assert trade.metadata["breakeven_applied"] is True


def test_dual_target_gap_through_both_books_partial_then_closes_runner(tmp_path):
    executor, tick_store, order_client, _audit = _dual_executor(tmp_path)
    tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, timestamp=_ts()))
    entry = executor.execute_signal(_signal())
    trade = entry.trade
    entry_price = trade.entry_price
    # A single tick gaps above the full target: both resting limits fill.
    order_client.complete_order(str(trade.metadata["target1_order_id"]), average_price=170.0)
    order_client.complete_order(str(trade.metadata["target2_order_id"]), average_price=185.0)
    tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=185.0, best_bid=185.0, timestamp=_ts()))

    result = executor.monitor_trade_until_exit(trade, timeout_seconds=0.2)

    assert result.status == "CLOSED"
    assert result.reason == "TARGET"
    assert trade.metadata["scale_out_done"] is True
    expected_pnl = (170.0 - entry_price) * 75 + (185.0 - entry_price) * 75
    assert trade.pnl == pytest.approx(expected_pnl)
    assert trade.metadata["final_exit_price"] == pytest.approx(185.0)


def test_dual_target_stop_before_partial_sells_both_lots(tmp_path):
    executor, tick_store, order_client, _audit = _dual_executor(tmp_path)
    tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, timestamp=_ts()))
    entry = executor.execute_signal(_signal())
    trade = entry.trade
    entry_price = trade.entry_price
    t1_id = str(trade.metadata["target1_order_id"])
    t2_id = str(trade.metadata["target2_order_id"])
    # Price drops to the stop trigger before R/2 is ever tagged.
    tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=146.0, best_bid=146.0, timestamp=_ts()))

    result = executor.monitor_trade_until_exit(trade, timeout_seconds=0.2)

    assert result.status == "CLOSED"
    assert result.reason == "STOP_LOSS"
    assert trade.metadata.get("scale_out_done") is not True       # no partial was booked
    # Both resting target legs were cancelled.
    assert t1_id in order_client.cancelled_order_ids
    assert t2_id in order_client.cancelled_order_ids
    # The stop square-off covered both lots at the stop-limit price (144).
    stop_sells = [r for r in order_client.requests if r.side == Side.SELL and r.tag and r.tag.endswith("EXT")]
    assert stop_sells[-1].quantity == 150
    assert trade.pnl == pytest.approx((144.0 - entry_price) * 150)


def test_dual_target_stop_after_partial_sells_one_lot(tmp_path):
    executor, tick_store, order_client, _audit = _dual_executor(tmp_path)
    tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, timestamp=_ts()))
    entry = executor.execute_signal(_signal())
    trade = entry.trade
    entry_price = trade.entry_price
    t2_id = str(trade.metadata["target2_order_id"])
    # Book the first lot at R/2, then the runner gets stopped.
    order_client.complete_order(str(trade.metadata["target1_order_id"]), average_price=170.0)
    booked = executor._book_live_partial(
        trade, 12345, MarketTick(12345, "NIFTY26JUN25000CE", last_price=170.0, best_bid=170.0, timestamp=_ts())
    )
    assert booked and executor._open_quantity(trade) == 75
    tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=146.0, best_bid=146.0, timestamp=_ts()))

    result = executor.monitor_trade_until_exit(trade, timeout_seconds=0.2)

    assert result.status == "CLOSED"
    assert result.reason == "STOP_LOSS"
    assert t2_id in order_client.cancelled_order_ids
    stop_sells = [r for r in order_client.requests if r.side == Side.SELL and r.tag and r.tag.endswith("EXT")]
    assert stop_sells[-1].quantity == 75                          # only the runner lot
    expected_pnl = (170.0 - entry_price) * 75 + (144.0 - entry_price) * 75
    assert trade.pnl == pytest.approx(expected_pnl)


def test_target_limit_rejected_flattens_single_position_at_market(tmp_path):
    executor, tick_store, order_client, _audit = _executor(tmp_path, order_client=TargetLimitRejectedClient())
    executor.live_config = _live_cfg(tmp_path, software_exit_only=True)
    tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, best_bid=153.0, timestamp=_ts()))

    result = executor.execute_signal(_signal())

    # Target limit never materialised → position squared off at market and trade closed.
    assert result.status == "CLOSED"
    assert executor.active_trade is None
    market_sells = [r for r in order_client.requests if r.side == Side.SELL and r.order_type == "MARKET"]
    assert len(market_sells) == 1
    assert market_sells[0].quantity == 75
    assert result.trade is not None and not result.trade.is_open


def test_dual_target_limit_rejected_flattens_both_lots_at_market(tmp_path):
    executor, tick_store, order_client, _audit = _executor(tmp_path, order_client=TargetLimitRejectedClient())
    executor.strategy_config = _strategy_cfg(dual_target=True)
    executor.live_config = _live_cfg(tmp_path, software_exit_only=True)
    tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, best_bid=153.0, timestamp=_ts()))

    result = executor.execute_signal(_signal())

    assert result.status == "CLOSED"
    assert executor.active_trade is None
    market_sells = [r for r in order_client.requests if r.side == Side.SELL and r.order_type == "MARKET"]
    assert market_sells[-1].quantity == 150          # both lots flattened in one market sell


def test_dual_target_t1_placement_fail_flattens_and_cancels_t2(tmp_path):
    executor, tick_store, order_client, _audit = _executor(tmp_path, order_client=FirstTargetLimitRejectedClient())
    executor.strategy_config = _strategy_cfg(dual_target=True)
    executor.live_config = _live_cfg(tmp_path, software_exit_only=True)
    tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, best_bid=153.0, timestamp=_ts()))

    result = executor.execute_signal(_signal())

    # T1 rejected, T2 accepted → the whole position is flattened and T2 is cancelled.
    assert result.status == "CLOSED"
    assert executor.active_trade is None
    t2_id = str(result.trade.metadata["target2_order_id"])
    assert t2_id and t2_id in order_client.cancelled_order_ids
    market_sells = [r for r in order_client.requests if r.side == Side.SELL and r.order_type == "MARKET"]
    assert market_sells[-1].quantity == 150


def test_gtt_modify_failure_is_graceful_partial_still_books(tmp_path):
    executor, tick_store, order_client, _audit = _executor(tmp_path, order_client=GttModifyRaisesClient())
    executor.strategy_config = _strategy_cfg(dual_target=True)
    executor.live_config = _live_cfg(tmp_path, software_exit_only=True)
    tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, timestamp=_ts()))
    entry = executor.execute_signal(_signal())
    trade = entry.trade
    original_gtt = str(trade.metadata["gtt_stop_trigger_id"])
    order_client.complete_order(str(trade.metadata["target1_order_id"]), average_price=170.0)

    booked = executor._book_live_partial(
        trade, 12345, MarketTick(12345, "NIFTY26JUN25000CE", last_price=170.0, best_bid=170.0, timestamp=_ts())
    )

    # Partial still booked; runner still open; the failed GTT modify is audited, not fatal.
    assert booked is True
    assert trade.metadata["scale_out_done"] is True
    assert trade.is_open
    assert str(trade.metadata["gtt_stop_trigger_id"]) == original_gtt  # unchanged after failed modify
    assert any("reduce-modify" in row["reason"] for row in _failure_rows(tmp_path))


def test_dual_target_stop_market_after_partial_sells_one_lot_at_market(tmp_path):
    executor, tick_store, order_client, _audit = _executor(tmp_path)
    executor.strategy_config = _strategy_cfg(dual_target=True)
    # stop_limit_retries_before_market=0 → the software stop fires a MARKET sell (user's "stop = market").
    executor.live_config = _live_cfg(tmp_path, software_exit_only=True, stop_limit_retries_before_market=0)
    tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, timestamp=_ts()))
    entry = executor.execute_signal(_signal())
    trade = entry.trade
    order_client.complete_order(str(trade.metadata["target1_order_id"]), average_price=170.0)
    executor._book_live_partial(
        trade, 12345, MarketTick(12345, "NIFTY26JUN25000CE", last_price=170.0, best_bid=170.0, timestamp=_ts())
    )
    tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=146.0, best_bid=146.0, timestamp=_ts()))

    result = executor.monitor_trade_until_exit(trade, timeout_seconds=0.2)

    assert result.status == "CLOSED"
    assert result.reason == "STOP_LOSS"
    stop_sells = [r for r in order_client.requests if r.side == Side.SELL and r.order_type == "MARKET"]
    assert stop_sells[-1].quantity == 75            # one lot, at market (not a stop-limit)


def test_dual_target_force_exit_after_partial_squares_one_lot(tmp_path):
    executor, tick_store, order_client, _audit = _dual_executor(tmp_path, now=_ts("15:15"))
    tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=154.0, best_ask=154.0, timestamp=_ts("15:15")))
    entry = executor.execute_signal(_signal())
    trade = entry.trade
    entry_price = trade.entry_price
    order_client.complete_order(str(trade.metadata["target1_order_id"]), average_price=170.0)
    executor._book_live_partial(
        trade, 12345, MarketTick(12345, "NIFTY26JUN25000CE", last_price=170.0, best_bid=170.0, timestamp=_ts("15:15"))
    )
    # Past the 15:10 cutoff → the runner lot is force-squared at market (best_bid 160).
    tick_store.update(MarketTick(12345, "NIFTY26JUN25000CE", last_price=160.0, best_bid=160.0, timestamp=_ts("15:15")))

    result = executor.monitor_trade_until_exit(trade, timeout_seconds=0.2)

    assert result.status == "CLOSED"
    assert result.reason == "FORCE_EXIT"
    force_sells = [r for r in order_client.requests if r.side == Side.SELL and r.order_type == "MARKET"]
    assert force_sells[-1].quantity == 75                         # only the runner lot
    expected_pnl = (170.0 - entry_price) * 75 + (160.0 - entry_price) * 75
    assert trade.pnl == pytest.approx(expected_pnl)
