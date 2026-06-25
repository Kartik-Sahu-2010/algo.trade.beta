"""Concurrent paper/live execution helpers for the original EMA pullback flow."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from enum import Enum
from pathlib import Path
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
from src.engine.live.order_state import LiveOrderStateStore
from src.engine.live.pricing import round_to_tick
from src.engine.live.ticks import LatestTickStore
from src.engine.live_models import (
    LiveExecutionResult,
    MarketTick,
    OrderRequest,
    OrderSnapshot,
    TickWaitResult,
)
from src.engine.live_order_client import LiveOrderClient

logger = get_logger(__name__)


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
        state_path: str | Path | None = None,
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
        self._state = LiveOrderStateStore(state_path)

    def execute_signal(
        self,
        signal: Signal,
        quantity: Optional[int] = None,
        instrument_token: Optional[int] = None,
    ) -> LiveExecutionResult:
        token = instrument_token if instrument_token is not None else self.strategy_config.instrument_token
        base_quantity = quantity if quantity is not None else self.strategy_config.quantity
        signal, order_quantity = self._apply_scale_out_plan(signal, base_quantity)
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
        entry_state_key = self._entry_state_key(signal)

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

        duplicate_position_reason = self._broker_duplicate_position_reason(signal.symbol)
        if duplicate_position_reason:
            logger.warning("Live entry skipped session_id={} symbol={} reason={}", self.session_id, signal.symbol, duplicate_position_reason)
            self.audit.log_trade(self._signal_row(signal, token, "ENTRY_SKIPPED", duplicate_position_reason, entry_cap))
            return LiveExecutionResult(status="SKIPPED", reason=duplicate_position_reason)

        # Entry pricing: place a marketable BUY limit off the latest fresh tick.
        # There is no "wait for the price to return to a cap" poll any more — the
        # resting limit order itself is the wait. The only reason to bail before
        # placing is a stale or absent feed (we must price off a fresh tick).
        wait_result = self.tick_store.wait_for_match(
            token,
            lambda tick: tick.executable_buy_price > 0,
            self.live_config.entry_wait_timeout_seconds,
            self.live_config.price_check_interval_ms,
            self.live_config.max_tick_age_seconds,
        )
        if not wait_result.matched or wait_result.tick is None:
            reason = "No fresh tick to price entry (feed stale or absent)"
            logger.warning(
                "Live entry skipped: no fresh tick session_id={} symbol={} checks={}",
                self.session_id,
                signal.symbol,
                wait_result.checks,
            )
            self.audit.log_trade(self._signal_row(signal, token, "ENTRY_SKIPPED", reason, entry_cap, wait_result.tick))
            return LiveExecutionResult(status="SKIPPED", reason=reason, checks=wait_result.checks, tick=wait_result.tick)

        last_ask = wait_result.tick.executable_buy_price
        # Limit = lower of (ask + bandwidth) and (breakout + max slippage):
        #   • ask + entry_bandwidth_points keeps the order marketable through
        #     tick-to-fill latency so it actually fills near the ask;
        #   • breakout + max_entry_slippage_points is the hard ceiling, so a
        #     runaway price leaves the order resting (trade skipped) instead of
        #     entering a degraded R:R.
        # Rounded DOWN to a valid tick so we never exceed the ceiling.
        limit_price = round_to_tick(
            min(
                last_ask + self.live_config.entry_bandwidth_points,
                signal.entry_price + self.live_config.max_entry_slippage_points,
            ),
            self.tick_size,
            "down",
        )
        logger.info(
            "Live entry price computed session_id={} symbol={} last_ask={} breakout={} limit_price={} checks={} tick_time={}",
            self.session_id,
            signal.symbol,
            last_ask,
            signal.entry_price,
            limit_price,
            wait_result.checks,
            wait_result.tick.timestamp.isoformat(),
        )
        entry_request = self._entry_request(signal, order_quantity, limit_price)
        entry_context = self._signal_order_context(signal, token, entry_cap, wait_result.tick)
        entry_order = self._place_order_idempotent("ENTRY", entry_state_key, entry_request, "Entry limit order placed", entry_context)
        if entry_order is None:
            reason = "Entry order placement failed; check failure audit and broker order book"
            logger.error("Live entry order placement returned no order session_id={} symbol={}", self.session_id, signal.symbol)
            self.audit.log_trade(self._signal_row(signal, token, "ENTRY_ERROR", reason, entry_cap, wait_result.tick))
            return LiveExecutionResult(status="ERROR", reason=reason, checks=wait_result.checks, tick=wait_result.tick)
        self.audit.log_trade(
            self._signal_row(signal, token, "ENTRY_PLACED", "Entry limit order placed", entry_cap, wait_result.tick, entry_order)
        )

        entry_order = self._wait_for_terminal_order(entry_order, self.live_config.entry_order_timeout_seconds)

        # Stage 2: if the tight limit did not fill and the market is still inside the
        # hard ceiling (breakout + max_entry_slippage_points), escalate the entry
        # limit up to that ceiling once — prefer a broker modify (keeps the order and
        # saves the round-trip), with verified cancel + re-place as the fallback — and
        # wait again. If the ask has already run past the ceiling we do not chase.
        if entry_order is not None and not entry_order.is_terminal and not self._has_entry_fill(entry_order):
            entry_order = self._reprice_entry_to_ceiling(
                signal, token, entry_order, limit_price, entry_state_key, entry_context, wait_result.tick, entry_cap
            )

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
                entry_state_key,
                partial=True,
            )

        if not entry_order or not entry_order.is_success:
            if entry_order and not entry_order.is_terminal:
                entry_order = self._cancel_entry_order_verified(entry_order, entry_context)
                if self._has_entry_fill(entry_order):
                    logger.warning(
                        "Entry order filled during timeout cancellation session_id={} symbol={} order_id={} filled={}",
                        self.session_id,
                        signal.symbol,
                        entry_order.order_id,
                        entry_order.filled_quantity,
                    )
                    return self._activate_filled_entry(
                        signal,
                        token,
                        entry_order,
                        wait_result.tick,
                        entry_cap,
                        wait_result.checks,
                        order_quantity,
                        entry_state_key,
                        partial=not entry_order.is_success,
                    )
            reason = self._entry_order_failure_reason(entry_order)
            logger.warning(
                "Live entry order did not complete session_id={} symbol={} reason={} order_id={} status={}",
                self.session_id,
                signal.symbol,
                reason,
                entry_order.order_id if entry_order else "",
                entry_order.status if entry_order else "",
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
            entry_state_key,
        )

    def _reprice_entry_to_ceiling(
        self,
        signal: Signal,
        token: int,
        entry_order: OrderSnapshot,
        current_limit: float,
        entry_state_key: str,
        entry_context: Mapping[str, Any],
        tick: Optional[MarketTick],
        entry_cap: float,
    ) -> OrderSnapshot:
        """Escalate an unfilled entry limit up to breakout + max_entry_slippage_points,
        once, while the market is still inside that ceiling. Prefers a broker modify
        (keeps the order/queue, saves a round-trip); falls back to verified cancel +
        re-place. Any fill that races the modify/cancel is reused, never double-bought."""
        ceiling = round_to_tick(
            signal.entry_price + self.live_config.max_entry_slippage_points, self.tick_size, "down"
        )
        if current_limit >= ceiling:
            return entry_order  # tight limit already at the ceiling — nothing to escalate

        latest = self.tick_store.get(token)
        current_ask = latest.executable_buy_price if latest is not None else None
        if current_ask is None or current_ask > ceiling:
            return entry_order  # price left the cap (or no fresh quote) — caller cancels & skips

        try:
            modified = self.order_client.modify_order(
                entry_order.order_id, price=ceiling, variety=self.live_config.order_variety
            )
        except Exception as exc:
            logger.warning(
                "Entry modify to ceiling failed session_id={} symbol={} order_id={}: {}",
                self.session_id, signal.symbol, entry_order.order_id, exc,
            )
            modified = None

        if modified is not None:
            self._state.record(entry_state_key, {
                "role": "ENTRY", "order_id": modified.order_id, "status": modified.status,
                "symbol": signal.symbol, "exchange": self.strategy_config.exchange,
                "order_type": "LIMIT", "side": Side.BUY.value, "quantity": entry_order.quantity,
                "price": ceiling, "trigger_price": None,
            })
            self.audit.log_trade(
                self._signal_row(signal, token, "ENTRY_REPRICED", f"Entry limit raised to ceiling {ceiling:.2f}", entry_cap, tick, modified)
            )
            if self._has_entry_fill(modified) and modified.is_success:
                return modified
            return self._wait_for_terminal_order(modified, self.live_config.entry_order_timeout_seconds) or modified

        # Fallback: verified cancel (reuse a racing fill) then place a fresh limit at the ceiling.
        cancelled = self._cancel_entry_order_verified(entry_order, entry_context)
        if self._has_entry_fill(cancelled):
            return cancelled
        new_request = self._entry_request(signal, entry_order.quantity, ceiling)
        new_order = self._place_order_idempotent("ENTRY", entry_state_key, new_request, "Entry re-placed at ceiling", entry_context)
        if new_order is None:
            return cancelled
        self.audit.log_trade(
            self._signal_row(signal, token, "ENTRY_REPLACED", f"Entry re-placed at ceiling {ceiling:.2f}", entry_cap, tick, new_order)
        )
        return self._wait_for_terminal_order(new_order, self.live_config.entry_order_timeout_seconds) or new_order

    def _activate_filled_entry(
        self,
        signal: Signal,
        token: int,
        entry_order: OrderSnapshot,
        tick: MarketTick,
        entry_cap: float,
        checks: int,
        requested_quantity: int,
        entry_state_key: str,
        partial: bool = False,
    ) -> LiveExecutionResult:
        filled_quantity = self._entry_filled_quantity(entry_order, requested_quantity)
        persisted_entry = self._state.get(entry_state_key)
        trade = self._open_trade(
            signal,
            filled_quantity,
            entry_order,
            tick,
            entry_cap,
            trade_id=str(persisted_entry.get("trade_id") or "") or None,
        )
        self.active_trade = trade
        self._state.record(
            entry_state_key,
            {
                "role": "ENTRY",
                "trade_id": trade.trade_id,
                "order_id": entry_order.order_id,
                "status": entry_order.status,
                "symbol": trade.symbol,
                "quantity": filled_quantity,
                "average_price": entry_order.average_price,
            },
        )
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
        # Dual-target needs the full two-lot entry to have filled before it can scale
        # out one lot. If only part of the entry filled, fall back to a single target
        # for whatever filled, so we never rest a scale order we can't cover.
        scale_qty = int(trade.metadata.get("scale_out_qty", 0))
        if scale_qty > 0 and filled_quantity < 2 * scale_qty:
            logger.warning(
                "Dual-target entry only partially filled session_id={} trade_id={} filled={} expected={}; disabling scale-out",
                self.session_id, trade.trade_id, filled_quantity, 2 * scale_qty,
            )
            trade.metadata["scale_out_qty"] = 0
            scale_qty = 0

        if scale_qty > 0:
            target_order = self._place_dual_target_orders(trade, token, scale_qty)
        else:
            target_order = self._place_confirmed_target(
                trade, token, quantity=trade.quantity, price=trade.target,
                role="TARGET", state_role="TARGET", reason="Target limit order placed",
            )
            trade.metadata["target_order_id"] = target_order.order_id if target_order else ""
            if self.live_config.place_target_order and target_order is None:
                self._market_out_and_close(trade, token, "Target limit not confirmed within wait; flattened at market")

        # If the target could not be placed, the position was flattened at market above.
        if not trade.is_open:
            self.active_trade = None
            self.audit.log_trade(
                self._trade_row(trade, token, "ENTRY_FLATTENED", "Target limit could not be placed; position squared off at market", tick, entry_order=entry_order)
            )
            return LiveExecutionResult(
                status="CLOSED", reason=ExitReason.MANUAL.value, trade_id=trade.trade_id, trade=trade,
                checks=checks, entry_order=entry_order, tick=tick,
            )

        stop_order = None if self.live_config.software_exit_only else self._place_stop_order(trade, token)
        trade.metadata["stop_order_id"] = stop_order.order_id if stop_order else ""
        gtt_trigger_id = self._place_gtt_stop_backup(trade, token, tick)
        trade.metadata["gtt_stop_trigger_id"] = gtt_trigger_id
        target_ready = target_order is not None or not self.live_config.place_target_order
        stop_ready = self.live_config.software_exit_only or stop_order is not None or not self.live_config.place_protective_stop
        protection_ready = target_ready and stop_ready
        if partial and self.live_config.software_exit_only:
            entry_reason = (
                "Entry partially filled; pending quantity cancelled; target submitted and software stop monitor active"
                if target_order
                else "Entry partially filled; pending quantity cancelled; software OCO exit monitor active"
            )
        elif partial:
            entry_reason = (
                "Entry partially filled; pending quantity cancelled; target/stop submitted for filled quantity"
                if protection_ready
                else "Entry partially filled; pending quantity cancelled; one or more exit orders failed, tick monitor remains active for emergency exit"
            )
        elif self.live_config.software_exit_only:
            entry_reason = (
                "Entry filled; target submitted and software stop monitor active"
                if target_order
                else "Entry filled; software OCO exit monitor active"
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
        self._persist_trade_state(trade)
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
        rebracket_dt = self._time_rebracket_datetime(trade)
        total_checks = 0

        while trade.is_open:
            if force_exit_dt is not None and self._now() >= force_exit_dt:
                return self._force_exit_trade(trade, token, total_checks)

            # Time-based re-bracket: once past the threshold without booking T1, drop the
            # target to entry+buffer and raise the stop to entry, then keep monitoring.
            if (
                rebracket_dt is not None
                and self._now() >= rebracket_dt
                and not trade.metadata.get("time_rebracket_applied")
                and not trade.metadata.get("scale_out_done", False)
            ):
                self._apply_time_rebracket(trade, token, self.tick_store.get(token))
                rebracket_dt = None
                if not trade.is_open:
                    return LiveExecutionResult(
                        status="CLOSED",
                        reason=(trade.exit_reason.value if trade.exit_reason else ExitReason.BREAKEVEN.value),
                        trade_id=trade.trade_id,
                        trade=trade,
                        checks=total_checks,
                    )

            wait_timeout = self._next_monitor_timeout(deadline, force_exit_dt, rebracket_dt)
            if wait_timeout <= 0:
                if force_exit_dt is not None and self._now() >= force_exit_dt:
                    return self._force_exit_trade(trade, token, total_checks)
                return LiveExecutionResult(status="TIMEOUT", reason="No target/stop tick before timeout", trade_id=trade.trade_id, trade=trade, checks=total_checks)

            result = self.tick_store.wait_for_match(
                token,
                lambda tick: self._exit_tick_matches(trade, tick),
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

            # Dual-target scale-out: a tick at/above R/2 (and above the stop) books the
            # first lot; the remaining lot keeps running. A tick that gapped straight to
            # the full target books T1 first, then falls through to close the runner (T2).
            if (
                self._scale_pending(trade)
                and result.tick.last_price > self._software_stop_trigger_price(trade)
                and result.tick.last_price >= float(trade.metadata["scale_out_target"])
            ):
                booked = self._book_live_partial(trade, token, result.tick)
                if result.tick.last_price < trade.target or not booked:
                    # Pure R/2 tag, or T1 not booked yet — keep monitoring (retry booking).
                    continue

            exit_reason = self._exit_reason_for_tick(trade, result.tick)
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
            reference_price = self._exit_reference_price(trade, exit_reason, result.tick)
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

            resolved_exit_reason = self._resolved_exit_reason(trade, exit_reason, exit_order)
            exit_price = exit_order.average_price if exit_order and exit_order.average_price > 0 else reference_price
            self._delete_gtt_stop_backup(trade, token, f"{resolved_exit_reason.value} exit completed", required=False)
            self._close_blended(trade, exit_price, self._now(), resolved_exit_reason, TradeStatus.CLOSED)
            self._cancel_opposite_exit_order(trade, resolved_exit_reason, token)

            if self.active_trade and self.active_trade.trade_id == trade.trade_id:
                self.active_trade = None
            self._persist_trade_state(trade)

            event_type = (
                "TARGET_HIT"
                if resolved_exit_reason == ExitReason.TARGET
                else "BREAKEVEN_HIT"
                if resolved_exit_reason == ExitReason.BREAKEVEN
                else "STOP_HIT"
            )
            self.audit.log_trade(self._trade_row(trade, token, event_type, f"{resolved_exit_reason.value} reached", result.tick, exit_order=exit_order))
            logger.info(
                "Live trade closed session_id={} trade_id={} symbol={} exit_reason={} exit_price={} pnl={} exit_order_id={}",
                self.session_id,
                trade.trade_id,
                trade.symbol,
                resolved_exit_reason.value,
                exit_price,
                trade.pnl,
                exit_order.order_id if exit_order else "",
            )
            return LiveExecutionResult(
                status="CLOSED",
                reason=resolved_exit_reason.value,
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

    # ------------------------------------------------------------------
    # Time-based re-bracket (parity with backtest)
    # ------------------------------------------------------------------

    def _time_rebracket_datetime(self, trade: Trade) -> Optional[datetime]:
        """When the time-based re-bracket fires: entry_time + time_breakeven_minutes.

        Returns None when the feature is off or the trade has no entry time.
        """
        if not bool(getattr(self.strategy_config, "time_breakeven_enabled", False)):
            return None
        entry_time = trade.entry_time
        if entry_time is None:
            return None
        minutes = float(getattr(self.strategy_config, "time_breakeven_minutes", 15.0) or 15.0)
        return to_ist(entry_time) + timedelta(minutes=minutes)

    def _time_rebracket_buffer_points(self, risk: float) -> float:
        """Buffer (points) added above entry for the reduced target — mirrors the
        backtest: breakeven_buffer_r capped at the T1 R multiple, times the risk."""
        buffer_r = float(getattr(self.strategy_config, "breakeven_buffer_r", 0.0) or 0.0)
        if buffer_r <= 0 or risk <= 0:
            return 0.0
        return min(buffer_r, self._t1_r_multiple()) * risk

    def _apply_time_rebracket(self, trade: Trade, token: int, tick: Optional[MarketTick]) -> None:
        """Re-bracket an open trade that has not booked T1 within the time threshold.

        Mirrors the backtest: the target drops to entry + buffer and the stop rises to
        entry. The resting target limit(s) are moved in place (modify one leg to the
        reduced target for the full open quantity and cancel the other, rather than
        cancelling both and re-placing), the software/GTT stop moves to entry, and the
        dual-target scale-out is dropped (T1 abandoned). The tick monitor then takes
        whichever level price reaches first.
        """
        if trade.metadata.get("time_rebracket_applied") or trade.metadata.get("scale_out_done"):
            return

        original_stop = float(trade.metadata.get("original_stop_loss") or trade.stop_loss)
        risk = abs(float(trade.entry_price) - original_stop)
        buffer_points = self._time_rebracket_buffer_points(risk)
        if trade.side == Side.BUY:
            new_target = round_to_tick(trade.entry_price + buffer_points, self.tick_size, "nearest")
        else:
            new_target = round_to_tick(trade.entry_price - buffer_points, self.tick_size, "nearest")
        new_stop = round_to_tick(trade.entry_price, self.tick_size, "nearest")
        open_qty = self._open_quantity(trade)

        # Re-bracket the resting target order(s). If a T1 fill raced us, hand back to the
        # dual-target break-even path instead of re-bracketing.
        if self._rebracket_target_orders(trade, token, new_target, open_qty, tick):
            return

        trade.metadata["original_stop_loss"] = original_stop
        trade.stop_loss = new_stop
        trade.target = new_target
        trade.metadata["breakeven_applied"] = True
        trade.metadata["breakeven_stop"] = new_stop
        trade.metadata["time_rebracket_applied"] = True
        trade.metadata["time_rebracket_target"] = new_target
        trade.metadata["scale_out_qty"] = 0  # T1 abandoned; the whole position is one bracket now

        # Resting protective stop (only when not software-exit-only): cancel + replace at entry.
        stop_order_id = str(trade.metadata.get("stop_order_id", ""))
        if stop_order_id and not self.live_config.software_exit_only and self.live_config.place_protective_stop:
            cancelled = self._cancel_order_verified(trade, stop_order_id, "STOP", token)
            if cancelled is not None and cancelled.is_success:
                exit_price = cancelled.average_price or cancelled.price or cancelled.trigger_price or new_stop
                self._close_blended(trade, exit_price, self._now(), ExitReason.BREAKEVEN, TradeStatus.CLOSED)
                if self.active_trade and self.active_trade.trade_id == trade.trade_id:
                    self.active_trade = None
                self._persist_trade_state(trade)
                self.audit.log_trade(
                    self._trade_row(trade, token, "STOP_FILLED_DURING_REBRACKET", "Protective stop filled while re-bracketing", tick, exit_order=cancelled)
                )
                return
            new_stop_order = self._place_stop_order(trade, token)
            trade.metadata["stop_order_id"] = new_stop_order.order_id if new_stop_order else ""

        self._move_gtt_stop(trade, token, tick)

        minutes = float(getattr(self.strategy_config, "time_breakeven_minutes", 15.0) or 15.0)
        self.audit.log_trade(
            self._trade_row(
                trade, token, "TIME_REBRACKET",
                f"Re-bracketed after {minutes:g} min without T1: target->{new_target:.2f}, stop->{new_stop:.2f}",
                tick,
            )
        )
        self._persist_trade_state(trade)
        logger.info(
            "Live time re-bracket applied session_id={} trade_id={} symbol={} new_target={} new_stop={} qty={}",
            self.session_id, trade.trade_id, trade.symbol, new_target, new_stop, open_qty,
        )

    def _rebracket_target_orders(
        self, trade: Trade, token: int, new_target: float, open_qty: int, tick: Optional[MarketTick]
    ) -> bool:
        """Point the resting target order(s) at the reduced target.

        Dual-target: modify T1 in place to (new_target, full open qty) and cancel T2 —
        one modify + one cancel, keeping the modified order's queue priority. Single
        target: modify it to the new price. Returns True if a T1 fill raced us (the
        caller then defers to the dual-target break-even path).
        """
        t1_id = str(trade.metadata.get("target1_order_id", ""))
        t2_id = str(trade.metadata.get("target2_order_id", ""))
        single_id = str(trade.metadata.get("target_order_id", ""))

        if t1_id and t2_id:
            t1_snap = self._get_order_snapshot(t1_id, "T1 status lookup before re-bracket")
            if t1_snap is not None and t1_snap.is_success:
                self._book_live_partial(trade, token, tick)
                return True
            self._cancel_order_verified(trade, t2_id, "TARGET2", token)
            self._modify_target_order(trade, t1_id, new_target, open_qty, "TARGET1", token)
            trade.metadata["target_order_id"] = t1_id
            trade.metadata["target1_order_id"] = ""
            trade.metadata["target2_order_id"] = ""
            return False

        if single_id:
            self._modify_target_order(trade, single_id, new_target, None, "TARGET", token)
        return False

    def _modify_target_order(
        self, trade: Trade, order_id: str, price: float, quantity: Optional[int], role: str, token: int
    ) -> None:
        if not order_id or not self.live_config.place_target_order:
            return
        try:
            modified = self.order_client.modify_order(
                order_id, price=price, quantity=quantity, variety=self.live_config.order_variety
            )
        except Exception as exc:
            logger.exception("{} order re-bracket modify failed order_id={}: {}", role, order_id, exc)
            self._log_failure(
                component="ORDER_MANAGER",
                reason=f"Could not modify {role} order for time re-bracket",
                exc=exc,
                recovery_action="Check Kite order book; the resting target may still be at the old level",
                severity="ERROR",
            )
            return
        updates: dict[str, Any] = {"price": price}
        if quantity is not None:
            updates["quantity"] = int(quantity)
        self._state.update_by_order_id(order_id, updates)
        self.audit.log_order(
            self._order_row(role, modified, f"{role} re-bracketed to {price:.2f}", context=self._trade_order_context(trade, token))
        )

    def _move_gtt_stop(self, trade: Trade, token: int, tick: Optional[MarketTick]) -> None:
        """Move the GTT stop backup to the current trade.stop_loss for the full open qty."""
        if not self.live_config.place_gtt_stop_backup or not self.live_config.software_exit_only:
            return
        state_key = self._trade_state_key(trade, "GTT_STOP")
        persisted = self._state.get(state_key)
        trigger_id = str(trade.metadata.get("gtt_stop_trigger_id") or persisted.get("trigger_id") or "")
        if not trigger_id or persisted.get("deleted"):
            return
        live_tick = tick or self.tick_store.get(token)
        if live_tick is None:
            logger.warning("No tick to move GTT stop on re-bracket trade_id={}; leaving prior GTT", trade.trade_id)
            return
        remaining = self._open_quantity(trade)
        orders = [
            {
                "exchange": self.strategy_config.exchange,
                "tradingsymbol": trade.symbol,
                "transaction_type": Side.SELL.value,
                "quantity": remaining,
                "order_type": "MARKET",
                "product": self.live_config.order_product,
            }
        ]
        try:
            modified_id = self.order_client.modify_gtt(
                trigger_id=trigger_id,
                trigger_type="single",
                symbol=trade.symbol,
                exchange=self.strategy_config.exchange,
                trigger_values=[trade.stop_loss],
                last_price=live_tick.last_price,
                orders=orders,
            )
        except Exception as exc:
            logger.exception("GTT stop move failed on re-bracket trade_id={} trigger_id={}: {}", trade.trade_id, trigger_id, exc)
            self._log_failure(
                component="GTT",
                reason="GTT stop move failed during time re-bracket",
                exc=exc,
                recovery_action="Broker-side GTT may still be at the old stop; verify and adjust manually",
                severity="ERROR",
            )
            self.audit.log_order(self._gtt_order_row(trade, token, trigger_id, "MODIFY_FAILED", f"GTT re-bracket move failed: {exc}", live_tick))
            return
        trade.metadata["gtt_stop_trigger_id"] = modified_id
        self._state.record(
            state_key,
            {"trigger_id": modified_id, "quantity": remaining, "trigger_price": trade.stop_loss, "order_type": "MARKET", "deleted": False},
        )
        self.audit.log_order(self._gtt_order_row(trade, token, modified_id, "MODIFIED", f"GTT stop moved to break-even {trade.stop_loss:.2f}", live_tick))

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

        # Dual-target: if the first lot's R/2 limit already filled, book it before
        # squaring off so the runner-lot square-off is sized to one lot, not two
        # (otherwise the market sell would oversell and flip the position short).
        if self._scale_pending(trade):
            t1_id = str(trade.metadata.get("target1_order_id", ""))
            if t1_id:
                t1_snap = self._get_order_snapshot(t1_id, "T1 status lookup at force-exit")
                if t1_snap is not None and t1_snap.is_success:
                    self._book_live_partial(trade, token, tick)

        gtt_stop_order = self._completed_gtt_stop_order(trade)
        if gtt_stop_order is not None:
            if gtt_stop_order.is_success:
                self._close_blended(trade, gtt_stop_order.average_price or gtt_stop_order.price, self._now(), ExitReason.STOP_LOSS, TradeStatus.CLOSED)
                if self.active_trade and self.active_trade.trade_id == trade.trade_id:
                    self.active_trade = None
                self._persist_trade_state(trade)
                self.audit.log_trade(
                    self._trade_row(trade, token, "FORCE_EXIT_SKIPPED", "GTT stop order already completed before force-exit", tick, exit_order=gtt_stop_order)
                )
                return LiveExecutionResult(status="CLOSED", reason=ExitReason.STOP_LOSS.value, trade_id=trade.trade_id, trade=trade, checks=total_checks, exit_order=gtt_stop_order, tick=tick)
            reason = "Force-exit blocked because GTT stop sell is already pending; manual broker reconciliation required"
            self.audit.log_trade(self._trade_row(trade, token, "FORCE_EXIT_PENDING", reason, tick, exit_order=gtt_stop_order))
            return LiveExecutionResult(status="EXIT_PENDING", reason=reason, trade_id=trade.trade_id, trade=trade, checks=total_checks, exit_order=gtt_stop_order, tick=tick)

        if not self._delete_gtt_stop_backup(trade, token, "Force-exit requested", required=True):
            reason = "Force-exit blocked because GTT stop backup could not be deleted; manual square-off required"
            self.audit.log_trade(self._trade_row(trade, token, "FORCE_EXIT_PENDING", reason, tick))
            return LiveExecutionResult(status="EXIT_PENDING", reason=reason, trade_id=trade.trade_id, trade=trade, checks=total_checks, tick=tick)

        already_filled = self._cancel_protective_orders(trade, token)
        if already_filled is not None and already_filled.is_success:
            exit_reason = (
                ExitReason.TARGET
                if str(already_filled.order_id) == str(trade.metadata.get("target_order_id", ""))
                else ExitReason.STOP_LOSS
            )
            exit_price = already_filled.average_price if already_filled.average_price > 0 else reference_price
            self._close_blended(trade, exit_price, self._now(), exit_reason, TradeStatus.CLOSED)
            if self.active_trade and self.active_trade.trade_id == trade.trade_id:
                self.active_trade = None
            self._persist_trade_state(trade)
            self.audit.log_trade(
                self._trade_row(trade, token, "FORCE_EXIT_SKIPPED", "Protective order already filled at cutoff", tick, exit_order=already_filled)
            )
            return LiveExecutionResult(status="CLOSED", reason=exit_reason.value, trade_id=trade.trade_id, trade=trade, checks=total_checks, exit_order=already_filled, tick=tick)

        request = OrderRequest(
            symbol=trade.symbol,
            exchange=self.strategy_config.exchange,
            side=Side.SELL,
            order_type="MARKET",
            quantity=self._open_quantity(trade),
            product=self.live_config.order_product,
            variety=self.live_config.order_variety,
            validity=self.live_config.order_validity,
            market_protection=self.live_config.market_protection_percent,
            tag=self._tag("FEX"),
        )
        context = self._trade_order_context(trade, token, tick)
        attempts = max(1, self.live_config.force_exit_max_attempts)
        resolved: Optional[OrderSnapshot] = None
        for attempt in range(1, attempts + 1):
            exit_order = self._place_order_idempotent(
                "FORCE_EXIT",
                self._trade_state_key(trade, "FORCE_EXIT"),
                request,
                "Force-exit market square-off placed",
                context,
            )
            resolved = self._wait_for_terminal_order(exit_order, self.live_config.exit_timeout_seconds) if exit_order else None
            resolved = resolved or exit_order
            if resolved is not None and resolved.is_success:
                break
            if attempt < attempts:
                logger.warning(
                    "Force-exit attempt {} of {} did not complete session_id={} trade_id={} order_id={} status={}; retrying",
                    attempt,
                    attempts,
                    self.session_id,
                    trade.trade_id,
                    resolved.order_id if resolved else "",
                    resolved.status if resolved else "",
                )
                # Idempotency reuses an open order and re-places a failed one, so retrying
                # never double-sells; a rejected square-off simply gets another attempt.
                self.audit.log_trade(
                    self._trade_row(
                        trade,
                        token,
                        "FORCE_EXIT_RETRY",
                        f"Force-exit attempt {attempt} of {attempts} did not complete; retrying square-off",
                        tick,
                        exit_order=resolved,
                    )
                )
                sleep(self.live_config.exit_retry_delay_seconds)
        if resolved is None or not resolved.is_success:
            reason = (
                f"Force-exit market order did not complete after {attempts} attempt(s); "
                "manual square-off required before market close"
            )
            trade.metadata["force_exit_pending"] = True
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
        self._close_blended(trade, exit_price, self._now(), ExitReason.FORCE_EXIT, TradeStatus.CLOSED)
        if self.active_trade and self.active_trade.trade_id == trade.trade_id:
            self.active_trade = None
        self._persist_trade_state(trade)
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
        """Cancel resting target(s)/stop before a market square-off.

        Returns a protective order that is already COMPLETE so the caller does not
        place a duplicate sell. A booked dual-target first lot (T1) is *not* a full
        exit, so it never counts as ``already_filled`` — the runner lot still needs
        squaring off.
        """
        already_filled: Optional[OrderSnapshot] = None
        seen: set[str] = set()
        for role, key in (
            ("TARGET1", "target1_order_id"),
            ("TARGET2", "target2_order_id"),
            ("TARGET", "target_order_id"),
            ("STOP", "stop_order_id"),
        ):
            order_id = str(trade.metadata.get(key, ""))
            if not order_id or order_id in seen:
                continue
            seen.add(order_id)
            current = self._get_order_snapshot(order_id, f"{role} order status lookup failed before force-exit")
            if current is not None and current.is_success:
                if role != "TARGET1":
                    already_filled = already_filled or current
                continue
            if current is not None and current.is_failed:
                continue
            cancelled = self._cancel_order_verified(trade, order_id, role, token)
            if cancelled is not None and cancelled.is_success and role != "TARGET1":
                already_filled = already_filled or cancelled
        return already_filled

    def _cancel_order_verified(self, trade: Trade, order_id: str, role: str, instrument_token: int) -> Optional[OrderSnapshot]:
        """Cancel an order and re-check its status, surfacing a fill that raced the cancel."""
        context = self._trade_order_context(trade, instrument_token)
        cancelled: Optional[OrderSnapshot] = None
        try:
            cancelled = self.order_client.cancel_order(order_id, self.live_config.order_variety)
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
        snapshot = verified or cancelled or OrderSnapshot(order_id=order_id, status="CANCELLED")
        if snapshot.is_success:
            return self._report_fill_during_cancel(role, snapshot)
        self._state.update_by_order_id(order_id, {"status": snapshot.normalized_status or "CANCELLED"})
        self.audit.log_order(self._order_row(role, snapshot, f"{role} order cancelled", context=context))
        return snapshot

    def _exit_tick_matches(self, trade: Trade, tick: MarketTick) -> bool:
        if tick.last_price >= trade.target or tick.last_price <= self._software_stop_trigger_price(trade):
            return True
        # Wake the monitor at R/2 so the first lot can be scaled out while the runner stays open.
        return self._scale_pending(trade) and tick.last_price >= float(trade.metadata["scale_out_target"])

    def _market_sell(self, trade: Trade, token: int, quantity: int, role: str, reason: str) -> Optional[OrderSnapshot]:
        """Place an idempotent protected MARKET sell for ``quantity`` and wait for terminal status."""
        request = OrderRequest(
            symbol=trade.symbol,
            exchange=self.strategy_config.exchange,
            side=Side.SELL,
            order_type="MARKET",
            quantity=quantity,
            product=self.live_config.order_product,
            variety=self.live_config.order_variety,
            validity=self.live_config.order_validity,
            market_protection=self.live_config.market_protection_percent,
            tag=self._tag(role[:3]),
        )
        order = self._place_order_idempotent(role, self._trade_state_key(trade, role), request, reason, self._trade_order_context(trade, token))
        if order is None:
            return None
        return self._wait_for_terminal_order(order, self.live_config.exit_timeout_seconds) or order

    def _book_live_partial(self, trade: Trade, token: int, tick: MarketTick) -> bool:
        """Book the first lot at R/2 and keep the runner lot open. Returns True if booked.

        Prefers the resting T1 limit's fill; if T1 has not filled it cancels T1 and
        sells the lot at market so the partial is never dropped. On success it records
        the realised partial PnL (mirroring the backtest blend) and shrinks the GTT
        stop backup to the remaining lot.
        """
        scale_qty = int(trade.metadata.get("scale_out_qty", 0))
        if scale_qty <= 0 or trade.metadata.get("scale_out_done"):
            return True

        t1_id = str(trade.metadata.get("target1_order_id", ""))
        fill: Optional[OrderSnapshot] = None
        if t1_id:
            snap = self._get_order_snapshot(t1_id, "T1 status lookup for partial booking")
            if snap is not None:
                snap = self._wait_for_terminal_order(snap, self.live_config.exit_timeout_seconds) or snap
                if snap.is_success:
                    fill = snap
                elif not snap.is_terminal:
                    cancelled = self._cancel_order_verified(trade, t1_id, "TARGET1", token)
                    if cancelled is not None and cancelled.is_success:
                        fill = cancelled

        if fill is None or not fill.is_success:
            fill = self._market_sell(trade, token, scale_qty, "PARTIAL", "Scale-out first lot market sell (T1 unfilled)")

        if fill is None or not fill.is_success:
            self.audit.log_failure(
                {
                    "event_time": self._now(),
                    "session_id": self.session_id,
                    "mode": self.strategy_config.mode.value,
                    "component": "ORDER_MANAGER",
                    "severity": "CRITICAL",
                    "reason": "Dual-target first lot could not be booked at R/2",
                    "exception_type": "",
                    "message": f"trade_id={trade.trade_id} scale_qty={scale_qty} t1_order_id={t1_id}",
                    "recovery_action": "Check Kite order book/positions; the runner lot is still monitored for target/stop",
                }
            )
            return False

        fill_price = fill.average_price if fill.average_price > 0 else float(trade.metadata["scale_out_target"])
        pnl = (fill_price - trade.entry_price) * scale_qty if trade.side == Side.BUY else (trade.entry_price - fill_price) * scale_qty
        trade.metadata["scale_out_done"] = True
        trade.metadata["partial_pnl"] = pnl
        trade.metadata["partial_exit_price"] = fill_price
        trade.metadata["partial_exit_time"] = self._now()
        trade.metadata["partial_order_id"] = fill.order_id
        logger.info(
            "Live partial booked session_id={} trade_id={} symbol={} qty={} price={} pnl={} order_id={}",
            self.session_id, trade.trade_id, trade.symbol, scale_qty, fill_price, pnl, fill.order_id,
        )
        self._apply_breakeven_after_partial(trade, token, tick)
        if trade.is_open:
            self._reduce_gtt_after_partial(trade, token, tick)
        self.audit.log_trade(self._trade_row(trade, token, "PARTIAL_BOOKED", f"Scale-out first lot booked at {fill_price:.2f}", tick, exit_order=fill))
        self._persist_trade_state(trade)
        return True

    def _apply_breakeven_after_partial(self, trade: Trade, token: int, tick: Optional[MarketTick]) -> None:
        """Move the runner lot's stop to break-even after the first lot books."""
        if not trade.metadata.get("breakeven_on_partial") or trade.metadata.get("breakeven_applied"):
            return

        original_stop = float(trade.stop_loss)
        buffer_r = float(trade.metadata.get("breakeven_buffer_r", 0.0) or 0.0)
        risk = abs(float(trade.entry_price) - original_stop)
        buffer_points = buffer_r * risk
        target_t1 = float(trade.metadata["scale_out_target"])
        if trade.side == Side.BUY:
            be_stop = min(float(trade.entry_price) + buffer_points, target_t1)
        else:
            be_stop = max(float(trade.entry_price) - buffer_points, target_t1)
        be_stop = round_to_tick(be_stop, self.tick_size, "nearest")

        trade.metadata["original_stop_loss"] = original_stop
        trade.stop_loss = be_stop
        trade.metadata["breakeven_applied"] = True
        trade.metadata["breakeven_stop"] = be_stop

        stop_order_id = str(trade.metadata.get("stop_order_id", ""))
        if stop_order_id and not self.live_config.software_exit_only and self.live_config.place_protective_stop:
            cancelled = self._cancel_order_verified(trade, stop_order_id, "STOP", token)
            if cancelled is not None and cancelled.is_success:
                exit_price = cancelled.average_price or cancelled.price or cancelled.trigger_price or original_stop
                self._close_blended(trade, exit_price, self._now(), ExitReason.STOP_LOSS, TradeStatus.CLOSED)
                if self.active_trade and self.active_trade.trade_id == trade.trade_id:
                    self.active_trade = None
                self.audit.log_trade(
                    self._trade_row(
                        trade,
                        token,
                        "STOP_FILLED_DURING_BREAKEVEN_MOVE",
                        "Protective stop filled while moving runner stop to break-even",
                        tick,
                        exit_order=cancelled,
                    )
                )
                self._persist_trade_state(trade)
                return
            if cancelled is None:
                self._log_failure(
                    component="ORDER_MANAGER",
                    reason="Could not verify protective stop cancellation before break-even replacement",
                    exc=RuntimeError("Protective stop cancellation was not verified"),
                    recovery_action="Check Kite order book before placing any manual order; avoid duplicate stop sell",
                    severity="CRITICAL",
                )
                return
            new_stop = self._place_stop_order(trade, token)
            trade.metadata["stop_order_id"] = new_stop.order_id if new_stop else ""

        self.audit.log_trade(
            self._trade_row(
                trade,
                token,
                "STOP_MOVED_BREAKEVEN",
                f"Stop moved to break-even {be_stop:.2f} after scale-out",
                tick,
            )
        )
        self._persist_trade_state(trade)

    def _exit_reason_for_tick(self, trade: Trade, tick: MarketTick) -> ExitReason:
        if tick.last_price >= trade.target:
            return ExitReason.TARGET
        return ExitReason.BREAKEVEN if trade.metadata.get("breakeven_applied") else ExitReason.STOP_LOSS

    def _exit_reference_price(self, trade: Trade, reason: ExitReason, tick: MarketTick) -> float:
        if reason == ExitReason.TARGET:
            return trade.target
        if self.live_config.software_exit_only:
            return self._software_stop_exit_price(trade)
        return tick.executable_sell_price if tick.executable_sell_price > 0 else trade.stop_loss

    def _software_stop_trigger_price(self, trade: Trade) -> float:
        if not self.live_config.software_exit_only:
            return trade.stop_loss
        return trade.stop_loss + abs(self.live_config.software_stop_buffer_points)

    def _software_stop_exit_price(self, trade: Trade) -> float:
        return round_to_tick(trade.stop_loss + self.live_config.software_stop_buffer_points, self.tick_size, "nearest")

    def _stop_exit_should_escalate_to_market(self, trade: Trade, reason: ExitReason) -> bool:
        """A software stop escalates from LIMIT to MARKET once it has retried the
        fixed stop-limit ``stop_limit_retries_before_market`` times without filling
        (a gap-down leaves the limit unfillable). Only applies to software stops."""
        if reason not in {ExitReason.STOP_LOSS, ExitReason.BREAKEVEN} or not self.live_config.software_exit_only:
            return False
        attempts = int(trade.metadata.get("stop_limit_attempts", 0))
        return attempts >= self.live_config.stop_limit_retries_before_market

    def _resolved_exit_reason(self, trade: Trade, requested_reason: ExitReason, exit_order: OrderSnapshot) -> ExitReason:
        target_order_id = str(trade.metadata.get("target_order_id", ""))
        if requested_reason in {ExitReason.STOP_LOSS, ExitReason.BREAKEVEN} and target_order_id and str(exit_order.order_id) == target_order_id:
            return ExitReason.TARGET
        return requested_reason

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

    def _dual_target_enabled(self) -> bool:
        return bool(getattr(self.strategy_config, "dual_target", False))

    def _risk_exceeds_dual_target_cap(self, signal: Signal) -> bool:
        """True when the dual-target risk cap is on and this signal's risk is too wide.

        Risk is the planned stop distance in points (entry - stop), matching the
        backtest's ``BacktestEngine._risk_exceeds_dual_target_cap``. When it exceeds
        the configured threshold the entry is taken as a single lot instead of the
        two-lot scale-out, so the resting sell quantity always matches the buy. A
        non-positive threshold leaves dual target unchanged.
        """
        if not bool(getattr(self.strategy_config, "dual_target_risk_cap_enabled", False)):
            return False
        threshold = float(getattr(self.strategy_config, "dual_target_max_risk_points", 0.0) or 0.0)
        if threshold <= 0:
            return False
        risk_points = float(signal.entry_price - signal.stop_loss)
        return risk_points > threshold

    def _t1_r_multiple(self) -> float:
        """R multiple at which the first lot (T1) books. 0 -> auto = RR/2; capped at RR.
        Mirrors the backtest BacktestEngine._t1_r_multiple."""
        rr = float(self.strategy_config.risk_reward)
        t1_r = float(getattr(self.strategy_config, "dual_target_t1_r", 0.0) or 0.0)
        if t1_r <= 0:
            return rr / 2.0
        return min(t1_r, rr)

    def _apply_scale_out_plan(self, signal: Signal, base_quantity: int) -> tuple[Signal, int]:
        """Double the order quantity and stamp scale-out metadata when dual-target is on.

        Mirrors the backtest ``_entry_with_scale_out``: two lots share one stop, the
        first lot books at R/2 and the second rides to the full target. When the
        break-even add-on is enabled, the runner stop moves only after the first
        lot is booked.
        """
        if not self._dual_target_enabled() or base_quantity <= 0:
            return signal, base_quantity
        if self._risk_exceeds_dual_target_cap(signal):
            return signal, base_quantity
        rr = float(self.strategy_config.risk_reward)
        t1_fraction = (self._t1_r_multiple() / rr) if rr > 0 else 0.5
        t1_target = round_to_tick(
            signal.entry_price + t1_fraction * (signal.target - signal.entry_price), self.tick_size, "nearest"
        )
        scaled = replace(
            signal,
            metadata={
                **signal.metadata,
                "scale_out_target": t1_target,
                "scale_out_qty": base_quantity,
                "scale_out_done": False,
                "breakeven_on_partial": bool(getattr(self.strategy_config, "dual_target_breakeven", False)),
                "breakeven_buffer_r": float(getattr(self.strategy_config, "breakeven_buffer_r", 0.0) or 0.0),
            },
        )
        return scaled, base_quantity * 2

    def _scale_pending(self, trade: Trade) -> bool:
        return int(trade.metadata.get("scale_out_qty", 0)) > 0 and not trade.metadata.get("scale_out_done", False)

    def _open_quantity(self, trade: Trade) -> int:
        """Quantity still open: full size until the first lot books, then the remainder."""
        scale_qty = int(trade.metadata.get("scale_out_qty", 0))
        if scale_qty > 0 and trade.metadata.get("scale_out_done"):
            return trade.quantity - scale_qty
        return trade.quantity

    def _close_blended(
        self,
        trade: Trade,
        raw_exit_price: float,
        exit_time: datetime,
        reason: ExitReason,
        status: TradeStatus = TradeStatus.CLOSED,
    ) -> None:
        """Close folding in any booked partial, mirroring the backtest blend.

        The Trade carries its full (two-lot) quantity, so to keep
        ``pnl = (exit - entry) * quantity`` consistent we close at a blended price
        ``entry + total_pnl / quantity``. With no partial booked this equals
        ``raw_exit_price`` exactly, so single-target trades are unaffected.
        """
        partial_pnl = float(trade.metadata.get("partial_pnl", 0.0))
        scaled_qty = int(trade.metadata.get("scale_out_qty", 0)) if trade.metadata.get("scale_out_done") else 0
        remaining_qty = trade.quantity - scaled_qty
        if trade.side == Side.BUY:
            remaining_pnl = (raw_exit_price - trade.entry_price) * remaining_qty
        else:
            remaining_pnl = (trade.entry_price - raw_exit_price) * remaining_qty
        total_pnl = partial_pnl + remaining_pnl
        if trade.quantity:
            offset = total_pnl / trade.quantity
            blended = trade.entry_price + offset if trade.side == Side.BUY else trade.entry_price - offset
        else:
            blended = raw_exit_price
        trade.metadata["final_exit_price"] = raw_exit_price
        trade.close_trade(blended, exit_time, reason, status)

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

    def _entry_state_key(self, signal: Signal) -> str:
        return "|".join(
            [
                "ENTRY",
                self.session_id,
                signal.symbol,
                signal.timestamp.isoformat(),
                f"{signal.entry_price:.4f}",
                f"{signal.stop_loss:.4f}",
                f"{signal.target:.4f}",
            ]
        )

    def _trade_state_key(self, trade: Trade, role: str) -> str:
        return "|".join([role, self.session_id, trade.trade_id, trade.symbol])

    def _persist_trade_state(self, trade: Trade) -> None:
        self._state.record(
            self._trade_state_key(trade, "TRADE"),
            {
                "trade_id": trade.trade_id,
                "symbol": trade.symbol,
                "status": trade.status.value,
                "entry_price": trade.entry_price,
                "exit_price": trade.exit_price,
                "quantity": trade.quantity,
                "entry_order_id": trade.metadata.get("entry_order_id", ""),
                "target_order_id": trade.metadata.get("target_order_id", ""),
                "target1_order_id": trade.metadata.get("target1_order_id", ""),
                "target2_order_id": trade.metadata.get("target2_order_id", ""),
                "stop_order_id": trade.metadata.get("stop_order_id", ""),
                "gtt_stop_trigger_id": trade.metadata.get("gtt_stop_trigger_id", ""),
                "scale_out_qty": int(trade.metadata.get("scale_out_qty", 0)),
                "scale_out_done": bool(trade.metadata.get("scale_out_done", False)),
                "partial_pnl": float(trade.metadata.get("partial_pnl", 0.0)),
                "exit_reason": trade.exit_reason.value if trade.exit_reason else "",
            },
        )

    def _place_target_order(
        self,
        trade: Trade,
        instrument_token: int,
        *,
        quantity: Optional[int] = None,
        price: Optional[float] = None,
        role: str = "TARGET",
        state_role: str = "TARGET",
        reason: str = "Target limit order placed",
    ) -> Optional[OrderSnapshot]:
        if not self.live_config.place_target_order:
            return None
        request = OrderRequest(
            symbol=trade.symbol,
            exchange=self.strategy_config.exchange,
            side=Side.SELL,
            order_type="LIMIT",
            quantity=quantity if quantity is not None else trade.quantity,
            product=self.live_config.order_product,
            variety=self.live_config.order_variety,
            validity=self.live_config.order_validity,
            price=price if price is not None else trade.target,
            tag=self._tag("TGT"),
        )
        return self._place_order_idempotent(
            role,
            self._trade_state_key(trade, state_role),
            request,
            reason,
            self._trade_order_context(trade, instrument_token),
        )

    def _place_dual_target_orders(self, trade: Trade, instrument_token: int, scale_qty: int) -> Optional[OrderSnapshot]:
        """Rest two target limits: T1 for the first lot at R/2, T2 for the remainder at full target.

        ``target_order_id`` points at T2 (the final target) so the existing monitor /
        force-exit machinery treats T2 as "the" target; ``target1_order_id`` /
        ``target2_order_id`` track the legs explicitly. Returns the T2 snapshot (the
        order whose fill closes the trade).
        """
        half_target = float(trade.metadata["scale_out_target"])
        remaining_qty = trade.quantity - scale_qty
        target1 = self._place_confirmed_target(
            trade, instrument_token,
            quantity=scale_qty, price=half_target,
            role="TARGET1", state_role="TARGET1",
            reason=f"Scale-out target (R/2 @ {half_target:.2f}) limit placed",
        )
        target2 = self._place_confirmed_target(
            trade, instrument_token,
            quantity=remaining_qty, price=trade.target,
            role="TARGET2", state_role="TARGET2",
            reason="Runner target (full) limit placed",
        )
        trade.metadata["target1_order_id"] = target1.order_id if target1 else ""
        trade.metadata["target2_order_id"] = target2.order_id if target2 else ""
        trade.metadata["target_order_id"] = target2.order_id if target2 else ""
        if self.live_config.place_target_order and (target1 is None or target2 is None):
            self._market_out_and_close(trade, instrument_token, "Target limit(s) not confirmed within wait; flattened at market")
            return None
        return target2

    def _place_confirmed_target(
        self,
        trade: Trade,
        instrument_token: int,
        *,
        quantity: int,
        price: float,
        role: str,
        state_role: str,
        reason: str,
    ) -> Optional[OrderSnapshot]:
        """Place a resting target LIMIT and confirm it exists within the wait window.

        Returns the snapshot once the broker shows the order resting/filled. If the
        order never materialises (rejected/errored) within ``target_placement_wait_seconds``
        it returns ``None`` so the caller squares the lot off at market. Returns ``None``
        immediately (no market fallback) when target placement is disabled by config.
        """
        if not self.live_config.place_target_order:
            return None
        order = self._place_target_order(
            trade, instrument_token, quantity=quantity, price=price, role=role, state_role=state_role, reason=reason
        )
        deadline = monotonic() + self.live_config.target_placement_wait_seconds
        while True:
            if order is not None and not order.is_failed:
                return order  # limit exists: resting OPEN (or already filled)
            remaining = deadline - monotonic()
            if remaining <= 0:
                logger.warning(
                    "Target limit not confirmed within {}s role={} trade_id={}; market fallback",
                    self.live_config.target_placement_wait_seconds, role, trade.trade_id,
                )
                return None
            sleep(min(0.2, remaining))
            if order is None:
                order = self._place_target_order(
                    trade, instrument_token, quantity=quantity, price=price, role=role, state_role=state_role,
                    reason=f"{reason} (retry after placement failure)",
                )
            else:
                order = self._get_order_snapshot(order.order_id, f"{role} resting-limit existence check") or order

    def _market_out_and_close(self, trade: Trade, instrument_token: int, reason_text: str) -> Optional[OrderSnapshot]:
        """Cancel any resting target legs, square the open position at market, and close.

        Used when a target limit cannot be placed: rather than hold a position with no
        take-profit, the lot is flattened at market (the user's chosen fallback).
        """
        tick = self.tick_store.get(instrument_token)
        reference_price = tick.executable_sell_price if tick and tick.executable_sell_price > 0 else trade.stop_loss
        seen: set[str] = set()
        for key, role in (("target1_order_id", "TARGET1"), ("target2_order_id", "TARGET2"), ("target_order_id", "TARGET")):
            oid = str(trade.metadata.get(key, ""))
            if not oid or oid in seen:
                continue
            seen.add(oid)
            snap = self._get_order_snapshot(oid, f"{role} status before market-out")
            if snap is not None and (snap.is_success or (snap.is_terminal and not snap.is_success)):
                continue  # already filled or already terminal — nothing to cancel
            self._cancel_order_verified(trade, oid, role, instrument_token)
        self._delete_gtt_stop_backup(trade, instrument_token, reason_text, required=False)
        exit_order = self._market_sell(trade, instrument_token, self._open_quantity(trade), role="PROT_FAIL", reason=reason_text)
        exit_price = exit_order.average_price if exit_order and exit_order.average_price > 0 else reference_price
        self._close_blended(trade, exit_price, self._now(), ExitReason.MANUAL, TradeStatus.CLOSED)
        if self.active_trade and self.active_trade.trade_id == trade.trade_id:
            self.active_trade = None
        self._persist_trade_state(trade)
        self.audit.log_trade(self._trade_row(trade, instrument_token, "PROTECTION_FAILED_EXIT", reason_text, tick, exit_order=exit_order))
        return exit_order

    def _place_stop_order(self, trade: Trade, instrument_token: int) -> Optional[OrderSnapshot]:
        if not self.live_config.place_protective_stop:
            return None
        order_type = "SL-M" if self.live_config.use_stop_market else "SL"
        request = OrderRequest(
            symbol=trade.symbol,
            exchange=self.strategy_config.exchange,
            side=Side.SELL,
            order_type=order_type,
            quantity=self._open_quantity(trade),
            product=self.live_config.order_product,
            variety=self.live_config.order_variety,
            validity=self.live_config.order_validity,
            price=trade.stop_loss if order_type == "SL" else None,
            trigger_price=trade.stop_loss,
            market_protection=self.live_config.market_protection_percent if order_type == "SL-M" else None,
            tag=self._tag("STP"),
        )
        return self._place_order_idempotent(
            "STOP",
            self._trade_state_key(trade, "STOP"),
            request,
            "Protective stop order placed",
            self._trade_order_context(trade, instrument_token),
        )

    def _resolve_exit_order(
        self,
        trade: Trade,
        reason: ExitReason,
        order_id: str,
        reference_price: float,
        instrument_token: int,
    ) -> Optional[OrderSnapshot]:
        context = self._trade_order_context(trade, instrument_token)
        protective_exit = reason in {ExitReason.STOP_LOSS, ExitReason.BREAKEVEN}
        if protective_exit and not order_id:
            gtt_fill = self._completed_gtt_stop_order(trade)
            if gtt_fill is not None:
                self.audit.log_order(self._order_row("GTT_STOP", gtt_fill, "GTT stop backup already completed; reusing broker fill", context=context))
                return gtt_fill
            if not self._delete_gtt_stop_backup(trade, instrument_token, "Software stop exit requested", required=True):
                return None
            can_place_stop_exit, target_fill = self._cancel_target_before_software_stop(trade, instrument_token)
            if target_fill is not None and target_fill.is_success:
                return target_fill
            if not can_place_stop_exit:
                return None

        if reason == ExitReason.TARGET:
            gtt_stop_order = self._completed_gtt_stop_order(trade)
            if gtt_stop_order is not None:
                self.audit.log_order(
                    self._order_row("GTT_STOP", gtt_stop_order, "GTT stop backup already triggered; not placing target fallback sell", context=context)
                )
                return gtt_stop_order

        if not order_id:
            active_exit = self._resolve_active_software_exit_order(trade, reason, instrument_token)
            if active_exit is not None and active_exit.is_success:
                return active_exit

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
                    if post_cancel is None or not post_cancel.is_terminal:
                        return None

        if reason == ExitReason.TARGET and self.live_config.software_exit_only:
            if not self._delete_gtt_stop_backup(trade, instrument_token, "Software target fallback exit requested", required=True):
                return None

        # A software stop normally rests a LIMIT at stop + buffer. That limit can't
        # fill in a fast gap-down (bid below the limit), so after a few unfilled
        # retries we escalate to a protected MARKET sell to guarantee the exit near
        # the real price instead of resting until the 15:15 square-off.
        stop_attempts = int(trade.metadata.get("stop_limit_attempts", 0))
        escalate_stop_to_market = self._stop_exit_should_escalate_to_market(trade, reason)
        stop_limit_exit = (
            self.live_config.software_exit_only
            and protective_exit
            and not escalate_stop_to_market
        )
        if protective_exit:
            # Clear any resting target/T1 SELL before placing the stop SELL so the broker
            # never sees more sells than the open long (which it rejects as a margin short).
            # Runs on the escalation/MARKET path and every retry, not just the first attempt.
            self._cancel_resting_protective_sells(
                trade, instrument_token, exclude_order_id=str(trade.metadata.get("active_exit_order_id", ""))
            )
        request = OrderRequest(
            symbol=trade.symbol,
            exchange=self.strategy_config.exchange,
            side=Side.SELL,
            order_type="LIMIT" if stop_limit_exit else "MARKET",
            quantity=self._open_quantity(trade),
            product=self.live_config.order_product,
            variety=self.live_config.order_variety,
            validity=self.live_config.order_validity,
            price=reference_price if stop_limit_exit else None,
            market_protection=self.live_config.market_protection_percent,
            tag=self._tag("EXT"),
        )
        if escalate_stop_to_market:
            exit_description = f"Software stop escalated to MARKET after {stop_attempts} unfilled limit retries"
        elif stop_limit_exit:
            exit_description = "Software stop replacement limit placed"
        else:
            exit_description = "Emergency market exit placed"
        emergency = self._place_order_idempotent(
            reason.value,
            self._trade_state_key(trade, reason.value),
            request,
            exit_description,
            context,
        )
        if emergency is None:
            return None
        trade.metadata["active_exit_order_id"] = emergency.order_id
        trade.metadata["active_exit_reason"] = reason.value
        resolved = self._wait_for_terminal_order(emergency, self.live_config.exit_timeout_seconds) or emergency
        if not resolved.is_terminal:
            cancelled = self._cancel_stale_exit_order(trade, resolved, reason, instrument_token)
            trade.metadata.pop("active_exit_order_id", None)
            trade.metadata.pop("active_exit_reason", None)
            if stop_limit_exit:
                # Count only unfilled stop-LIMIT retries; once escalated to MARKET we stop counting.
                trade.metadata["stop_limit_attempts"] = stop_attempts + 1
            if cancelled is not None:
                return cancelled
            return resolved

        trade.metadata.pop("active_exit_order_id", None)
        trade.metadata.pop("active_exit_reason", None)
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

    def _reduce_gtt_after_partial(self, trade: Trade, instrument_token: int, tick: Optional[MarketTick]) -> None:
        """Shrink the broker-side GTT stop backup to the remaining lot after T1 books.

        Done as a single in-place ``modify_gtt`` (keeps the same trigger id, one broker
        round-trip, one audit row) rather than delete + re-place, so the broker-side net
        stays flat with the open position without churning the trigger.
        """
        if not self.live_config.place_gtt_stop_backup or not self.live_config.software_exit_only:
            return
        state_key = self._trade_state_key(trade, "GTT_STOP")
        persisted = self._state.get(state_key)
        trigger_id = str(trade.metadata.get("gtt_stop_trigger_id") or persisted.get("trigger_id") or "")
        if not trigger_id or persisted.get("deleted"):
            return
        live_tick = tick or self.tick_store.get(instrument_token)
        if live_tick is None:
            logger.warning(
                "No tick to modify reduced GTT after partial trade_id={}; leaving prior GTT until next exit",
                trade.trade_id,
            )
            return
        remaining = self._open_quantity(trade)
        orders = [
            {
                "exchange": self.strategy_config.exchange,
                "tradingsymbol": trade.symbol,
                "transaction_type": Side.SELL.value,
                "quantity": remaining,
                "order_type": "MARKET",
                "product": self.live_config.order_product,
            }
        ]
        try:
            modified_id = self.order_client.modify_gtt(
                trigger_id=trigger_id,
                trigger_type="single",
                symbol=trade.symbol,
                exchange=self.strategy_config.exchange,
                trigger_values=[trade.stop_loss],
                last_price=live_tick.last_price,
                orders=orders,
            )
        except Exception as exc:
            logger.exception("GTT stop reduce-modify failed trade_id={} trigger_id={}: {}", trade.trade_id, trigger_id, exc)
            self._log_failure(
                component="GTT",
                reason="GTT stop reduce-modify failed after scale-out",
                exc=exc,
                recovery_action="Broker-side GTT may still cover the original two lots; verify and reduce manually",
                severity="ERROR",
            )
            self.audit.log_order(self._gtt_order_row(trade, instrument_token, trigger_id, "MODIFY_FAILED", f"GTT reduce-modify failed: {exc}", live_tick))
            return
        trade.metadata["gtt_stop_trigger_id"] = modified_id
        self._state.record(
            state_key,
            {
                "trigger_id": modified_id,
                "quantity": remaining,
                "trigger_price": trade.stop_loss,
                "order_type": "MARKET",
                "deleted": False,
            },
        )
        self.audit.log_order(self._gtt_order_row(trade, instrument_token, modified_id, "MODIFIED", f"GTT stop reduced to {remaining} lot after scale-out", live_tick))
        self.audit.log_trade(self._trade_row(trade, instrument_token, "GTT_STOP_MODIFIED", f"GTT stop reduced to {remaining} lot after scale-out", live_tick))

    def _place_gtt_stop_backup(
        self, trade: Trade, instrument_token: int, tick: MarketTick, quantity: Optional[int] = None
    ) -> str:
        if not self.live_config.place_gtt_stop_backup or not self.live_config.software_exit_only:
            return ""
        gtt_quantity = quantity if quantity is not None else trade.quantity
        state_key = self._trade_state_key(trade, "GTT_STOP")
        existing = self._state.get(state_key)
        existing_trigger_id = str(existing.get("trigger_id") or "")
        if existing_trigger_id and not existing.get("deleted"):
            trade.metadata["gtt_stop_trigger_id"] = existing_trigger_id
            self.audit.log_order(
                self._gtt_order_row(
                    trade,
                    instrument_token,
                    existing_trigger_id,
                    "ACTIVE",
                    "GTT stop backup already exists; reusing persisted trigger",
                    tick,
                )
            )
            return existing_trigger_id

        orders = [
            {
                "exchange": self.strategy_config.exchange,
                "tradingsymbol": trade.symbol,
                "transaction_type": Side.SELL.value,
                "quantity": gtt_quantity,
                "order_type": "MARKET",
                "product": self.live_config.order_product,
            }
        ]
        try:
            trigger_id = self.order_client.place_gtt(
                trigger_type="single",
                symbol=trade.symbol,
                exchange=self.strategy_config.exchange,
                trigger_values=[trade.stop_loss],
                last_price=tick.last_price,
                orders=orders,
            )
        except Exception as exc:
            logger.exception("GTT stop backup placement failed trade_id={} symbol={}: {}", trade.trade_id, trade.symbol, exc)
            self._log_failure(
                component="GTT",
                reason="GTT stop backup placement failed",
                exc=exc,
                recovery_action="Target order may be live without broker-side stop backup; watch software exit monitor and order book",
                severity="CRITICAL",
            )
            self.audit.log_order(self._gtt_order_row(trade, instrument_token, "", "ERROR", f"GTT stop backup placement failed: {exc}", tick))
            return ""

        self._state.record(
            state_key,
            {
                "role": "GTT_STOP",
                "trade_id": trade.trade_id,
                "trigger_id": trigger_id,
                "symbol": trade.symbol,
                "exchange": self.strategy_config.exchange,
                "trigger_price": trade.stop_loss,
                "order_type": "MARKET",
                "quantity": gtt_quantity,
                "deleted": False,
            },
        )
        self.audit.log_order(self._gtt_order_row(trade, instrument_token, trigger_id, "ACTIVE", "GTT stop backup placed", tick))
        self.audit.log_trade(self._trade_row(trade, instrument_token, "GTT_STOP_PLACED", "GTT stop backup placed", tick))
        return trigger_id

    def _delete_gtt_stop_backup(self, trade: Trade, instrument_token: int, reason: str, required: bool) -> bool:
        state_key = self._trade_state_key(trade, "GTT_STOP")
        persisted = self._state.get(state_key)
        trigger_id = str(trade.metadata.get("gtt_stop_trigger_id") or persisted.get("trigger_id") or "")
        if not trigger_id or persisted.get("deleted"):
            return True
        current_gtt = self.order_client.get_gtt(trigger_id)
        if isinstance(current_gtt, Mapping) and str(current_gtt.get("status", "")).lower() in {"deleted", "cancelled", "expired", "rejected"}:
            self._state.record(state_key, {"deleted": True, "deleted_reason": f"Broker status {current_gtt.get('status')} before delete: {reason}"})
            trade.metadata["gtt_stop_trigger_id"] = ""
            self.audit.log_order(self._gtt_order_row(trade, instrument_token, trigger_id, str(current_gtt.get("status", "")).upper(), reason))
            return True
        try:
            self.order_client.delete_gtt(trigger_id)
        except Exception as exc:
            logger.exception("GTT stop backup delete failed trade_id={} trigger_id={}: {}", trade.trade_id, trigger_id, exc)
            self._log_failure(
                component="GTT",
                reason="GTT stop backup delete failed",
                exc=exc,
                recovery_action="Check Kite GTT/order book before placing another sell; avoid duplicate exit",
                severity="CRITICAL" if required else "ERROR",
            )
            self.audit.log_order(self._gtt_order_row(trade, instrument_token, trigger_id, "DELETE_FAILED", reason))
            return not required

        self._state.record(state_key, {"deleted": True, "deleted_reason": reason})
        trade.metadata["gtt_stop_trigger_id"] = ""
        self.audit.log_order(self._gtt_order_row(trade, instrument_token, trigger_id, "DELETED", reason))
        self.audit.log_trade(self._trade_row(trade, instrument_token, "GTT_STOP_DELETED", reason))
        return True

    def _completed_gtt_stop_order(self, trade: Trade) -> Optional[OrderSnapshot]:
        trigger_id = str(trade.metadata.get("gtt_stop_trigger_id") or self._state.get(self._trade_state_key(trade, "GTT_STOP")).get("trigger_id") or "")
        if not trigger_id:
            return None
        gtt = self.order_client.get_gtt(trigger_id)
        if not isinstance(gtt, Mapping) or str(gtt.get("status", "")).lower() != "triggered":
            return None
        for order in gtt.get("orders", []) or []:
            if not isinstance(order, Mapping):
                continue
            result = order.get("result")
            if not isinstance(result, Mapping):
                continue
            order_result = result.get("order_result") if isinstance(result.get("order_result"), Mapping) else {}
            status = str(order_result.get("status") or result.get("status") or "").lower()
            order_id = str(order_result.get("order_id") or result.get("order_id") or "")
            if not order_id or status in {"failed", "rejected"}:
                continue
            broker_order = self._get_order_snapshot(order_id, "GTT stop triggered order status lookup failed")
            if broker_order is not None:
                return broker_order
            return OrderSnapshot(
                order_id=order_id,
                status="PENDING",
                symbol=trade.symbol,
                exchange=self.strategy_config.exchange,
                order_type=str(order.get("order_type") or "MARKET"),
                side=Side.SELL.value,
                quantity=trade.quantity,
                filled_quantity=0,
                pending_quantity=trade.quantity,
                price=float(order.get("price") or 0.0),
                average_price=0.0,
                raw=dict(order),
            )
        return None

    def _cancel_target_before_software_stop(self, trade: Trade, instrument_token: int) -> tuple[bool, Optional[OrderSnapshot]]:
        # Dual-target: cancel T1 (scale-out) if it is still resting before placing a
        # full-size SL. Without this, open T1 (65 qty) + new SL (130 qty) = 195 total
        # sells vs 130 long → Kite sees a 65-qty net short and rejects with margin error.
        t1_order_id = str(trade.metadata.get("target1_order_id", ""))
        if t1_order_id:
            t1_snap = self._get_order_snapshot(t1_order_id, "T1 status lookup before software stop")
            if t1_snap is not None and t1_snap.is_success:
                pass  # T1 already filled (partial booked); SL qty will be sized to remainder
            elif t1_snap is None or not t1_snap.is_terminal:
                self._cancel_order_verified(trade, t1_order_id, "TARGET1", instrument_token)

        target_order_id = str(trade.metadata.get("target_order_id", ""))
        if not target_order_id:
            return True, None

        current = self._get_order_snapshot(target_order_id, "Target order status lookup before software stop failed")
        if current is not None and current.is_success:
            return False, current
        if current is not None and current.is_failed:
            return True, current

        cancelled = self._cancel_order_verified(trade, target_order_id, "TARGET", instrument_token)
        if cancelled is not None and cancelled.is_success:
            return False, cancelled
        if cancelled is not None and cancelled.is_terminal:
            return True, cancelled

        self.audit.log_failure(
            {
                "event_time": self._now(),
                "session_id": self.session_id,
                "mode": self.strategy_config.mode.value,
                "component": "ORDER_MANAGER",
                "severity": "CRITICAL",
                "reason": "Could not verify target cancellation before software stop exit",
                "exception_type": "",
                "message": f"target_order_id={target_order_id}",
                "recovery_action": "Check Kite order book before placing any manual stop-loss exit; avoid a double sell",
            }
        )
        return False, None

    def _cancel_resting_protective_sells(self, trade: Trade, instrument_token: int, exclude_order_id: str = "") -> None:
        # Authoritative guard against the "Insufficient funds / margin" rejection seen on
        # protective exits: any resting SELL still open (a target / T1 that was never
        # cancelled) plus the new stop SELL together exceed the long quantity, so Kite
        # treats the stop as a naked short and rejects it — leaving the position unstopped.
        # Reads the live order book rather than trusting trade metadata, since a missing or
        # stale target_order_id is exactly how the resting target slips through.
        try:
            orders = self.order_client.get_orders()
        except Exception as exc:
            logger.error(
                "Could not list orders to clear resting sells before protective exit trade_id={}: {}",
                trade.trade_id,
                exc,
            )
            return
        if not isinstance(orders, list):
            return
        open_states = {"OPEN", "PENDING", "OPEN PENDING", "TRIGGER PENDING", "MODIFY PENDING", "AMO REQ RECEIVED"}
        symbol = str(trade.symbol).upper()
        exclude = str(exclude_order_id)
        for item in orders:
            if not isinstance(item, Mapping):
                continue
            if str(item.get("transaction_type", "")).upper() != Side.SELL.value:
                continue
            item_symbol = str(item.get("tradingsymbol") or item.get("symbol") or "").upper()
            if symbol and item_symbol and item_symbol != symbol:
                continue
            if str(item.get("status", "")).upper() not in open_states:
                continue
            order_id = str(item.get("order_id", ""))
            if not order_id or order_id == exclude:
                continue
            self._cancel_order_verified(trade, order_id, "RESTING_SELL", instrument_token)

    def _resolve_active_software_exit_order(self, trade: Trade, reason: ExitReason, instrument_token: int) -> Optional[OrderSnapshot]:
        active_order_id = str(trade.metadata.get("active_exit_order_id", ""))
        if not active_order_id:
            return None
        active_reason = str(trade.metadata.get("active_exit_reason", reason.value))
        existing = self._get_order_snapshot(active_order_id, "Active software exit order status lookup failed")
        if existing is not None and existing.is_success:
            trade.metadata.pop("active_exit_order_id", None)
            trade.metadata.pop("active_exit_reason", None)
            return existing
        if existing is not None and existing.is_failed:
            trade.metadata.pop("active_exit_order_id", None)
            trade.metadata.pop("active_exit_reason", None)
            return existing
        if existing is not None and not existing.is_terminal:
            cancel_reason = ExitReason(active_reason) if active_reason in {item.value for item in ExitReason} else reason
            cancelled = self._cancel_stale_exit_order(trade, existing, cancel_reason, instrument_token)
            trade.metadata.pop("active_exit_order_id", None)
            trade.metadata.pop("active_exit_reason", None)
            return cancelled
        return None

    def _cancel_stale_exit_order(self, trade: Trade, order: OrderSnapshot, reason: ExitReason, instrument_token: int) -> Optional[OrderSnapshot]:
        return self._cancel_order_verified(trade, order.order_id, reason.value, instrument_token)

    def _cancel_opposite_exit_order(self, trade: Trade, exit_reason: ExitReason, instrument_token: int) -> None:
        if exit_reason == ExitReason.TARGET:
            opposites = [(str(trade.metadata.get("stop_order_id", "")), "STOP")]
        elif exit_reason in {ExitReason.STOP_LOSS, ExitReason.BREAKEVEN}:
            # A stop cancels both resting target legs (T1 at R/2 and T2 at full); for a
            # single-target trade only target_order_id is set.
            opposites = [
                (str(trade.metadata.get("target1_order_id", "")), "TARGET1"),
                (str(trade.metadata.get("target2_order_id", "")), "TARGET2"),
                (str(trade.metadata.get("target_order_id", "")), "TARGET"),
            ]
        else:
            return

        seen: set[str] = set()
        for opposite_order_id, role in opposites:
            if not opposite_order_id or opposite_order_id in seen:
                continue
            seen.add(opposite_order_id)
            existing = self._get_order_snapshot(opposite_order_id, f"{role} status lookup before opposite-cancel")
            if role == "TARGET1" and existing is not None and existing.is_success:
                # A booked scale-out first lot is expected to be COMPLETE — not a double sell.
                self._state.update_by_order_id(opposite_order_id, {"status": existing.normalized_status})
                continue
            if existing is not None and existing.is_terminal and not existing.is_success:
                # Already CANCELLED/REJECTED (commonly cancelled earlier in the stop flow):
                # re-cancelling makes Kite reject it and logs a false "Failed to cancel" ERROR.
                # A COMPLETE order still falls through to cancel-verify so a possible double sell
                # is surfaced.
                self._state.update_by_order_id(opposite_order_id, {"status": existing.normalized_status})
                continue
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

    def _cancel_entry_order_verified(self, entry_order: OrderSnapshot, entry_context: Mapping[str, Any]) -> OrderSnapshot:
        """Cancel a non-terminal entry order and re-check, surfacing a fill that raced the cancel.

        Mirrors ``_cancel_order_verified`` for the entry leg: a limit order can fill at
        the broker in the instant we cancel it (or the cancel can be rejected because the
        order already moved to COMPLETE). Re-fetching after the cancel keeps the executor
        from returning SKIPPED on a position that is actually long — which would leak an
        unmonitored naked position with no stop/target.
        """
        latest = entry_order
        cancelled: Optional[OrderSnapshot] = None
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
        refreshed = self._get_order_snapshot(
            entry_order.order_id,
            "Entry order status re-check after timeout cancellation",
        )
        candidate = refreshed or cancelled
        if candidate is not None:
            latest = self._best_partial_entry_snapshot(entry_order, candidate)
        return latest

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
        trade_id: str | None = None,
    ) -> Trade:
        entry_price = entry_order.average_price if entry_order.average_price > 0 else float(entry_order.price)
        # Round exit levels to a valid tick once, so the resting orders, the tick monitor,
        # and PnL accounting all use the same broker-acceptable prices.
        trade = Trade(
            trade_id=trade_id or str(uuid4())[:8],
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

    def _next_monitor_timeout(
        self,
        deadline: Optional[float],
        force_exit_dt: Optional[datetime] = None,
        rebracket_dt: Optional[datetime] = None,
    ) -> float:
        candidates: list[float] = []
        if deadline is not None:
            candidates.append(max(0.0, deadline - monotonic()))
        if force_exit_dt is not None:
            candidates.append(max(0.0, (force_exit_dt - self._now()).total_seconds()))
        if rebracket_dt is not None:
            candidates.append(max(0.0, (rebracket_dt - self._now()).total_seconds()))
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

    def _place_order_idempotent(
        self,
        role: str,
        state_key: str,
        request: OrderRequest,
        success_reason: str,
        context: Optional[Mapping[str, Any]] = None,
    ) -> Optional[OrderSnapshot]:
        persisted = self._state.get(state_key)
        persisted_order_id = str(persisted.get("order_id") or "")
        if persisted_order_id and not self._persisted_order_matches_request(persisted, request):
            self.audit.log_order(
                self._order_row(
                    role,
                    OrderSnapshot(order_id=persisted_order_id, status="IGNORED", symbol=request.symbol, exchange=request.exchange, order_type=request.order_type, side=request.side.value, quantity=request.quantity),
                    f"{role} persisted order id ignored because request details changed",
                    context=context,
                )
            )
            persisted_order_id = ""
        if persisted_order_id:
            existing = self._get_order_snapshot(persisted_order_id, f"{role} idempotency lookup")
            if existing is not None and not existing.is_failed:
                self.audit.log_order(
                    self._order_row(
                        role,
                        existing,
                        f"{role} order already exists; reusing persisted order id",
                        context=context,
                    )
                )
                return existing
            if existing is None:
                fallback = OrderSnapshot(
                    order_id=persisted_order_id,
                    status=str(persisted.get("status") or "OPEN"),
                    symbol=request.symbol,
                    exchange=request.exchange,
                    order_type=request.order_type,
                    side=request.side.value,
                    quantity=request.quantity,
                    price=float(request.price or 0.0),
                    trigger_price=float(request.trigger_price or 0.0),
                    market_protection=float(request.market_protection or 0.0),
                )
                self.audit.log_order(
                    self._order_row(
                        role,
                        fallback,
                        f"{role} persisted order id found but broker status unavailable; not placing duplicate",
                        context=context,
                    )
                )
                return fallback

        order = self._place_order_with_audit(role, request, success_reason, context)
        if order is not None and order.order_id:
            self._state.record(
                state_key,
                {
                    "role": role,
                    "order_id": order.order_id,
                    "status": order.status,
                    "symbol": request.symbol,
                    "exchange": request.exchange,
                    "order_type": request.order_type,
                    "side": request.side.value,
                    "quantity": request.quantity,
                    "price": request.price,
                    "trigger_price": request.trigger_price,
                },
            )
        return order

    @staticmethod
    def _persisted_order_matches_request(persisted: Mapping[str, Any], request: OrderRequest) -> bool:
        checks = {
            "symbol": request.symbol,
            "exchange": request.exchange,
            "side": request.side.value,
            "quantity": request.quantity,
        }
        for key, expected in checks.items():
            if key in persisted and str(persisted.get(key)) != str(expected):
                return False
        return True

    def _broker_duplicate_position_reason(self, symbol: str) -> str:
        try:
            positions = self.order_client.get_positions()
        except Exception as exc:
            if self.strategy_config.mode.value == "LIVE":
                return f"Broker position lookup failed before entry; duplicate-entry protection blocked order: {exc}"
            logger.warning("Broker position lookup failed before entry session_id={} symbol={}: {}", self.session_id, symbol, exc)
            return ""
        position_quantity = self._position_quantity_for_symbol(positions, self.strategy_config.exchange, symbol)
        if position_quantity != 0:
            return f"Broker position already exists qty={position_quantity}; duplicate entry blocked"
        return ""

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

    def _gtt_order_row(
        self,
        trade: Trade,
        instrument_token: int,
        trigger_id: str,
        status: str,
        reason: str,
        tick: Optional[MarketTick] = None,
    ) -> dict[str, object]:
        context = self._trade_order_context(trade, instrument_token, tick)
        stop_limit = self._software_stop_exit_price(trade)
        context.update(
            {
                "order_role": "GTT_STOP",
                "exit_reason": ExitReason.STOP_LOSS.value,
                "exit_order_id": trigger_id,
            }
        )
        return self._order_row(
            "GTT_STOP",
            OrderSnapshot(
                order_id=trigger_id,
                status=status,
                symbol=trade.symbol,
                exchange=self.strategy_config.exchange,
                order_type="GTT",
                side=Side.SELL.value,
                quantity=trade.quantity,
                price=stop_limit,
                trigger_price=trade.stop_loss,
            ),
            reason,
            context=context,
        )