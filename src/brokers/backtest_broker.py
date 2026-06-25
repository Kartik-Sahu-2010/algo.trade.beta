"""
Backtest broker — simulates trade execution with conservative fill assumptions.
Never places real orders.

Fill rules (match Pine Script process_orders_on_close=true):
  Entry : filled at close of the signal candle
    Stop  : next candle where low ≤ stop_loss  → fill at stop_loss unless strategy disables stop exits
  Target: next candle where high ≥ target    → fill at target
  Force : open of the candle at/after force_exit_time (time-driven, mirrors the
          live market square-off fired the instant the clock crosses force_exit_time)
  Same-candle conflict: governed by FillPolicy (default CONSERVATIVE = stop first)
"""
from __future__ import annotations

from src.core.logger import get_logger
from typing import List, Optional

from src.brokers.base import Broker
from src.core.enums import ExitReason, FillPolicy, Side, TradeStatus
from src.core.models import Signal, Trade

logger = get_logger(__name__)

TARGET_OR_SLOW_EMA_CLOSE_EXIT = "TARGET_OR_SLOW_EMA_CLOSE"
BEARISH_CROSSOVER_EXIT = "BEARISH_CROSSOVER"


class BacktestBroker(Broker):
    def __init__(self, fill_policy: FillPolicy = FillPolicy.CONSERVATIVE) -> None:
        self.fill_policy = fill_policy
        self._trades: List[Trade] = []

    def reset(self) -> None:
        self._trades = []

    # ------------------------------------------------------------------
    # Broker interface implementation
    # ------------------------------------------------------------------

    def place_order(self, signal: Signal, quantity: int) -> Optional[Trade]:
        """Entry at the close of the signal candle (process_orders_on_close)."""
        if not signal.is_entry:
            logger.warning("place_order called with non-entry signal — skipped")
            return None

        trade = Trade(
            symbol=signal.symbol,
            entry_time=signal.timestamp,
            side=signal.side,
            entry_price=signal.entry_price,
            quantity=quantity,
            stop_loss=signal.stop_loss,
            target=signal.target,
            status=TradeStatus.OPEN,
            metadata=dict(signal.metadata),
        )
        self._trades.append(trade)
        logger.info(
            "[BT] Trade opened  id={}  entry={:.2f}  sl={:.2f}  tgt={:.2f}  qty={}",
            trade.trade_id,
            trade.entry_price,
            trade.stop_loss,
            trade.target,
            trade.quantity,
        )
        return trade

    def exit_order(
        self,
        trade: Trade,
        exit_price: float,
        reason: ExitReason,
    ) -> Trade:
        trade.close_trade(exit_price, trade.exit_time or trade.entry_time, reason)
        logger.info(
            "[BT] Trade closed  id={}  exit={:.2f}  pnl={:.2f}  reason={}",
            trade.trade_id,
            exit_price,
            trade.pnl,
            reason.value,
        )
        return trade

    def get_open_trades(self) -> List[Trade]:
        return [t for t in self._trades if t.is_open]

    def get_all_trades(self) -> List[Trade]:
        return list(self._trades)

    # ------------------------------------------------------------------
    # Backtest-specific candle processing
    # ------------------------------------------------------------------

    def check_exit_on_candle(
        self,
        trade: Trade,
        candle_high: float,
        candle_low: float,
        candle_close: float,
        candle_timestamp,
        candle_slow_ema: Optional[float] = None,
        candle_fast_ema: Optional[float] = None,
        candle_open: Optional[float] = None,
        is_force_exit: bool = False,
    ) -> bool:
        """
        Check if stop/target/force_exit is triggered on a given candle.
        Returns True if trade was closed.
        """
        if not trade.is_open:
            return False

        trade.exit_time = candle_timestamp

        # Time-based re-bracket: after the configured time without booking T1, drop the
        # target to entry + buffer and raise the stop to entry. Skipped on force-exit
        # candles, which square off at the open regardless.
        if not is_force_exit:
            self._maybe_apply_time_rebracket(trade, candle_high, candle_timestamp)

        # Effective stop/target: a dual-target partial fill or the time re-bracket can
        # override them via metadata. The original `trade.stop_loss` / `trade.target` are
        # kept untouched so they stay the risk / return basis.
        stop_level = trade.metadata.get("active_stop")
        if stop_level is None:
            stop_level = trade.stop_loss
        target_level = trade.metadata.get("active_target")
        if target_level is None:
            target_level = trade.target
        stop_reason = (
            ExitReason.BREAKEVEN if trade.metadata.get("breakeven_applied") else ExitReason.STOP_LOSS
        )

        sl_hit = candle_low <= stop_level
        tgt_hit = candle_high >= target_level
        exit_policy = trade.metadata.get("exit_policy")
        partial_hit = self._partial_target_hit(trade, candle_high)

        if is_force_exit:
            if partial_hit:
                self._book_partial(trade, candle_timestamp)
            # Time-driven square-off: fill at the open of the force-exit candle, matching
            # the live executor that fires a market order the instant the clock crosses
            # force_exit_time (the start of this candle), not at its close.
            force_exit_price = candle_open if candle_open is not None else candle_close
            self._finalize_exit(trade, force_exit_price, ExitReason.FORCE_EXIT, candle_timestamp)
            return True

        if exit_policy == TARGET_OR_SLOW_EMA_CLOSE_EXIT:
            if tgt_hit:
                if partial_hit:
                    self._book_partial(trade, candle_timestamp)
                self._finalize_exit(trade, target_level, ExitReason.TARGET, candle_timestamp)
                return True
            if candle_slow_ema is not None and candle_close < candle_slow_ema:
                if partial_hit:
                    self._book_partial(trade, candle_timestamp)
                self._finalize_exit(trade, candle_close, ExitReason.TREND_INVALID, candle_timestamp)
                return True
            if partial_hit:
                self._book_partial(trade, candle_timestamp)
            return False

        if exit_policy == BEARISH_CROSSOVER_EXIT:
            # No full target: the trade (or the remaining lot after a T1 scale-out) exits
            # when the trend flips (fast EMA crosses back to or below slow EMA), on the
            # optional hard stop (Max Stop Loss), or on the force-exit safety above.
            has_hard_stop = bool(trade.metadata.get("has_hard_stop"))
            if has_hard_stop and sl_hit:
                # CONSERVATIVE: the stop wins; no partial is booked.
                self._finalize_exit(trade, stop_level, stop_reason, candle_timestamp)
                return True
            if partial_hit:
                self._book_partial(trade, candle_timestamp)
            bearish_crossover = (
                candle_fast_ema is not None
                and candle_slow_ema is not None
                and candle_fast_ema <= candle_slow_ema
            )
            if bearish_crossover:
                self._finalize_exit(trade, candle_close, ExitReason.TREND_INVALID, candle_timestamp)
                return True
            return False

        if sl_hit and tgt_hit:
            # Same-candle conflict: apply fill policy. CONSERVATIVE assumes the worst
            # intrabar ordering, so the stop fills first and no partial is booked.
            if self.fill_policy == FillPolicy.CONSERVATIVE:
                self._finalize_exit(trade, stop_level, stop_reason, candle_timestamp)
            elif self.fill_policy == FillPolicy.OPTIMISTIC:
                if partial_hit:
                    self._book_partial(trade, candle_timestamp)
                self._finalize_exit(trade, target_level, ExitReason.TARGET, candle_timestamp)
            else:
                self._finalize_exit(
                    trade, stop_level, stop_reason, candle_timestamp, TradeStatus.AMBIGUOUS
                )
            return True

        if sl_hit:
            self._finalize_exit(trade, stop_level, stop_reason, candle_timestamp)
            return True

        if tgt_hit:
            if partial_hit:
                self._book_partial(trade, candle_timestamp)
            self._finalize_exit(trade, target_level, ExitReason.TARGET, candle_timestamp)
            return True

        if partial_hit:
            self._book_partial(trade, candle_timestamp)
            return False

        return False

    # ------------------------------------------------------------------
    # Time-based re-bracket
    # ------------------------------------------------------------------

    def _maybe_apply_time_rebracket(
        self,
        trade: Trade,
        candle_high: float,
        candle_timestamp,
    ) -> None:
        """
        Re-bracket a trade that has been open for at least its configured time threshold
        without booking its first target (T1) or hitting the full target.

        The target drops to entry + buffer (a long) and the stop rises to entry, installed
        as the `active_target` / `active_stop` overrides. The normal exit logic then takes
        whichever level price touches first (CONSERVATIVE breaks a same-candle tie to the
        stop, i.e. break-even). The original `trade.target` / `trade.stop_loss` are kept as
        the return / risk basis. Because T1 was not reached, the dual-target scale-out is
        dropped (its T1 limit no longer applies).

        Trades that already booked T1, or where T1 fills on this candle, are left to the
        dual-target breakeven and not re-bracketed.
        """
        if not trade.metadata.get("time_breakeven_enabled"):
            return
        if trade.metadata.get("time_breakeven_applied"):
            return
        if trade.metadata.get("scale_out_done", False):
            return
        if self._partial_target_hit(trade, candle_high):
            return

        entry_time = trade.entry_time
        if entry_time is None or candle_timestamp is None:
            return

        threshold = float(trade.metadata.get("time_breakeven_minutes", 15.0) or 15.0)
        elapsed_minutes = (candle_timestamp - entry_time).total_seconds() / 60.0
        if elapsed_minutes < threshold:
            return

        buffer = float(trade.metadata.get("time_breakeven_buffer", 0.0) or 0.0)
        new_target = (
            trade.entry_price + buffer if trade.side == Side.BUY else trade.entry_price - buffer
        )
        new_stop = trade.entry_price

        trade.metadata["active_stop"] = new_stop
        trade.metadata["active_target"] = new_target
        trade.metadata["scale_out_target"] = None
        trade.metadata["breakeven_applied"] = True
        trade.metadata["breakeven_stop"] = new_stop
        trade.metadata["time_breakeven_applied"] = True
        trade.metadata["time_breakeven_stop"] = new_stop
        trade.metadata["time_breakeven_target"] = new_target
        trade.metadata["time_breakeven_time"] = candle_timestamp
        logger.info(
            "[BT] Time re-bracket  id={}  stop={:.2f}  target={:.2f}  elapsed_min={:.1f}",
            trade.trade_id,
            new_stop,
            new_target,
            elapsed_minutes,
        )

    # ------------------------------------------------------------------
    # Dual-target scale-out helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _partial_target_hit(trade: Trade, candle_high: float) -> bool:
        target = trade.metadata.get("scale_out_target")
        return (
            target is not None
            and not trade.metadata.get("scale_out_done", False)
            and candle_high >= target
        )

    @staticmethod
    def _book_partial(trade: Trade, candle_timestamp) -> None:
        """Book one lot at the scale-out target as a realized partial exit."""
        qty = int(trade.metadata.get("scale_out_qty", 0))
        target = float(trade.metadata["scale_out_target"])
        if trade.side == Side.BUY:
            pnl = (target - trade.entry_price) * qty
        else:
            pnl = (trade.entry_price - target) * qty
        trade.metadata["scale_out_done"] = True
        trade.metadata["partial_pnl"] = pnl
        trade.metadata["partial_exit_price"] = target
        trade.metadata["partial_exit_time"] = candle_timestamp
        logger.info(
            "[BT] Partial exit  id={}  qty={}  price={:.2f}  pnl={:.2f}",
            trade.trade_id,
            qty,
            target,
            pnl,
        )

        # Move the remaining lot's stop to breakeven (entry +/- buffer) once the first
        # lot is booked. The original stop_loss stays as the risk basis; only the
        # remaining lot's exit check uses this active stop.
        if trade.metadata.get("breakeven_on_partial"):
            buffer = float(trade.metadata.get("breakeven_buffer", 0.0) or 0.0)
            be_stop = trade.entry_price + buffer if trade.side == Side.BUY else trade.entry_price - buffer
            trade.metadata["active_stop"] = be_stop
            trade.metadata["breakeven_applied"] = True
            trade.metadata["breakeven_stop"] = be_stop
            logger.info(
                "[BT] Stop moved to breakeven  id={}  stop={:.2f}",
                trade.trade_id,
                be_stop,
            )

    def _finalize_exit(
        self,
        trade: Trade,
        exit_price: float,
        reason: ExitReason,
        candle_timestamp,
        status: TradeStatus = TradeStatus.CLOSED,
    ) -> Trade:
        """
        Close the remaining position at `exit_price`, folding in any booked partial.

        The Trade is stored with its full quantity; to keep PnL = (exit - entry) *
        quantity consistent we close at a blended price = entry + total_pnl / quantity.
        For a non-scaled trade (no partial) the blended price equals `exit_price`, so
        behaviour is identical to a plain exit.
        """
        partial_pnl = float(trade.metadata.get("partial_pnl", 0.0))
        scaled_qty = (
            int(trade.metadata.get("scale_out_qty", 0))
            if trade.metadata.get("scale_out_done", False)
            else 0
        )
        remaining_qty = trade.quantity - scaled_qty
        if trade.side == Side.BUY:
            remaining_pnl = (exit_price - trade.entry_price) * remaining_qty
        else:
            remaining_pnl = (trade.entry_price - exit_price) * remaining_qty
        total_pnl = partial_pnl + remaining_pnl

        if trade.quantity:
            offset = total_pnl / trade.quantity
            blended = trade.entry_price + offset if trade.side == Side.BUY else trade.entry_price - offset
        else:
            blended = exit_price

        trade.metadata["final_exit_price"] = exit_price
        trade.close_trade(blended, candle_timestamp, reason, status)
        logger.info(
            "[BT] Trade closed  id={}  exit={:.2f}  pnl={:.2f}  reason={}{}",
            trade.trade_id,
            exit_price,
            trade.pnl,
            reason.value,
            "  (scaled)" if scaled_qty else "",
        )
        return trade
