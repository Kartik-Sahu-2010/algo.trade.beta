"""Concurrent paper/live execution helpers for the original EMA pullback flow."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal
from enum import Enum
from threading import Condition
from time import monotonic, sleep
from typing import Any, Callable, Mapping, Optional
from uuid import uuid4

import pytz

from config.settings import LiveExecutionConfig, StrategyConfig
from src.core.enums import ExitReason, Side, TradeStatus
from src.core.logger import get_logger
from src.core.models import Signal, Trade
from src.core.time_utils import ist_now, to_ist
from src.engine.live_audit import LiveCsvAuditLogger
from src.engine.live_models import (
    LiveExecutionResult,
    MarketTick,
    OrderRequest,
    OrderSnapshot,
    TickWaitResult,
)
from src.engine.live_order_client import LiveOrderClient

logger = get_logger(__name__)


def round_to_tick(price: float, tick_size: float, rounding: str = "nearest") -> float:
    """Round a price to a valid exchange tick so Kite does not reject the order.

    ``"down"`` is used for BUY limits so the order never exceeds the intended cap;
    ``"nearest"`` is used for target/stop levels (a value already on the grid is a no-op).
    """
    if tick_size <= 0 or price <= 0:
        return float(price)
    tick = Decimal(str(tick_size))
    steps = Decimal(str(price)) / tick
    mode = ROUND_DOWN if rounding == "down" else ROUND_HALF_UP
    return float((steps.to_integral_value(rounding=mode) * tick).quantize(tick))


class LatestTickStore:
    """Thread-safe latest-tick cache used by WebSocket and execution threads."""

    def __init__(self) -> None:
        self._condition = Condition()
        self._ticks: dict[int, MarketTick] = {}

    def update(self, tick: MarketTick) -> None:
        with self._condition:
            self._ticks[tick.instrument_token] = tick
            self._condition.notify_all()

    def get(self, instrument_token: int) -> Optional[MarketTick]:
        with self._condition:
            return self._ticks.get(instrument_token)

    def wait_for_match(
        self,
        instrument_token: int,
        predicate: Callable[[MarketTick], bool],
        timeout_seconds: float,
        watchdog_interval_ms: int,
        max_tick_age_seconds: Optional[float] = None,
    ) -> TickWaitResult:
        deadline = monotonic() + timeout_seconds
        watchdog_interval_seconds = max(0.001, watchdog_interval_ms / 1000)
        checks = 0
        latest: Optional[MarketTick] = None

        with self._condition:
            while True:
                latest = self._ticks.get(instrument_token)
                if latest is not None and self._is_fresh(latest, max_tick_age_seconds):
                    checks += 1
                    if predicate(latest):
                        return TickWaitResult(True, latest, checks, "matched")

                remaining = deadline - monotonic()
                if remaining <= 0:
                    reason = "timeout" if latest is not None else "no_tick"
                    return TickWaitResult(False, latest, checks, reason)

                self._condition.wait(timeout=min(watchdog_interval_seconds, remaining))

    @staticmethod
    def _is_fresh(tick: MarketTick, max_tick_age_seconds: Optional[float]) -> bool:
        if max_tick_age_seconds is None:
            return True
        return tick.age_seconds() <= max_tick_age_seconds


class LiveSignalExecutor:
    """Executes one strategy signal and monitors the resulting open trade."""

    def __init__(
        self,
        strategy_config: StrategyConfig,
        live_config: LiveExecutionConfig,
        tick_store: LatestTickStore,
        order_client: LiveOrderClient,
        audit_logger: LiveCsvAuditLogger,
        session_id: Optional[str] = None,
        now: Optional[Callable[[], datetime]] = None,
        tick_size: float = 0.05,
    ) -> None:
        self.strategy_config = strategy_config
        self.live_config = live_config
        self.tick_store = tick_store
        self.order_client = order_client
        self.audit = audit_logger
        self.session_id = session_id or uuid4().hex[:12]
        self.active_trade: Optional[Trade] = None
        self._now = now or ist_now
        self.tick_size = tick_size if tick_size and tick_size > 0 else 0.05

    def execute_signal(
        self,
        signal: Signal,
        quantity: Optional[int] = None,
        instrument_token: Optional[int] = None,
    ) -> LiveExecutionResult:
        token = instrument_token if instrument_token is not None else self.strategy_config.instrument_token
        order_quantity = quantity if quantity is not None else self.strategy_config.quantity
        entry_cap = self._entry_cap(signal)
        logger.info(
            "Live signal execution started session_id={} symbol={} token={} entry={} entry_cap={} stop={} target={} qty={}",
            self.session_id,
            signal.symbol,
            token,
            signal.entry_price,
            entry_cap,
            signal.stop_loss,
            signal.target,
            order_quantity,
        )

        self.audit.log_trade(self._signal_row(signal, token, "SIGNAL", "Strategy emitted BUY signal", entry_cap))

        if self.active_trade and self.active_trade.is_open:
            reason = "Open trade exists; duplicate entry blocked"
            logger.warning("Live entry skipped session_id={} symbol={} reason={}", self.session_id, signal.symbol, reason)
            self.audit.log_trade(self._signal_row(signal, token, "ENTRY_SKIPPED", reason, entry_cap))
            return LiveExecutionResult(status="SKIPPED", reason=reason)

        if signal.side != Side.BUY:
            reason = "Only BUY signals are supported by the current live executor"
            logger.warning("Live entry skipped session_id={} symbol={} side={} reason={}", self.session_id, signal.symbol, signal.side, reason)
            self.audit.log_trade(self._signal_row(signal, token, "ENTRY_SKIPPED", reason, entry_cap))
            return LiveExecutionResult(status="SKIPPED", reason=reason)

        initial_tick = self.tick_store.get(token)
        if initial_tick is None or initial_tick.executable_buy_price > entry_cap:
            reason = "Waiting for executable buy price to return inside entry cap"
            logger.info(
                "Live entry wait started session_id={} symbol={} token={} entry_cap={} initial_tick_price={} initial_tick_time={}",
                self.session_id,
                signal.symbol,
                token,
                entry_cap,
                initial_tick.executable_buy_price if initial_tick else "",
                initial_tick.timestamp.isoformat() if initial_tick else "",
            )
            self.audit.log_trade(self._signal_row(signal, token, "ENTRY_WAIT", reason, entry_cap, initial_tick))

        wait_result = self.tick_store.wait_for_match(
            token,
            lambda tick: tick.executable_buy_price <= entry_cap,
            self.live_config.entry_wait_timeout_seconds,
            self.live_config.price_check_interval_ms,
            self.live_config.max_tick_age_seconds,
        )

        if not wait_result.matched or wait_result.tick is None:
            reason = self._entry_skip_reason(wait_result, entry_cap)
            logger.warning(
                "Live entry skipped after wait session_id={} symbol={} reason={} checks={} tick_price={} tick_time={}",
                self.session_id,
                signal.symbol,
                reason,
                wait_result.checks,
                wait_result.tick.executable_buy_price if wait_result.tick else "",
                wait_result.tick.timestamp.isoformat() if wait_result.tick else "",
            )
            self.audit.log_trade(self._signal_row(signal, token, "ENTRY_SKIPPED", reason, entry_cap, wait_result.tick))
            return LiveExecutionResult(status="SKIPPED", reason=reason, checks=wait_result.checks, tick=wait_result.tick)

        live_buy_price = wait_result.tick.executable_buy_price
        # Round the BUY limit DOWN to a valid tick so Kite accepts it and we never pay above the cap.
        limit_price = round_to_tick(
            min(entry_cap, live_buy_price + self.live_config.tick_buffer_points),
            self.tick_size,
            "down",
        )
        logger.info(
            "Live entry price matched session_id={} symbol={} live_buy_price={} limit_price={} checks={} tick_time={}",
            self.session_id,
            signal.symbol,
            live_buy_price,
            limit_price,
            wait_result.checks,
            wait_result.tick.timestamp.isoformat(),
        )
        entry_request = self._entry_request(signal, order_quantity, limit_price)
        entry_context = self._signal_order_context(signal, token, entry_cap, wait_result.tick)
        entry_order = self._place_order_with_audit("ENTRY", entry_request, "Entry limit order placed", entry_context)
        if entry_order is None:
            reason = "Entry order placement failed; check failure audit and broker order book"
            logger.error("Live entry order placement returned no order session_id={} symbol={}", self.session_id, signal.symbol)
            self.audit.log_trade(self._signal_row(signal, token, "ENTRY_ERROR", reason, entry_cap, wait_result.tick))
            return LiveExecutionResult(status="ERROR", reason=reason, checks=wait_result.checks, tick=wait_result.tick)
        self.audit.log_trade(
            self._signal_row(signal, token, "ENTRY_PLACED", "Entry limit order placed", entry_cap, wait_result.tick, entry_order)
        )

        entry_order = self._wait_for_terminal_order(entry_order, self.live_config.entry_order_timeout_seconds)
        if entry_order and self._has_entry_fill(entry_order) and not entry_order.is_success:
            entry_order = self._finalize_partial_entry_order(entry_order, entry_context)
            return self._activate_filled_entry(
                signal,
                token,
                entry_order,
                wait_result.tick,
                entry_cap,
                wait_result.checks,
                order_quantity,
                partial=True,
            )

        if not entry_order or not entry_order.is_success:
            reason = self._entry_order_failure_reason(entry_order)
            logger.warning(
                "Live entry order did not complete session_id={} symbol={} reason={} order_id={} status={}",
                self.session_id,
                signal.symbol,
                reason,
                entry_order.order_id if entry_order else "",
                entry_order.status if entry_order else "",
            )
            if entry_order and not entry_order.is_terminal:
                try:
                    cancelled = self.order_client.cancel_order(entry_order.order_id, self.live_config.order_variety)
                    self.audit.log_order(self._order_row("ENTRY", cancelled, "Entry order timeout cancellation", context=entry_context))
                except Exception as exc:
                    logger.exception("Entry order timeout cancellation failed for {}: {}", entry_order.order_id, exc)
                    self._log_failure(
                        component="ORDER_MANAGER",
                        reason="Entry order timeout cancellation failed",
                        exc=exc,
                        recovery_action="Check broker order book manually for the timed-out entry order",
                    )
            self.audit.log_trade(self._signal_row(signal, token, "ENTRY_SKIPPED", reason, entry_cap, wait_result.tick, entry_order))
            return LiveExecutionResult(status="SKIPPED", reason=reason, checks=wait_result.checks, entry_order=entry_order, tick=wait_result.tick)

        return self._activate_filled_entry(
            signal,
            token,
            entry_order,
            wait_result.tick,
            entry_cap,
            wait_result.checks,
            order_quantity,
        )

    def _activate_filled_entry(
        self,
        signal: Signal,
        token: int,
        entry_order: OrderSnapshot,
        tick: MarketTick,
        entry_cap: float,
        checks: int,
        requested_quantity: int,
        partial: bool = False,
    ) -> LiveExecutionResult:
        filled_quantity = self._entry_filled_quantity(entry_order, requested_quantity)
        trade = self._open_trade(signal, filled_quantity, entry_order, tick, entry_cap)
        self.active_trade = trade
        logger.info(
            "Live trade opened session_id={} trade_id={} symbol={} entry={} stop={} target={} qty={} entry_order_id={} entry_status={}",
            self.session_id,
            trade.trade_id,
            trade.symbol,
            trade.entry_price,
            trade.stop_loss,
            trade.target,
            trade.quantity,
            entry_order.order_id,
            entry_order.status,
        )
        target_order = self._place_target_order(trade, token)
        trade.metadata["target_order_id"] = target_order.order_id if target_order else ""
        stop_order = self._place_stop_order(trade, token)
        trade.metadata["stop_order_id"] = stop_order.order_id if stop_order else ""
        protection_ready = (target_order is not None or not self.live_config.place_target_order) and (
            stop_order is not None or not self.live_config.place_protective_stop
        )
        if partial:
            entry_reason = (
                "Entry partially filled; pending quantity cancelled; target/stop submitted for filled quantity"
                if protection_ready
                else "Entry partially filled; pending quantity cancelled; one or more exit orders failed, tick monitor remains active for emergency exit"
            )
        else:
            entry_reason = (
                "Entry filled; target/stop submitted"
                if protection_ready
                else "Entry filled; one or more exit orders failed, tick monitor remains active for emergency exit"
            )

        self.audit.log_trade(
            self._trade_row(trade, token, "ENTRY_FILLED", entry_reason, tick, entry_order, target_order, stop_order)
        )
        return LiveExecutionResult(
            status="OPEN",
            reason=entry_reason,
            trade_id=trade.trade_id,
            trade=trade,
            checks=checks,
            entry_order=entry_order,
            target_order=target_order,
            stop_order=stop_order,
            tick=tick,
        )

    def monitor_trade_until_exit(
        self,
        trade: Trade,
        instrument_token: Optional[int] = None,
        timeout_seconds: Optional[float] = None,
    ) -> LiveExecutionResult:
        token = instrument_token if instrument_token is not None else self.strategy_config.instrument_token
        deadline = None if timeout_seconds is None else monotonic() + timeout_seconds
        force_exit_dt = self._force_exit_datetime(trade)
        total_checks = 0

        while trade.is_open:
            if force_exit_dt is not None and self._now() >= force_exit_dt:
                return self._force_exit_trade(trade, token, total_checks)

            wait_timeout = self._next_monitor_timeout(deadline, force_exit_dt)
            if wait_timeout <= 0:
                if force_exit_dt is not None and self._now() >= force_exit_dt:
                    return self._force_exit_trade(trade, token, total_checks)
                return LiveExecutionResult(status="TIMEOUT", reason="No target/stop tick before timeout", trade_id=trade.trade_id, trade=trade, checks=total_checks)

            result = self.tick_store.wait_for_match(
                token,
                lambda tick: tick.last_price >= trade.target or tick.last_price <= trade.stop_loss,
                wait_timeout,
                self.live_config.price_check_interval_ms,
                self.live_config.max_tick_age_seconds,
            )
            total_checks += result.checks
            if not result.matched or result.tick is None:
                if force_exit_dt is not None and self._now() >= force_exit_dt:
                    return self._force_exit_trade(trade, token, total_checks)
                logger.warning(
                    "Live exit monitor timeout session_id={} trade_id={} symbol={} checks={} last_tick_price={} last_tick_time={}",
                    self.session_id,
                    trade.trade_id,
                    trade.symbol,
                    total_checks,
                    result.tick.last_price if result.tick else "",
                    result.tick.timestamp.isoformat() if result.tick else "",
                )
                return LiveExecutionResult(status="TIMEOUT", reason="No target/stop tick before timeout", trade_id=trade.trade_id, trade=trade, checks=total_checks, tick=result.tick)

            exit_reason = ExitReason.TARGET if result.tick.last_price >= trade.target else ExitReason.STOP_LOSS
            logger.info(
                "Live exit trigger matched session_id={} trade_id={} symbol={} exit_reason={} ltp={} target={} stop={} tick_time={}",
                self.session_id,
                trade.trade_id,
                trade.symbol,
                exit_reason.value,
                result.tick.last_price,
                trade.target,
                trade.stop_loss,
                result.tick.timestamp.isoformat(),
            )
            reference_price = trade.target if exit_reason == ExitReason.TARGET else trade.stop_loss
            order_id = str(trade.metadata.get("target_order_id" if exit_reason == ExitReason.TARGET else "stop_order_id", ""))
            exit_order = self._resolve_exit_order(trade, exit_reason, order_id, reference_price, token)
            if not exit_order or not exit_order.is_success:
                retry_reason = self._exit_retry_reason(exit_order, exit_reason)
                self.audit.log_trade(
                    self._trade_row(trade, token, "EXIT_RETRY", retry_reason, result.tick, exit_order=exit_order)
                )
                remaining_after_failure = self._next_monitor_timeout(deadline)
                if deadline is not None and remaining_after_failure <= self.live_config.exit_retry_delay_seconds:
                    return LiveExecutionResult(
                        status="EXIT_PENDING",
                        reason=retry_reason,
                        trade_id=trade.trade_id,
                        trade=trade,
                        checks=total_checks,
                        exit_order=exit_order,
                        tick=result.tick,
                    )
                sleep(min(self.live_config.exit_retry_delay_seconds, remaining_after_failure))
                continue

            exit_price = exit_order.average_price if exit_order and exit_order.average_price > 0 else reference_price
            trade.close_trade(exit_price, self._now(), exit_reason, TradeStatus.CLOSED)
            self._cancel_opposite_exit_order(trade, exit_reason, token)

            if self.active_trade and self.active_trade.trade_id == trade.trade_id:
                self.active_trade = None

            event_type = "TARGET_HIT" if exit_reason == ExitReason.TARGET else "STOP_HIT"
            self.audit.log_trade(self._trade_row(trade, token, event_type, f"{exit_reason.value} reached", result.tick, exit_order=exit_order))
            logger.info(
                "Live trade closed session_id={} trade_id={} symbol={} exit_reason={} exit_price={} pnl={} exit_order_id={}",
                self.session_id,
                trade.trade_id,
                trade.symbol,
                exit_reason.value,
                exit_price,
                trade.pnl,
                exit_order.order_id if exit_order else "",
            )
            return LiveExecutionResult(
                status="CLOSED",
                reason=exit_reason.value,
                trade_id=trade.trade_id,
                trade=trade,
                checks=total_checks,
                exit_order=exit_order,
                tick=result.tick,
            )

        return LiveExecutionResult(status="CLOSED", reason="Trade already closed", trade_id=trade.trade_id, trade=trade, checks=total_checks)

    def _force_exit_datetime(self, trade: Trade) -> Optional[datetime]:
        """Configured intraday square-off cutoff for the trade's session date."""
        entry_time = trade.entry_time
        if entry_time is None:
            return None
        trade_date = to_ist(entry_time).date()
        tz = pytz.timezone(self.strategy_config.timezone)
        return tz.localize(
            datetime(
                trade_date.year,
                trade_date.month,
                trade_date.day,
                self.strategy_config.force_exit_hour,
                self.strategy_config.force_exit_minute,
            )
        )

    def _force_exit_trade(self, trade: Trade, token: int, total_checks: int) -> LiveExecutionResult:
        """Square off an open trade at the force-exit cutoff (backtest parity).

        Cancels resting target/stop first to avoid a double sell, then exits at
        market. If a protective order already filled at the cutoff, that fill is
        used instead of placing a duplicate order.
        """
        tick = self.tick_store.get(token)
        reference_price = tick.executable_sell_price if tick and tick.executable_sell_price > 0 else trade.stop_loss
        logger.warning(
            "Live force-exit triggered session_id={} trade_id={} symbol={} cutoff={:02d}:{:02d} ltp={} ref_price={}",
            self.session_id,
            trade.trade_id,
            trade.symbol,
            self.strategy_config.force_exit_hour,
            self.strategy_config.force_exit_minute,
            tick.last_price if tick else "",
            reference_price,
        )

        already_filled = self._cancel_protective_orders(trade, token)
        if already_filled is not None and already_filled.is_success:
            exit_reason = (
                ExitReason.TARGET
                if str(already_filled.order_id) == str(trade.metadata.get("target_order_id", ""))
                else ExitReason.STOP_LOSS
            )
            exit_price = already_filled.average_price if already_filled.average_price > 0 else reference_price
            trade.close_trade(exit_price, self._now(), exit_reason, TradeStatus.CLOSED)
            if self.active_trade and self.active_trade.trade_id == trade.trade_id:
                self.active_trade = None
            self.audit.log_trade(
                self._trade_row(trade, token, "FORCE_EXIT_SKIPPED", "Protective order already filled at cutoff", tick, exit_order=already_filled)
            )
            return LiveExecutionResult(status="CLOSED", reason=exit_reason.value, trade_id=trade.trade_id, trade=trade, checks=total_checks, exit_order=already_filled, tick=tick)

        request = OrderRequest(
            symbol=trade.symbol,
            exchange=self.strategy_config.exchange,
            side=Side.SELL,
            order_type="MARKET",
            quantity=trade.quantity,
            product=self.live_config.order_product,
            variety=self.live_config.order_variety,
            validity=self.live_config.order_validity,
            market_protection=self.live_config.market_protection_percent,
            tag=self._tag("FEX"),
        )
        context = self._trade_order_context(trade, token, tick)
        exit_order = self._place_order_with_audit("FORCE_EXIT", request, "Force-exit market square-off placed", context)
        resolved = self._wait_for_terminal_order(exit_order, self.live_config.exit_timeout_seconds) if exit_order else None
        resolved = resolved or exit_order
        if resolved is None or not resolved.is_success:
            reason = "Force-exit market order did not complete; manual square-off required before market close"
            self.audit.log_trade(self._trade_row(trade, token, "FORCE_EXIT_PENDING", reason, tick, exit_order=resolved))
            self.audit.log_failure(
                {
                    "event_time": self._now(),
                    "session_id": self.session_id,
                    "mode": self.strategy_config.mode.value,
                    "component": "FORCE_EXIT",
                    "severity": "CRITICAL",
                    "reason": reason,
                    "exception_type": "",
                    "message": resolved.status_message if resolved else "no order returned from broker",
                    "recovery_action": "Square off the position manually in Kite now; broker intraday auto-square-off may otherwise close it at a worse price",
                }
            )
            return LiveExecutionResult(status="EXIT_PENDING", reason=reason, trade_id=trade.trade_id, trade=trade, checks=total_checks, exit_order=resolved, tick=tick)

        exit_price = resolved.average_price if resolved.average_price > 0 else reference_price
        trade.close_trade(exit_price, self._now(), ExitReason.FORCE_EXIT, TradeStatus.CLOSED)
        if self.active_trade and self.active_trade.trade_id == trade.trade_id:
            self.active_trade = None
        self.audit.log_trade(self._trade_row(trade, token, "FORCE_EXIT", "Force-exit square-off at cutoff time", tick, exit_order=resolved))
        logger.info(
            "Live trade force-exited session_id={} trade_id={} symbol={} exit_price={} pnl={} exit_order_id={}",
            self.session_id,
            trade.trade_id,
            trade.symbol,
            exit_price,
            trade.pnl,
            resolved.order_id,
        )
        return LiveExecutionResult(status="CLOSED", reason=ExitReason.FORCE_EXIT.value, trade_id=trade.trade_id, trade=trade, checks=total_checks, exit_order=resolved, tick=tick)

    def _cancel_protective_orders(self, trade: Trade, token: int) -> Optional[OrderSnapshot]:
        """Cancel resting target/stop before a market square-off.

        Returns a protective order that is already COMPLETE so the caller does not
        place a duplicate sell.
        """
        already_filled: Optional[OrderSnapshot] = None
        for role, key in (("TARGET", "target_order_id"), ("STOP", "stop_order_id")):
            order_id = str(trade.metadata.get(key, ""))
            if not order_id:
                continue
            current = self._get_order_snapshot(order_id, f"{role} order status lookup failed before force-exit")
            if current is not None and current.is_success:
                already_filled = already_filled or current
                continue
            if current is not None and current.is_failed:
                continue
            self._cancel_order_verified(trade, order_id, role, token)
        return already_filled

    def _cancel_order_verified(self, trade: Trade, order_id: str, role: str, instrument_token: int) -> Optional[OrderSnapshot]:
        """Cancel an order and re-check its status, surfacing a fill that raced the cancel."""
        context = self._trade_order_context(trade, instrument_token)
        try:
            self.order_client.cancel_order(order_id, self.live_config.order_variety)
        except Exception as exc:
            logger.error("Failed to cancel {} order {}: {}", role, order_id, exc)
            # A cancel that throws is the strongest signal the order already filled
            # (Kite rejects cancelling a COMPLETE order). Re-check before giving up so
            # the caller reuses that fill instead of sending a duplicate market sell.
            recheck = self._get_order_snapshot(order_id, f"{role} order re-check after cancel raised")
            if recheck is not None and recheck.is_success:
                return self._report_fill_during_cancel(role, recheck)
            self.audit.log_failure(
                {
                    "event_time": self._now(),
                    "session_id": self.session_id,
                    "mode": self.strategy_config.mode.value,
                    "component": "ORDER_MANAGER",
                    "severity": "ERROR",
                    "reason": f"Failed to cancel {role} order",
                    "exception_type": exc.__class__.__name__,
                    "message": str(exc),
                    "recovery_action": "Manual order-book check required",
                }
            )
            return None
        verified = self._get_order_snapshot(order_id, f"{role} order re-check after cancel failed")
        if verified is not None and verified.is_success:
            return self._report_fill_during_cancel(role, verified)
        snapshot = verified or OrderSnapshot(order_id=order_id, status="CANCELLED")
        self.audit.log_order(self._order_row(role, snapshot, f"{role} order cancelled", context=context))
        return verified

    def _report_fill_during_cancel(self, role: str, order: OrderSnapshot) -> OrderSnapshot:
        """Surface a protective order that filled while being cancelled (possible double sell)."""
        logger.error("{} order {} filled during cancel — possible double sell", role, order.order_id)
        self.audit.log_failure(
            {
                "event_time": self._now(),
                "session_id": self.session_id,
                "mode": self.strategy_config.mode.value,
                "component": "ORDER_MANAGER",
                "severity": "CRITICAL",
                "reason": f"{role} order filled while being cancelled — possible double sell / net short",
                "exception_type": "",
                "message": f"order_id={order.order_id} status={order.status} avg_price={order.average_price}",
                "recovery_action": "Check Kite positions now and flatten any unintended short position",
            }
        )
        return order

    def _entry_cap(self, signal: Signal) -> float:
        """Maximum acceptable buy price for a live entry.

        Backtest fills at the signal candle close, which is unattainable live.
        Instead of a fixed point band (which is meaningless across instruments of
        different price scales) the slippage allowance scales with the trade's own
        risk, so the realised R:R stays bounded regardless of instrument. The fixed
        ``entry_bandwidth_points`` is kept as a floor for tiny-risk setups.
        """
        risk = max(0.0, signal.entry_price - signal.stop_loss)
        slippage_allowance = max(
            self.live_config.entry_bandwidth_points,
            self.live_config.max_entry_slippage_risk_fraction * risk,
        )
        return signal.entry_price + slippage_allowance

    def _entry_request(self, signal: Signal, quantity: int, limit_price: float) -> OrderRequest:
        return OrderRequest(
            symbol=signal.symbol,
            exchange=self.strategy_config.exchange,
            side=Side.BUY,
            order_type="LIMIT",
            quantity=quantity,
            product=self.live_config.order_product,
            variety=self.live_config.order_variety,
            validity=self.live_config.order_validity,
            price=limit_price,
            tag=self._tag("ENT"),
        )

    def _place_target_order(self, trade: Trade, instrument_token: int) -> Optional[OrderSnapshot]:
        if not self.live_config.place_target_order:
            return None
        request = OrderRequest(
            symbol=trade.symbol,
            exchange=self.strategy_config.exchange,
            side=Side.SELL,
            order_type="LIMIT",
            quantity=trade.quantity,
            product=self.live_config.order_product,
            variety=self.live_config.order_variety,
            validity=self.live_config.order_validity,
            price=trade.target,
            tag=self._tag("TGT"),
        )
        return self._place_order_with_audit("TARGET", request, "Target limit order placed", self._trade_order_context(trade, instrument_token))

    def _place_stop_order(self, trade: Trade, instrument_token: int) -> Optional[OrderSnapshot]:
        if not self.live_config.place_protective_stop:
            return None
        order_type = "SL-M" if self.live_config.use_stop_market else "SL"
        request = OrderRequest(
            symbol=trade.symbol,
            exchange=self.strategy_config.exchange,
            side=Side.SELL,
            order_type=order_type,
            quantity=trade.quantity,
            product=self.live_config.order_product,
            variety=self.live_config.order_variety,
            validity=self.live_config.order_validity,
            price=trade.stop_loss if order_type == "SL" else None,
            trigger_price=trade.stop_loss,
            market_protection=self.live_config.market_protection_percent if order_type == "SL-M" else None,
            tag=self._tag("STP"),
        )
        return self._place_order_with_audit("STOP", request, "Protective stop order placed", self._trade_order_context(trade, instrument_token))

    def _resolve_exit_order(
        self,
        trade: Trade,
        reason: ExitReason,
        order_id: str,
        reference_price: float,
        instrument_token: int,
    ) -> Optional[OrderSnapshot]:
        context = self._trade_order_context(trade, instrument_token)
        if order_id:
            existing = self._get_order_snapshot(order_id, "Exit order status lookup failed")
            if existing:
                resolved = self._wait_for_terminal_order(existing, self.live_config.exit_timeout_seconds)
                if resolved and resolved.is_success:
                    self.audit.log_order(self._order_row(reason.value, resolved, "Broker-side exit order completed", context=context))
                    return resolved
                if resolved and resolved.is_failed:
                    self.audit.log_order(self._order_row(reason.value, resolved, "Broker-side exit order failed", resolved.status_message, context=context))
                elif resolved and not resolved.is_terminal:
                    post_cancel = self._cancel_stale_exit_order(trade, resolved, reason, instrument_token)
                    if post_cancel is not None and post_cancel.is_success:
                        self.audit.log_order(
                            self._order_row(reason.value, post_cancel, "Resting exit order filled during cancel race; using broker fill instead of new market order", context=context)
                        )
                        return post_cancel

        request = OrderRequest(
            symbol=trade.symbol,
            exchange=self.strategy_config.exchange,
            side=Side.SELL,
            order_type="MARKET",
            quantity=trade.quantity,
            product=self.live_config.order_product,
            variety=self.live_config.order_variety,
            validity=self.live_config.order_validity,
            market_protection=self.live_config.market_protection_percent,
            tag=self._tag("EXT"),
        )
        emergency = self._place_order_with_audit(reason.value, request, "Emergency market exit placed", context)
        if emergency is None:
            return None
        resolved = self._wait_for_terminal_order(emergency, self.live_config.exit_timeout_seconds) or emergency
        if resolved.is_success and resolved.average_price <= 0:
            resolved = OrderSnapshot(
                order_id=resolved.order_id,
                status=resolved.status,
                symbol=resolved.symbol,
                exchange=resolved.exchange,
                order_type=resolved.order_type,
                side=resolved.side,
                quantity=resolved.quantity,
                filled_quantity=resolved.filled_quantity,
                pending_quantity=resolved.pending_quantity,
                price=resolved.price,
                trigger_price=resolved.trigger_price,
                market_protection=resolved.market_protection,
                average_price=reference_price,
                status_message=resolved.status_message,
                raw=resolved.raw,
            )
        self.audit.log_order(self._order_row(reason.value, resolved, "Emergency market exit placed", context=context))
        return resolved

    def _cancel_stale_exit_order(self, trade: Trade, order: OrderSnapshot, reason: ExitReason, instrument_token: int) -> Optional[OrderSnapshot]:
        return self._cancel_order_verified(trade, order.order_id, reason.value, instrument_token)

    def _cancel_opposite_exit_order(self, trade: Trade, exit_reason: ExitReason, instrument_token: int) -> None:
        if exit_reason == ExitReason.TARGET:
            opposite_order_id = str(trade.metadata.get("stop_order_id", ""))
            role = "STOP"
        elif exit_reason == ExitReason.STOP_LOSS:
            opposite_order_id = str(trade.metadata.get("target_order_id", ""))
            role = "TARGET"
        else:
            return

        if not opposite_order_id:
            return

        self._cancel_order_verified(trade, opposite_order_id, role, instrument_token)

    def _wait_for_terminal_order(self, order: OrderSnapshot, timeout_seconds: float) -> Optional[OrderSnapshot]:
        deadline = monotonic() + timeout_seconds
        latest = order
        poll_interval = 1 / self.live_config.order_checks_per_second

        while True:
            if latest.is_terminal:
                return latest
            remaining = deadline - monotonic()
            if remaining <= 0:
                return latest
            sleep(min(poll_interval, remaining))
            refreshed = self._get_order_snapshot(latest.order_id, "Order terminal-status lookup failed")
            if refreshed is not None:
                latest = refreshed

    def _finalize_partial_entry_order(self, entry_order: OrderSnapshot, entry_context: Mapping[str, Any]) -> OrderSnapshot:
        latest = entry_order
        if not entry_order.is_terminal:
            try:
                cancelled = self.order_client.cancel_order(entry_order.order_id, self.live_config.order_variety)
                self.audit.log_order(self._order_row("ENTRY", cancelled, "Entry partial-fill pending quantity cancellation", context=entry_context))
                refreshed = self._get_order_snapshot(
                    entry_order.order_id,
                    "Entry partial-fill status lookup failed after cancellation",
                )
                latest = self._best_partial_entry_snapshot(entry_order, refreshed or cancelled)
            except Exception as exc:
                logger.exception("Entry partial-fill cancellation failed for {}: {}", entry_order.order_id, exc)
                self._log_failure(
                    component="ORDER_MANAGER",
                    reason="Entry partial-fill cancellation failed",
                    exc=exc,
                    recovery_action="Check broker order book for pending entry quantity and manage the filled position manually if needed",
                    severity="CRITICAL",
                )
        return latest

    @staticmethod
    def _best_partial_entry_snapshot(original: OrderSnapshot, candidate: OrderSnapshot) -> OrderSnapshot:
        if candidate.filled_quantity >= original.filled_quantity:
            return candidate
        return replace(
            candidate,
            symbol=candidate.symbol or original.symbol,
            exchange=candidate.exchange or original.exchange,
            order_type=candidate.order_type or original.order_type,
            side=candidate.side or original.side,
            quantity=candidate.quantity or original.quantity,
            filled_quantity=original.filled_quantity,
            pending_quantity=0 if candidate.is_terminal else max(0, (candidate.quantity or original.quantity) - original.filled_quantity),
            average_price=candidate.average_price or original.average_price,
            price=candidate.price or original.price,
            trigger_price=candidate.trigger_price or original.trigger_price,
            status_message=candidate.status_message or original.status_message,
        )

    @staticmethod
    def _has_entry_fill(entry_order: OrderSnapshot) -> bool:
        return entry_order.filled_quantity > 0

    @staticmethod
    def _entry_filled_quantity(entry_order: OrderSnapshot, requested_quantity: int) -> int:
        return entry_order.filled_quantity if entry_order.filled_quantity > 0 else requested_quantity

    def _open_trade(
        self,
        signal: Signal,
        quantity: int,
        entry_order: OrderSnapshot,
        tick: MarketTick,
        entry_cap: float,
    ) -> Trade:
        entry_price = entry_order.average_price if entry_order.average_price > 0 else float(entry_order.price)
        # Round exit levels to a valid tick once, so the resting orders, the tick monitor,
        # and PnL accounting all use the same broker-acceptable prices.
        trade = Trade(
            symbol=signal.symbol,
            entry_time=self._now(),
            side=Side.BUY,
            entry_price=entry_price,
            quantity=quantity,
            stop_loss=round_to_tick(signal.stop_loss, self.tick_size, "nearest"),
            target=round_to_tick(signal.target, self.tick_size, "nearest"),
            status=TradeStatus.OPEN,
            metadata=dict(signal.metadata),
        )
        trade.metadata.update(
            {
                "signal_time": signal.timestamp,
                "candle_time": signal.timestamp,
                "strategy_entry": signal.entry_price,
                "entry_cap": entry_cap,
                "entry_bandwidth": self.live_config.entry_bandwidth_points,
                "live_buy_price": tick.executable_buy_price,
                "entry_order_id": entry_order.order_id,
            }
        )
        return trade

    def _entry_skip_reason(self, wait_result: TickWaitResult, entry_cap: float) -> str:
        if wait_result.tick is None:
            return "No fresh tick available during entry wait"
        return (
            f"Executable buy price {wait_result.tick.executable_buy_price:.2f} "
            f"stayed above entry cap {entry_cap:.2f}"
        )

    @staticmethod
    def _entry_order_failure_reason(entry_order: Optional[OrderSnapshot]) -> str:
        if entry_order is None:
            return "Entry order status unavailable"
        if entry_order.is_failed:
            return entry_order.status_message or f"Entry order {entry_order.status.lower()}"
        return "Entry order did not fill before timeout"

    @staticmethod
    def _exit_retry_reason(exit_order: Optional[OrderSnapshot], exit_reason: ExitReason) -> str:
        if exit_order is None:
            return f"{exit_reason.value} exit order status unavailable; retrying exit"
        if exit_order.is_failed:
            detail = f": {exit_order.status_message}" if exit_order.status_message else ""
            return f"{exit_reason.value} exit order {exit_order.status.lower()}{detail}; retrying exit"
        return f"{exit_reason.value} exit order not complete yet; retrying exit"

    def _next_monitor_timeout(self, deadline: Optional[float], force_exit_dt: Optional[datetime] = None) -> float:
        candidates: list[float] = []
        if deadline is not None:
            candidates.append(max(0.0, deadline - monotonic()))
        if force_exit_dt is not None:
            candidates.append(max(0.0, (force_exit_dt - self._now()).total_seconds()))
        if not candidates:
            return 24 * 60 * 60
        return min(candidates)

    def _tag(self, role: str) -> str:
        return f"ATB{self.session_id[:8]}{role}"[:20]

    def _place_order_with_audit(
        self,
        role: str,
        request: OrderRequest,
        success_reason: str,
        context: Optional[Mapping[str, Any]] = None,
    ) -> Optional[OrderSnapshot]:
        try:
            logger.info(
                "Placing {} order session_id={} symbol={} side={} type={} qty={} price={} trigger={}",
                role,
                self.session_id,
                request.symbol,
                request.side.value,
                request.order_type,
                request.quantity,
                request.price,
                request.trigger_price,
            )
            order = self.order_client.place_order(request)
        except Exception as exc:
            logger.exception("{} order placement failed for {}: {}", role, request.symbol, exc)
            failed_order = self._failed_order_snapshot(request, exc)
            context = {**dict(context or {}), "order_role": role, "symbol": request.symbol, "exchange": request.exchange}
            self.audit.log_order(self._order_row(role, failed_order, f"{success_reason} failed", str(exc), context=context))
            self._audit_broker_snapshot(
                component="ORDER_MANAGER",
                event_type=f"{role}_ORDER_PLACEMENT_FAILED",
                reason=f"{role} order placement failed",
                order=failed_order,
                context=context,
                severity="ERROR",
                recovery_action="Check Kite order book/positions manually before continuing live trading",
            )
            self._log_failure(
                component="ORDER_MANAGER",
                reason=f"{role} order placement failed",
                exc=exc,
                recovery_action="Check broker order book/positions manually before continuing live trading",
            )
            return None
        context = {**dict(context or {}), "order_role": role, "symbol": request.symbol, "exchange": request.exchange}
        self.audit.log_order(self._order_row(role, order, success_reason, context=context))
        self._audit_broker_snapshot(
            component="ORDER_MANAGER",
            event_type=f"{role}_ORDER_PLACED",
            reason=success_reason,
            order=order,
            context=context,
        )
        logger.info(
            "{} order placement returned session_id={} symbol={} order_id={} status={} avg_price={}",
            role,
            self.session_id,
            request.symbol,
            order.order_id,
            order.status,
            order.average_price,
        )
        return order

    def _get_order_snapshot(self, order_id: str, reason: str) -> Optional[OrderSnapshot]:
        try:
            snapshot = self.order_client.get_order(order_id)
            if snapshot is None:
                self._audit_broker_snapshot(
                    component="ORDER_STATUS",
                    event_type="ORDER_STATUS_MISSING",
                    reason=reason,
                    context={"order_id": order_id},
                    severity="WARN",
                )
                return None
            logger.debug(
                "Order status lookup session_id={} order_id={} status={} filled={} pending={}",
                self.session_id,
                order_id,
                snapshot.status,
                snapshot.filled_quantity,
                snapshot.pending_quantity,
            )
            self._audit_broker_snapshot(
                component="ORDER_STATUS",
                event_type="ORDER_STATUS_LOOKUP",
                reason=reason,
                order=snapshot,
                context={"order_id": order_id},
            )
            return snapshot
        except Exception as exc:
            logger.exception("Order status lookup failed order_id={}: {}", order_id, exc)
            self._log_failure(
                component="ORDER_STATUS",
                reason=reason,
                exc=exc,
                recovery_action="Check broker order book manually; executor will continue using the last known order snapshot",
            )
            return None

    def _audit_broker_snapshot(
        self,
        *,
        component: str,
        event_type: str,
        reason: str,
        order: Optional[OrderSnapshot] = None,
        context: Optional[Mapping[str, Any]] = None,
        severity: str = "INFO",
        recovery_action: str = "",
    ) -> None:
        log_broker = getattr(self.audit, "log_broker", None)
        if not callable(log_broker):
            return
        context_data = dict(context or {})
        orders: list[Any] = []
        positions: Any = {}
        orders_error = ""
        positions_error = ""
        try:
            orders = self.order_client.get_orders()
        except Exception as exc:
            orders_error = f"{exc.__class__.__name__}: {exc}"
        try:
            positions = self.order_client.get_positions()
        except Exception as exc:
            positions_error = f"{exc.__class__.__name__}: {exc}"

        symbol = self._clean_context_value(context_data.get("symbol") or (order.symbol if order else ""))
        exchange = self._clean_context_value(context_data.get("exchange") or (order.exchange if order else self.strategy_config.exchange))
        latest_order = self._latest_order_dict(orders, order.order_id if order else self._clean_context_value(context_data.get("order_id")))
        status_counts = self._order_status_counts(orders)
        row: dict[str, Any] = {
            "event_time": self._now(),
            "session_id": self.session_id,
            "mode": self.strategy_config.mode.value,
            "component": component,
            "event_type": event_type,
            "severity": severity,
            "reason": reason,
            "symbol": symbol,
            "exchange": exchange,
            "instrument_token": context_data.get("instrument_token", self.strategy_config.instrument_token),
            "strategy_key": context_data.get("strategy_key", self.strategy_config.strategy_key),
            "timeframe": context_data.get("timeframe", self.strategy_config.timeframe),
            "trade_id": context_data.get("trade_id", order.raw.get("trade_id", "") if order and isinstance(order.raw, Mapping) else ""),
            "order_role": context_data.get("order_role", ""),
            "order_id": order.order_id if order else context_data.get("order_id", ""),
            "status": order.status if order else "",
            "side": order.side if order else "",
            "order_type": order.order_type if order else "",
            "limit_price": order.price if order else "",
            "trigger_price": order.trigger_price if order else "",
            "market_protection": order.market_protection if order else "",
            "quantity": order.quantity if order else "",
            "filled_quantity": order.filled_quantity if order else "",
            "pending_quantity": order.pending_quantity if order else "",
            "average_price": order.average_price if order else "",
            "status_message": order.status_message if order else "",
            "best_bid": context_data.get("best_bid", ""),
            "best_ask": context_data.get("best_ask", context_data.get("live_buy_price", "")),
            "ltp": context_data.get("ltp", ""),
            "position_quantity": self._position_quantity_for_symbol(positions, exchange, symbol),
            "open_positions_count": self._open_positions_count(positions),
            "orders_count_today": len(orders) if isinstance(orders, list) else 0,
            "open_orders_count": status_counts.get("OPEN", 0) + status_counts.get("TRIGGER PENDING", 0),
            "complete_orders_count": status_counts.get("COMPLETE", 0),
            "rejected_orders_count": status_counts.get("REJECTED", 0),
            "cancelled_orders_count": status_counts.get("CANCELLED", 0),
            "latest_order_id": latest_order.get("order_id", ""),
            "latest_order_status": latest_order.get("status", ""),
            "latest_order_status_message": latest_order.get("status_message") or latest_order.get("status_message_raw", ""),
            "orders_json": {"error": orders_error} if orders_error else orders,
            "positions_json": {"error": positions_error} if positions_error else positions,
            "context_json": context_data,
            "recovery_action": recovery_action,
        }
        log_broker(row)

    @staticmethod
    def _order_status_counts(orders: Any) -> dict[str, int]:
        counts: dict[str, int] = {}
        if not isinstance(orders, list):
            return counts
        for item in orders:
            if not isinstance(item, Mapping):
                continue
            status = str(item.get("status", "")).upper()
            if status:
                counts[status] = counts.get(status, 0) + 1
        return counts

    @staticmethod
    def _latest_order_dict(orders: Any, order_id: str = "") -> Mapping[str, Any]:
        if not isinstance(orders, list):
            return {}
        if order_id:
            for item in reversed(orders):
                if isinstance(item, Mapping) and str(item.get("order_id", "")) == str(order_id):
                    return item
        for item in reversed(orders):
            if isinstance(item, Mapping):
                return item
        return {}

    @staticmethod
    def _position_quantity_for_symbol(positions: Any, exchange: str, symbol: str) -> int:
        rows = positions.get("net", []) if isinstance(positions, Mapping) else positions
        if not isinstance(rows, list):
            return 0
        clean_exchange = str(exchange or "").upper()
        clean_symbol = str(symbol or "").upper()
        quantity = 0
        for item in rows:
            if not isinstance(item, Mapping):
                continue
            item_symbol = str(item.get("tradingsymbol") or item.get("symbol") or "").upper()
            item_exchange = str(item.get("exchange") or "").upper()
            if clean_symbol and item_symbol != clean_symbol:
                continue
            if clean_exchange and item_exchange and item_exchange != clean_exchange:
                continue
            try:
                quantity += int(item.get("quantity") or 0)
            except Exception:
                continue
        return quantity

    @staticmethod
    def _open_positions_count(positions: Any) -> int:
        rows = positions.get("net", []) if isinstance(positions, Mapping) else positions
        if not isinstance(rows, list):
            return 0
        count = 0
        for item in rows:
            if not isinstance(item, Mapping):
                continue
            try:
                if int(item.get("quantity") or 0) != 0:
                    count += 1
            except Exception:
                continue
        return count

    @staticmethod
    def _clean_context_value(value: Any) -> str:
        if value is None:
            return ""
        if isinstance(value, Enum):
            return str(value.value)
        return str(value)

    @staticmethod
    def _failed_order_snapshot(request: OrderRequest, exc: Exception) -> OrderSnapshot:
        return OrderSnapshot(
            order_id="",
            status="ERROR",
            symbol=request.symbol,
            exchange=request.exchange,
            order_type=request.order_type,
            side=request.side.value,
            quantity=request.quantity,
            price=float(request.price or 0.0),
            trigger_price=float(request.trigger_price or 0.0),
            market_protection=float(request.market_protection or 0.0),
            status_message=str(exc),
        )

    def _log_failure(
        self,
        component: str,
        reason: str,
        exc: Exception,
        recovery_action: str,
        severity: str = "ERROR",
    ) -> None:
        self.audit.log_failure(
            {
                "event_time": ist_now(),
                "session_id": self.session_id,
                "mode": self.strategy_config.mode.value,
                "component": component,
                "severity": severity,
                "reason": reason,
                "exception_type": exc.__class__.__name__,
                "message": str(exc),
                "recovery_action": recovery_action,
            }
        )

    def _signal_order_context(
        self,
        signal: Signal,
        instrument_token: int,
        entry_cap: float,
        tick: Optional[MarketTick] = None,
    ) -> dict[str, object]:
        metadata = signal.metadata
        return {
            "instrument_token": instrument_token,
            "strategy_key": self.strategy_config.strategy_key,
            "timeframe": self.strategy_config.timeframe,
            "signal_time": signal.timestamp,
            "candle_time": signal.timestamp,
            "strategy_entry": signal.entry_price,
            "entry_bandwidth": self.live_config.entry_bandwidth_points,
            "entry_cap": entry_cap,
            "live_buy_price": tick.executable_buy_price if tick else "",
            "best_bid": tick.executable_sell_price if tick else "",
            "best_ask": tick.executable_buy_price if tick else "",
            "stop_loss": signal.stop_loss,
            "target_price": signal.target,
            "ltp": tick.last_price if tick else "",
            "entry_order_id": "",
            "target_order_id": "",
            "stop_order_id": "",
            "exit_order_id": "",
            "exit_reason": "",
            "pnl": "",
            "fast_ema": metadata.get("ema20", metadata.get(f"ema{self.strategy_config.fast_ema_length}", "")),
            "slow_ema": metadata.get("ema50", metadata.get(f"ema{self.strategy_config.slow_ema_length}", "")),
            "pullback_high": metadata.get("pullback_high", ""),
            "setup_low": metadata.get("setup_low", signal.stop_loss),
        }

    def _trade_order_context(
        self,
        trade: Trade,
        instrument_token: int,
        tick: Optional[MarketTick] = None,
    ) -> dict[str, object]:
        metadata = trade.metadata
        return {
            "instrument_token": instrument_token,
            "strategy_key": self.strategy_config.strategy_key,
            "timeframe": self.strategy_config.timeframe,
            "trade_id": trade.trade_id,
            "signal_time": metadata.get("signal_time", metadata.get("candle_time", "")),
            "candle_time": metadata.get("candle_time", metadata.get("signal_time", "")),
            "fast_ema": metadata.get("ema20", metadata.get(f"ema{self.strategy_config.fast_ema_length}", "")),
            "slow_ema": metadata.get("ema50", metadata.get(f"ema{self.strategy_config.slow_ema_length}", "")),
            "pullback_high": metadata.get("pullback_high", ""),
            "setup_low": metadata.get("setup_low", trade.stop_loss),
            "strategy_entry": metadata.get("strategy_entry", trade.entry_price),
            "entry_bandwidth": metadata.get("entry_bandwidth", self.live_config.entry_bandwidth_points),
            "entry_cap": metadata.get("entry_cap", ""),
            "live_buy_price": metadata.get("live_buy_price", ""),
            "best_bid": tick.executable_sell_price if tick else "",
            "best_ask": tick.executable_buy_price if tick else "",
            "actual_entry_price": trade.entry_price,
            "stop_loss": trade.stop_loss,
            "target_price": trade.target,
            "ltp": tick.last_price if tick else "",
            "entry_order_id": metadata.get("entry_order_id", ""),
            "target_order_id": metadata.get("target_order_id", ""),
            "stop_order_id": metadata.get("stop_order_id", ""),
            "exit_order_id": "",
            "exit_reason": trade.exit_reason.value if trade.exit_reason else "",
            "pnl": trade.pnl,
        }

    def _signal_row(
        self,
        signal: Signal,
        instrument_token: int,
        event_type: str,
        reason: str,
        entry_cap: float,
        tick: Optional[MarketTick] = None,
        entry_order: Optional[OrderSnapshot] = None,
    ) -> dict[str, object]:
        metadata = signal.metadata
        return {
            "event_time": ist_now(),
            "session_id": self.session_id,
            "mode": self.strategy_config.mode.value,
            "event_type": event_type,
            "reason": reason,
            "failure_reason": entry_order.status_message if entry_order else "",
            "symbol": signal.symbol,
            "instrument_token": instrument_token,
            "strategy_key": self.strategy_config.strategy_key,
            "timeframe": self.strategy_config.timeframe,
            "candle_time": signal.timestamp,
            "fast_ema": metadata.get("ema20", metadata.get(f"ema{self.strategy_config.fast_ema_length}", "")),
            "slow_ema": metadata.get("ema50", metadata.get(f"ema{self.strategy_config.slow_ema_length}", "")),
            "pullback_high": metadata.get("pullback_high", ""),
            "setup_low": metadata.get("setup_low", signal.stop_loss),
            "strategy_entry": signal.entry_price,
            "entry_bandwidth": self.live_config.entry_bandwidth_points,
            "entry_cap": entry_cap,
            "live_buy_price": tick.executable_buy_price if tick else "",
            "stop_loss": signal.stop_loss,
            "target_price": signal.target,
            "ltp": tick.last_price if tick else "",
            "quantity": self.strategy_config.quantity,
            "filled_quantity": entry_order.filled_quantity if entry_order else "",
            "entry_order_id": entry_order.order_id if entry_order else "",
            "price_check_interval_ms": self.live_config.price_check_interval_ms,
            "order_checks_per_second": self.live_config.order_checks_per_second,
        }

    def _trade_row(
        self,
        trade: Trade,
        instrument_token: int,
        event_type: str,
        reason: str,
        tick: Optional[MarketTick] = None,
        entry_order: Optional[OrderSnapshot] = None,
        target_order: Optional[OrderSnapshot] = None,
        stop_order: Optional[OrderSnapshot] = None,
        exit_order: Optional[OrderSnapshot] = None,
    ) -> dict[str, object]:
        return {
            "event_time": ist_now(),
            "session_id": self.session_id,
            "mode": self.strategy_config.mode.value,
            "trade_id": trade.trade_id,
            "event_type": event_type,
            "reason": reason,
            "symbol": trade.symbol,
            "instrument_token": instrument_token,
            "strategy_key": self.strategy_config.strategy_key,
            "timeframe": self.strategy_config.timeframe,
            "candle_time": trade.metadata.get("candle_time", trade.metadata.get("signal_time", "")),
            "open": trade.metadata.get("open", ""),
            "high": trade.metadata.get("high", ""),
            "low": trade.metadata.get("low", ""),
            "close": trade.metadata.get("close", ""),
            "fast_ema": trade.metadata.get("ema20", trade.metadata.get(f"ema{self.strategy_config.fast_ema_length}", "")),
            "slow_ema": trade.metadata.get("ema50", trade.metadata.get(f"ema{self.strategy_config.slow_ema_length}", "")),
            "pullback_high": trade.metadata.get("pullback_high", ""),
            "setup_low": trade.metadata.get("setup_low", trade.stop_loss),
            "actual_entry_price": trade.entry_price,
            "strategy_entry": trade.metadata.get("strategy_entry", trade.entry_price),
            "entry_bandwidth": self.live_config.entry_bandwidth_points,
            "entry_cap": trade.metadata.get("entry_cap", ""),
            "live_buy_price": trade.metadata.get("live_buy_price", ""),
            "stop_loss": trade.stop_loss,
            "target_price": trade.target,
            "ltp": tick.last_price if tick else "",
            "quantity": trade.quantity,
            "filled_quantity": entry_order.filled_quantity if entry_order else trade.quantity,
            "entry_order_id": entry_order.order_id if entry_order else trade.metadata.get("entry_order_id", ""),
            "target_order_id": target_order.order_id if target_order else trade.metadata.get("target_order_id", ""),
            "stop_order_id": stop_order.order_id if stop_order else trade.metadata.get("stop_order_id", ""),
            "exit_order_id": exit_order.order_id if exit_order else "",
            "exit_price": trade.exit_price,
            "exit_reason": trade.exit_reason.value if trade.exit_reason else "",
            "pnl": trade.pnl,
            "price_check_interval_ms": self.live_config.price_check_interval_ms,
            "order_checks_per_second": self.live_config.order_checks_per_second,
        }

    def _order_row(
        self,
        role: str,
        order: OrderSnapshot,
        reason: str,
        failure_reason: str = "",
        context: Optional[Mapping[str, Any]] = None,
    ) -> dict[str, object]:
        row: dict[str, object] = dict(context or {})
        if role == "ENTRY" and order.order_id and not row.get("entry_order_id"):
            row["entry_order_id"] = order.order_id
        elif role == "TARGET" and order.order_id and not row.get("target_order_id"):
            row["target_order_id"] = order.order_id
        elif role in {"STOP", "STOP_LOSS"} and order.order_id and not row.get("stop_order_id"):
            row["stop_order_id"] = order.order_id
        if role in {"TARGET", "STOP_LOSS", "FORCE_EXIT"} and order.order_type == "MARKET" and order.order_id:
            row["exit_order_id"] = order.order_id
        row.update({
            "event_time": ist_now(),
            "session_id": self.session_id,
            "mode": self.strategy_config.mode.value,
            "order_role": role,
            "order_id": order.order_id,
            "status": order.status,
            "side": order.side,
            "symbol": order.symbol,
            "exchange": order.exchange,
            "order_type": order.order_type,
            "limit_price": order.price,
            "trigger_price": order.trigger_price,
            "market_protection": order.market_protection,
            "quantity": order.quantity,
            "filled_quantity": order.filled_quantity,
            "pending_quantity": order.pending_quantity,
            "average_price": order.average_price,
            "status_message": order.status_message,
            "reason": reason,
            "failure_reason": failure_reason,
        })
        return row