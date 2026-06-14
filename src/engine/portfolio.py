"""
Portfolio tracker — maintains running capital and trade history.
"""
from __future__ import annotations

from src.core.logger import get_logger
from typing import List

from src.core.models import Trade
from src.core.enums import TradeStatus

logger = get_logger(__name__)


class Portfolio:
    def __init__(self, initial_capital: float = 100_000.0) -> None:
        self.initial_capital = initial_capital
        self._capital = initial_capital
        self._trades: List[Trade] = []

    @property
    def capital(self) -> float:
        return self._capital

    @property
    def total_pnl(self) -> float:
        return sum(
            t.pnl
            for t in self._trades
            if t.status in (TradeStatus.CLOSED, TradeStatus.AMBIGUOUS)
        )

    def record_trade(self, trade: Trade) -> None:
        self._trades.append(trade)
        if trade.status in (TradeStatus.CLOSED, TradeStatus.AMBIGUOUS):
            self._capital += trade.pnl
            logger.debug(
                "Portfolio updated  pnl={:.2f}  capital={:.2f}", trade.pnl, self._capital
            )

    def get_all_trades(self) -> List[Trade]:
        return list(self._trades)

    def reset(self) -> None:
        self._capital = self.initial_capital
        self._trades = []
