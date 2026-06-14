"""
Abstract broker interface.
All broker implementations (backtest, paper, live Kite) must satisfy this contract.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import List, Optional

from src.core.models import Signal, Trade
from src.core.enums import ExitReason


class Broker(ABC):
    """
    Interface that separates order routing from strategy/engine logic.
    The engine never imports KiteConnect — it works through this interface.
    """

    @abstractmethod
    def place_order(self, signal: Signal, quantity: int) -> Optional[Trade]:
        """Open a new trade from a signal. Returns Trade or None on failure."""

    @abstractmethod
    def exit_order(
        self,
        trade: Trade,
        exit_price: float,
        reason: ExitReason,
    ) -> Trade:
        """Close an open trade at the given price."""

    @abstractmethod
    def get_open_trades(self) -> List[Trade]:
        """Return all currently open trades."""

    @abstractmethod
    def get_all_trades(self) -> List[Trade]:
        """Return all trades (open + closed)."""

    def get_positions(self) -> dict:
        """Return current positions. Not required for backtest brokers."""
        return {}

    def get_orders(self) -> list:
        """Return pending/completed orders. Not required for backtest brokers."""
        return []

    def get_margins(self) -> dict:
        """Return available margin. Not required for backtest brokers."""
        return {}
