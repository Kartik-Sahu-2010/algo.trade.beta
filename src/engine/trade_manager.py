"""
Trade manager — thin wrapper that coordinates broker + portfolio + risk manager.
Used by the execution engine (live/paper) where the broker is not BacktestBroker.
"""
from __future__ import annotations

from src.core.logger import get_logger
from datetime import date
from typing import List, Optional

from src.brokers.base import Broker
from src.core.enums import ExitReason
from src.core.exceptions import RiskViolationError
from src.core.models import Signal, Trade
from src.engine.portfolio import Portfolio
from src.engine.risk_manager import RiskManager

logger = get_logger(__name__)


class TradeManager:
    def __init__(
        self,
        broker: Broker,
        portfolio: Portfolio,
        risk_manager: RiskManager,
        quantity: int = 1,
    ) -> None:
        self.broker = broker
        self.portfolio = portfolio
        self.risk = risk_manager
        self.quantity = quantity

    def process_signal(self, signal: Signal, trade_date: date) -> Optional[Trade]:
        if not signal.is_entry:
            return None

        open_count = len(self.broker.get_open_trades())
        try:
            self.risk.validate_signal(signal, trade_date, open_count)
        except RiskViolationError as exc:
            logger.warning("Signal rejected by risk manager: {}", exc.reason)
            return None

        trade = self.broker.place_order(signal, self.quantity)
        if trade:
            logger.info(
                "Trade opened  id={}  entry={:.2f}", trade.trade_id, trade.entry_price
            )
        return trade

    def close_trade(
        self,
        trade: Trade,
        exit_price: float,
        reason: ExitReason,
        trade_date: date,
    ) -> Trade:
        trade = self.broker.exit_order(trade, exit_price, reason)
        self.portfolio.record_trade(trade)
        self.risk.record_trade_pnl(trade_date, trade.pnl)
        return trade

    def get_open_trades(self) -> List[Trade]:
        return self.broker.get_open_trades()
