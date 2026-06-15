"""
Backtest broker — simulates trade execution with conservative fill assumptions.
Never places real orders.

Fill rules (match Pine Script process_orders_on_close=true):
  Entry : filled at close of the signal candle
    Stop  : next candle where low ≤ stop_loss  → fill at stop_loss unless strategy disables stop exits
  Target: next candle where high ≥ target    → fill at target
  Force : close of the candle at/after force_exit_time
  Same-candle conflict: governed by FillPolicy (default CONSERVATIVE = stop first)
"""
from __future__ import annotations

from src.core.logger import get_logger
from typing import List, Optional

from src.brokers.base import Broker
from src.core.enums import ExitReason, FillPolicy, TradeStatus
from src.core.models import Signal, Trade

logger = get_logger(__name__)

TARGET_OR_SLOW_EMA_CLOSE_EXIT = "TARGET_OR_SLOW_EMA_CLOSE"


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
        is_force_exit: bool = False,
    ) -> bool:
        """
        Check if stop/target/force_exit is triggered on a given candle.
        Returns True if trade was closed.
        """
        if not trade.is_open:
            return False

        trade.exit_time = candle_timestamp

        sl_hit = candle_low <= trade.stop_loss
        tgt_hit = candle_high >= trade.target
        exit_policy = trade.metadata.get("exit_policy")

        if is_force_exit:
            self.exit_order(trade, candle_close, ExitReason.FORCE_EXIT)
            return True

        if exit_policy == TARGET_OR_SLOW_EMA_CLOSE_EXIT:
            if tgt_hit:
                self.exit_order(trade, trade.target, ExitReason.TARGET)
                return True
            if candle_slow_ema is not None and candle_close < candle_slow_ema:
                self.exit_order(trade, candle_close, ExitReason.TREND_INVALID)
                return True
            return False

        if sl_hit and tgt_hit:
            # Same-candle conflict: apply fill policy
            if self.fill_policy == FillPolicy.CONSERVATIVE:
                self.exit_order(trade, trade.stop_loss, ExitReason.STOP_LOSS)
            elif self.fill_policy == FillPolicy.OPTIMISTIC:
                self.exit_order(trade, trade.target, ExitReason.TARGET)
            else:
                trade.close_trade(
                    trade.stop_loss, candle_timestamp, ExitReason.STOP_LOSS, TradeStatus.AMBIGUOUS
                )
            return True

        if sl_hit:
            self.exit_order(trade, trade.stop_loss, ExitReason.STOP_LOSS)
            return True

        if tgt_hit:
            self.exit_order(trade, trade.target, ExitReason.TARGET)
            return True

        return False
