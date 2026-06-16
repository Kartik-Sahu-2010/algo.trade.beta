"""Small live-execution data models shared by Kite and fake runners."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Mapping, Optional

from src.core.enums import Side
from src.core.models import Trade
from src.core.time_utils import ist_now, to_ist


TERMINAL_ORDER_STATUSES = {"COMPLETE", "REJECTED", "CANCELLED"}
FAILED_ORDER_STATUSES = {"REJECTED", "CANCELLED"}


@dataclass(frozen=True, slots=True)
class MarketTick:
    """Latest executable quote for one instrument."""

    instrument_token: int
    symbol: str
    last_price: float
    timestamp: datetime = field(default_factory=ist_now)
    best_ask: Optional[float] = None
    best_bid: Optional[float] = None
    volume: float = 0.0

    @property
    def executable_buy_price(self) -> float:
        if self.best_ask is not None and self.best_ask > 0:
            return float(self.best_ask)
        return float(self.last_price)

    @property
    def executable_sell_price(self) -> float:
        if self.best_bid is not None and self.best_bid > 0:
            return float(self.best_bid)
        return float(self.last_price)

    def age_seconds(self, now: Optional[datetime] = None) -> float:
        current = to_ist(now or ist_now())
        tick_time = to_ist(self.timestamp)
        return max(0.0, (current - tick_time).total_seconds())


@dataclass(frozen=True, slots=True)
class TickWaitResult:
    """Result of waiting for a tick predicate."""

    matched: bool
    tick: Optional[MarketTick]
    checks: int
    reason: str


@dataclass(frozen=True, slots=True)
class OrderRequest:
    """Broker-neutral order request using Kite-compatible field names."""

    symbol: str
    exchange: str
    side: Side
    order_type: str
    quantity: int
    product: str
    variety: str = "regular"
    validity: str = "DAY"
    price: Optional[float] = None
    trigger_price: Optional[float] = None
    market_protection: Optional[float] = None
    tag: Optional[str] = None


@dataclass(frozen=True, slots=True)
class OrderSnapshot:
    """Current order state as returned by Kite or a fake order client."""

    order_id: str
    status: str
    symbol: str = ""
    exchange: str = ""
    order_type: str = ""
    side: str = ""
    quantity: int = 0
    filled_quantity: int = 0
    pending_quantity: int = 0
    price: float = 0.0
    trigger_price: float = 0.0
    market_protection: float = 0.0
    average_price: float = 0.0
    status_message: str = ""
    raw: Mapping[str, Any] = field(default_factory=dict)

    @property
    def normalized_status(self) -> str:
        return self.status.upper()

    @property
    def is_terminal(self) -> bool:
        return self.normalized_status in TERMINAL_ORDER_STATUSES

    @property
    def is_success(self) -> bool:
        return self.normalized_status == "COMPLETE"

    @property
    def is_failed(self) -> bool:
        return self.normalized_status in FAILED_ORDER_STATUSES

    @classmethod
    def from_kite_order(cls, raw: Mapping[str, Any]) -> "OrderSnapshot":
        return cls(
            order_id=str(raw.get("order_id", "")),
            status=str(raw.get("status", "PENDING")),
            symbol=str(raw.get("tradingsymbol", "")),
            exchange=str(raw.get("exchange", "")),
            order_type=str(raw.get("order_type", "")),
            side=str(raw.get("transaction_type", "")),
            quantity=int(raw.get("quantity") or 0),
            filled_quantity=int(raw.get("filled_quantity") or 0),
            pending_quantity=int(raw.get("pending_quantity") or 0),
            price=float(raw.get("price") or 0.0),
            trigger_price=float(raw.get("trigger_price") or 0.0),
            market_protection=float(raw.get("market_protection") or 0.0),
            average_price=float(raw.get("average_price") or 0.0),
            status_message=str(raw.get("status_message") or raw.get("status_message_raw") or ""),
            raw=dict(raw),
        )


@dataclass(frozen=True, slots=True)
class LiveExecutionResult:
    """Outcome of a live entry or exit workflow."""

    status: str
    reason: str
    trade_id: str = ""
    trade: Optional[Trade] = None
    checks: int = 0
    entry_order: Optional[OrderSnapshot] = None
    target_order: Optional[OrderSnapshot] = None
    stop_order: Optional[OrderSnapshot] = None
    exit_order: Optional[OrderSnapshot] = None
    tick: Optional[MarketTick] = None