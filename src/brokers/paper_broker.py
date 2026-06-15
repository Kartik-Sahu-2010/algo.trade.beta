"""
Paper trading broker — simulates real-time order flow without placing live orders.
Suitable for testing strategy logic on live market data.
"""
from __future__ import annotations

from src.core.logger import get_logger
from datetime import datetime
from typing import List, Optional

from src.brokers.base import Broker
from src.core.enums import ExitReason, TradeStatus
from src.core.models import Signal, Trade

logger = get_logger(__name__)


class PaperBroker(Broker):
    """
    Paper broker. Uses live ticks to simulate fills at market price.
    All orders are logged but NO real orders are sent to any exchange.
    """

    def __init__(self) -> None:
        self._trades: List[Trade] = []
        logger.info("PaperBroker initialised — NO real orders will be placed")

    def place_order(self, signal: Signal, quantity: int) -> Optional[Trade]:
        logger.info(
            "[PAPER] SIMULATED {} order  symbol={}  price={:.2f}  sl={:.2f}  tgt={:.2f}  qty={}",
            signal.side.value,
            signal.symbol,
            signal.entry_price,
            signal.stop_loss,
            signal.target,
            quantity,
        )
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
        return trade

    def exit_order(
        self,
        trade: Trade,
        exit_price: float,
        reason: ExitReason,
    ) -> Trade:
        trade.exit_time = datetime.now()
        trade.close_trade(exit_price, trade.exit_time, reason)
        logger.info(
            "[PAPER] SIMULATED exit  id={}  price={:.2f}  pnl={:.2f}  reason={}",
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
