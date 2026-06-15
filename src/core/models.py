"""
Core domain models — simple dataclasses with no business logic.
Business logic lives in strategy, engine, and broker layers.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional

import pandas as pd

from src.core.enums import ExitReason, Side, SignalType, TradeStatus


@dataclass
class Candle:
    """A single OHLCV candle."""
    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float
    oi: Optional[float] = None

    def is_valid(self) -> bool:
        return (
            self.high >= self.low
            and self.high >= self.open
            and self.high >= self.close
            and self.low <= self.open
            and self.low <= self.close
            and self.close > 0
        )


@dataclass
class Signal:
    """A trading signal emitted by the strategy."""
    timestamp: datetime
    symbol: str
    side: Side
    signal_type: SignalType
    reason: str
    entry_price: float = 0.0
    stop_loss: float = 0.0
    target: float = 0.0
    metadata: Dict[str, Any] = field(default_factory=dict)

    @property
    def is_entry(self) -> bool:
        return self.signal_type == SignalType.ENTRY

    @property
    def is_exit(self) -> bool:
        return self.signal_type == SignalType.EXIT

    @property
    def risk(self) -> float:
        if self.side == Side.BUY:
            return self.entry_price - self.stop_loss
        return self.stop_loss - self.entry_price


@dataclass
class Trade:
    """Represents an open or closed trade."""
    trade_id: str = field(default_factory=lambda: str(uuid.uuid4())[:8])
    symbol: str = ""
    entry_time: Optional[datetime] = None
    exit_time: Optional[datetime] = None
    side: Side = Side.BUY
    entry_price: float = 0.0
    exit_price: float = 0.0
    quantity: int = 0
    stop_loss: float = 0.0
    target: float = 0.0
    pnl: float = 0.0
    pnl_percent: float = 0.0
    exit_reason: Optional[ExitReason] = None
    status: TradeStatus = TradeStatus.OPEN
    metadata: Dict[str, Any] = field(default_factory=dict)

    @property
    def is_open(self) -> bool:
        return self.status == TradeStatus.OPEN

    @property
    def risk(self) -> float:
        if self.side == Side.BUY:
            return self.entry_price - self.stop_loss
        return self.stop_loss - self.entry_price

    @property
    def duration_minutes(self) -> Optional[float]:
        if self.entry_time and self.exit_time:
            return (self.exit_time - self.entry_time).total_seconds() / 60
        return None

    @property
    def r_multiple(self) -> Optional[float]:
        if self.risk and self.risk > 0 and self.status == TradeStatus.CLOSED:
            return self.pnl / (self.risk * self.quantity)
        return None

    def close_trade(
        self,
        exit_price: float,
        exit_time: datetime,
        reason: ExitReason,
        status: TradeStatus = TradeStatus.CLOSED,
    ) -> None:
        self.exit_price = exit_price
        self.exit_time = exit_time
        self.exit_reason = reason
        self.status = status
        if self.side == Side.BUY:
            self.pnl = (self.exit_price - self.entry_price) * self.quantity
        else:
            self.pnl = (self.entry_price - self.exit_price) * self.quantity
        if self.entry_price > 0:
            self.pnl_percent = (
                (self.exit_price - self.entry_price) / self.entry_price
            ) * 100


@dataclass
class BacktestResult:
    """Full output from BacktestEngine.run()."""
    trades: pd.DataFrame
    equity_curve: pd.DataFrame
    drawdown_curve: pd.DataFrame
    signals_df: pd.DataFrame
    candles_df: pd.DataFrame          # includes indicator columns
    metrics: Dict[str, Any]
    daily_pnl: pd.DataFrame
    monthly_pnl: pd.DataFrame

    @property
    def total_trades(self) -> int:
        return self.metrics.get("total_trades", 0)

    @property
    def win_rate(self) -> float:
        return self.metrics.get("win_rate", 0.0)

    @property
    def total_pnl(self) -> float:
        return self.metrics.get("total_pnl", 0.0)
