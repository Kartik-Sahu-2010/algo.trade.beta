"""Fake live order client for mock runs and unit tests."""
from __future__ import annotations

from dataclasses import replace
from typing import Any, Mapping, Optional

from src.core.enums import Side
from src.engine.live_models import OrderRequest, OrderSnapshot


class FakeLiveOrderClient:
    """Deterministic order client that never talks to Kite."""

    def __init__(self) -> None:
        self.orders: dict[str, OrderSnapshot] = {}
        self.gtts: dict[str, dict[str, Any]] = {}
        self.deleted_gtt_ids: list[str] = []
        self.modified_gtt_ids: list[str] = []
        self.requests: list[OrderRequest] = []
        self.cancelled_order_ids: list[str] = []
        self.modified_orders: list[tuple[str, float]] = []
        self._counter = 0
        self._gtt_counter = 0
        # Marketable-fill modelling. A BUY LIMIT fills at the ask (price
        # improvement) only if its limit clears the ask; otherwise it rests OPEN.
        # The ask comes from `market_ask` if set, else from `tick_store`/`token`.
        # If neither is available the limit fills at its own price (legacy).
        self.market_ask: Optional[float] = None
        self.tick_store: Any = None
        self.token: Optional[int] = None

    def _resolve_ask(self, request: OrderRequest) -> Optional[float]:
        if self.market_ask is not None:
            return float(self.market_ask)
        if self.tick_store is not None and self.token is not None:
            tick = self.tick_store.get(self.token)
            if tick is not None:
                return float(tick.executable_buy_price)
        return None

    def place_order(self, request: OrderRequest) -> OrderSnapshot:
        self._counter += 1
        order_id = f"FAKE-{self._counter:06d}"
        self.requests.append(request)

        status = "OPEN"
        filled_quantity = 0
        pending_quantity = request.quantity
        average_price = 0.0

        is_buy_limit = request.side == Side.BUY and request.order_type == "LIMIT"
        ask = self._resolve_ask(request) if is_buy_limit else None
        if is_buy_limit and ask is not None:
            # Marketable only if the limit clears the ask; fill at the ask.
            if float(request.price or 0.0) >= ask:
                status = "COMPLETE"
                filled_quantity = request.quantity
                pending_quantity = 0
                average_price = float(ask)
            # else: order rests OPEN (unfilled)
        elif request.side == Side.BUY or request.order_type == "MARKET" or (request.side == Side.SELL and request.tag and request.tag.endswith("EXT")):
            status = "COMPLETE"
            filled_quantity = request.quantity
            pending_quantity = 0
            average_price = float(request.price or request.trigger_price or 0.0)
        elif request.order_type == "SL-M":
            status = "TRIGGER PENDING"

        snapshot = OrderSnapshot(
            order_id=order_id,
            status=status,
            symbol=request.symbol,
            exchange=request.exchange,
            order_type=request.order_type,
            side=request.side.value,
            quantity=request.quantity,
            filled_quantity=filled_quantity,
            pending_quantity=pending_quantity,
            price=float(request.price or 0.0),
            trigger_price=float(request.trigger_price or 0.0),
            market_protection=float(request.market_protection or 0.0),
            average_price=average_price,
        )
        self.orders[order_id] = snapshot
        return snapshot

    def cancel_order(self, order_id: str, variety: str = "regular") -> OrderSnapshot:
        self.cancelled_order_ids.append(order_id)
        snapshot = self.orders.get(order_id) or OrderSnapshot(order_id=order_id, status="OPEN")
        cancelled = replace(snapshot, status="CANCELLED")
        self.orders[order_id] = cancelled
        return cancelled

    def modify_order(
        self, order_id: str, *, price: float, quantity: Optional[int] = None, variety: str = "regular"
    ) -> OrderSnapshot:
        self.modified_orders.append((order_id, float(price)))
        snapshot = self.orders.get(order_id)
        if snapshot is None:
            return OrderSnapshot(
                order_id=order_id, status="OPEN", price=float(price),
                quantity=int(quantity) if quantity is not None else 0,
            )
        updated = replace(snapshot, price=float(price))
        if quantity is not None:
            updated = replace(updated, quantity=int(quantity), pending_quantity=int(quantity))
        # Re-evaluate the marketable fill at the new price (BUY LIMIT vs the ask).
        if updated.side == Side.BUY.value and updated.order_type == "LIMIT":
            ask = self._resolve_ask(OrderRequest(
                symbol=snapshot.symbol, exchange=snapshot.exchange, side=Side.BUY,
                order_type="LIMIT", quantity=snapshot.quantity, product="MIS", price=float(price),
            ))
            if ask is not None and float(price) >= ask:
                updated = replace(
                    updated, status="COMPLETE", filled_quantity=snapshot.quantity,
                    pending_quantity=0, average_price=float(ask),
                )
        self.orders[order_id] = updated
        return updated

    def get_order(self, order_id: str) -> Optional[OrderSnapshot]:
        return self.orders.get(order_id)

    def get_positions(self) -> dict[str, list[dict[str, object]]]:
        return {"net": []}

    def get_orders(self) -> list[dict[str, object]]:
        return [
            snapshot.raw
            or {
                "order_id": snapshot.order_id,
                "status": snapshot.status,
                "tradingsymbol": snapshot.symbol,
                "exchange": snapshot.exchange,
                "transaction_type": snapshot.side,
                "quantity": snapshot.quantity,
                "pending_quantity": snapshot.pending_quantity,
            }
            for snapshot in self.orders.values()
        ]

    def place_gtt(
        self,
        trigger_type: str,
        symbol: str,
        exchange: str,
        trigger_values: list[float],
        last_price: float,
        orders: list[Mapping[str, Any]],
    ) -> str:
        self._gtt_counter += 1
        trigger_id = f"GTT-{self._gtt_counter:06d}"
        self.gtts[trigger_id] = {
            "id": trigger_id,
            "type": trigger_type,
            "status": "active",
            "condition": {
                "exchange": exchange,
                "tradingsymbol": symbol,
                "trigger_values": list(trigger_values),
                "last_price": last_price,
            },
            "orders": [dict(order) for order in orders],
        }
        return trigger_id

    def modify_gtt(
        self,
        trigger_id: str,
        trigger_type: str,
        symbol: str,
        exchange: str,
        trigger_values: list[float],
        last_price: float,
        orders: list[Mapping[str, Any]],
    ) -> str:
        self.modified_gtt_ids.append(str(trigger_id))
        trigger = self.gtts.get(str(trigger_id))
        if trigger is not None:
            trigger["type"] = trigger_type
            trigger["status"] = "active"
            trigger["condition"] = {
                "exchange": exchange,
                "tradingsymbol": symbol,
                "trigger_values": list(trigger_values),
                "last_price": last_price,
            }
            trigger["orders"] = [dict(order) for order in orders]
        return str(trigger_id)

    def delete_gtt(self, trigger_id: str) -> dict[str, object]:
        self.deleted_gtt_ids.append(str(trigger_id))
        trigger = self.gtts.get(str(trigger_id))
        if trigger is not None:
            trigger["status"] = "deleted"
        return {"trigger_id": str(trigger_id), "status": "deleted"}

    def get_gtt(self, trigger_id: str) -> Optional[dict[str, Any]]:
        return self.gtts.get(str(trigger_id))

    def complete_order(self, order_id: str, average_price: Optional[float] = None) -> OrderSnapshot:
        snapshot = self.orders[order_id]
        completed = replace(
            snapshot,
            status="COMPLETE",
            filled_quantity=snapshot.quantity,
            pending_quantity=0,
            average_price=float(average_price if average_price is not None else snapshot.price),
        )
        self.orders[order_id] = completed
        return completed

    def reject_order(self, order_id: str, reason: str) -> OrderSnapshot:
        snapshot = self.orders[order_id]
        rejected = replace(snapshot, status="REJECTED", status_message=reason)
        self.orders[order_id] = rejected
        return rejected