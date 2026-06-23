"""Order-client abstractions for live execution.

The engine depends on this protocol instead of importing KiteConnect directly.
"""
from __future__ import annotations

import json
from typing import Any, Mapping, Optional, Protocol

from src.core.enums import TradingMode
from src.core.exceptions import BrokerError, LiveTradingNotEnabledError
from src.core.logger import get_logger
from src.engine.live_models import OrderRequest, OrderSnapshot

logger = get_logger(__name__)


class LiveOrderClient(Protocol):
    """Minimal order API needed by the live signal executor."""

    def place_order(self, request: OrderRequest) -> OrderSnapshot:
        """Place an order and return the first known order snapshot."""

    def cancel_order(self, order_id: str, variety: str = "regular") -> OrderSnapshot:
        """Cancel an open order."""

    def modify_order(
        self, order_id: str, *, price: float, quantity: Optional[int] = None, variety: str = "regular"
    ) -> OrderSnapshot:
        """Modify the limit price (and optionally quantity) of an open order, returning the updated snapshot."""

    def get_order(self, order_id: str) -> Optional[OrderSnapshot]:
        """Return the latest known order state."""

    def get_positions(self) -> Any:
        """Return current broker positions for startup safety checks."""

    def get_orders(self) -> list[Any]:
        """Return the broker order book."""

    def place_gtt(
        self,
        trigger_type: str,
        symbol: str,
        exchange: str,
        trigger_values: list[float],
        last_price: float,
        orders: list[Mapping[str, Any]],
    ) -> str:
        """Place a GTT trigger and return its trigger id."""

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
        """Modify an existing GTT trigger in place and return its trigger id."""

    def delete_gtt(self, trigger_id: str) -> Any:
        """Delete an active GTT trigger."""

    def get_gtt(self, trigger_id: str) -> Any:
        """Fetch an individual GTT trigger."""


class KiteOrderClient:
    """Kite Connect implementation of the live order client."""

    def __init__(
        self,
        kite: Any,
        mode: TradingMode = TradingMode.PAPER,
        enable_live_trading: bool = False,
        dry_run: bool = False,
    ) -> None:
        self._kite = kite
        self.mode = mode
        self.enable_live_trading = enable_live_trading
        self.dry_run = dry_run

    @classmethod
    def from_credentials(
        cls,
        api_key: str,
        access_token: str,
        mode: TradingMode = TradingMode.PAPER,
        enable_live_trading: bool = False,
        dry_run: bool = False,
    ) -> "KiteOrderClient":
        if not api_key or not access_token:
            raise BrokerError("KITE_API_KEY and KITE_ACCESS_TOKEN must be non-empty")
        try:
            from kiteconnect import KiteConnect  # type: ignore
        except ImportError as exc:
            raise BrokerError("kiteconnect not installed: pip install kiteconnect") from exc

        kite = KiteConnect(api_key=api_key)
        kite.set_access_token(access_token)
        return cls(kite, mode=mode, enable_live_trading=enable_live_trading, dry_run=dry_run)

    def place_order(self, request: OrderRequest) -> OrderSnapshot:
        self._assert_order_allowed()

        logger.info(
            "[KITE ORDER] {} {} {} qty={} type={} price={} trigger={}",
            request.side.value,
            request.exchange,
            request.symbol,
            request.quantity,
            request.order_type,
            request.price,
            request.trigger_price,
        )

        if self.dry_run:
            return OrderSnapshot(
                order_id=f"DRYRUN-{request.side.value}-{request.symbol}",
                status="COMPLETE",
                symbol=request.symbol,
                exchange=request.exchange,
                order_type=request.order_type,
                side=request.side.value,
                quantity=request.quantity,
                filled_quantity=request.quantity,
                average_price=float(request.price or request.trigger_price or 0.0),
                price=float(request.price or 0.0),
                trigger_price=float(request.trigger_price or 0.0),
                market_protection=float(request.market_protection or 0.0),
                status_message="dry_run=True; no real order sent",
            )

        params = self._build_place_order_params(request)
        logger.info("[KITE ORDER] payload={}", json.dumps(params, default=str, sort_keys=True))
        try:
            raw_order_id = self._kite.place_order(**params)
        except Exception as exc:
            logger.error("[KITE ORDER] placement failed: {}", exc)
            raise BrokerError(f"Kite order failed: {exc}") from exc

        order_id = self._extract_order_id(raw_order_id)
        logger.info("[KITE ORDER] placed order_id={}", order_id)
        return OrderSnapshot(
            order_id=order_id,
            status="PENDING",
            symbol=request.symbol,
            exchange=request.exchange,
            order_type=request.order_type,
            side=request.side.value,
            quantity=request.quantity,
            price=float(request.price or 0.0),
            trigger_price=float(request.trigger_price or 0.0),
            market_protection=float(request.market_protection or 0.0),
        )

    def cancel_order(self, order_id: str, variety: str = "regular") -> OrderSnapshot:
        self._assert_order_allowed()
        if self.dry_run:
            return OrderSnapshot(order_id=order_id, status="CANCELLED", status_message="dry_run cancel")
        try:
            self._kite.cancel_order(variety=variety, order_id=order_id)
        except Exception as exc:
            logger.error("[KITE ORDER] cancel failed order_id={}: {}", order_id, exc)
            raise BrokerError(f"Kite cancel failed: {exc}") from exc
        return OrderSnapshot(order_id=order_id, status="CANCELLED")

    def modify_order(
        self, order_id: str, *, price: float, quantity: Optional[int] = None, variety: str = "regular"
    ) -> OrderSnapshot:
        self._assert_order_allowed()
        logger.info("[KITE ORDER] modify order_id={} -> price={} qty={}", order_id, price, quantity)
        if self.dry_run:
            return OrderSnapshot(order_id=order_id, status="OPEN", price=float(price), status_message="dry_run modify")
        kwargs: dict[str, Any] = {"variety": variety, "order_id": order_id, "price": float(price)}
        if quantity is not None:
            kwargs["quantity"] = int(quantity)
        try:
            self._kite.modify_order(**kwargs)
        except Exception as exc:
            logger.error("[KITE ORDER] modify failed order_id={}: {}", order_id, exc)
            raise BrokerError(f"Kite modify failed: {exc}") from exc
        return self.get_order(order_id) or OrderSnapshot(order_id=order_id, status="OPEN", price=float(price))

    def get_order(self, order_id: str) -> Optional[OrderSnapshot]:
        try:
            for order in self._kite.orders():
                if str(order.get("order_id")) == str(order_id):
                    return OrderSnapshot.from_kite_order(order)

            if hasattr(self._kite, "order_history"):
                history = self._kite.order_history(order_id)
                if history:
                    return OrderSnapshot.from_kite_order(history[-1])
        except Exception as exc:
            logger.error("[KITE ORDER] status lookup failed order_id={}: {}", order_id, exc)
        return None

    def get_positions(self) -> Any:
        return self._kite.positions()

    def get_orders(self) -> list[Any]:
        try:
            return list(self._kite.orders())
        except Exception as exc:
            logger.error("[KITE ORDER] order book lookup failed: {}", exc)
            return []

    def place_gtt(
        self,
        trigger_type: str,
        symbol: str,
        exchange: str,
        trigger_values: list[float],
        last_price: float,
        orders: list[Mapping[str, Any]],
    ) -> str:
        self._assert_order_allowed()
        logger.info(
            "[KITE GTT] place payload={}",
            json.dumps(
                {
                    "trigger_type": trigger_type,
                    "condition": {"exchange": exchange, "tradingsymbol": symbol, "trigger_values": list(trigger_values), "last_price": last_price},
                    "orders": [dict(order) for order in orders],
                },
                default=str,
                sort_keys=True,
            ),
        )
        if self.dry_run:
            return f"DRYRUN-GTT-{symbol}"
        try:
            raw_response = self._kite.place_gtt(
                trigger_type=trigger_type,
                tradingsymbol=symbol,
                exchange=exchange,
                trigger_values=trigger_values,
                last_price=last_price,
                orders=orders,
            )
        except Exception as exc:
            logger.error("[KITE GTT] placement failed: {}", exc)
            raise BrokerError(f"Kite GTT placement failed: {exc}") from exc
        trigger_id = self._extract_trigger_id(raw_response)
        logger.info("[KITE GTT] placed trigger_id={}", trigger_id)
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
        self._assert_order_allowed()
        logger.info(
            "[KITE GTT] modify trigger_id={} payload={}",
            trigger_id,
            json.dumps(
                {
                    "trigger_type": trigger_type,
                    "condition": {"exchange": exchange, "tradingsymbol": symbol, "trigger_values": list(trigger_values), "last_price": last_price},
                    "orders": [dict(order) for order in orders],
                },
                default=str,
                sort_keys=True,
            ),
        )
        if self.dry_run:
            return str(trigger_id)
        try:
            raw_response = self._kite.modify_gtt(
                trigger_id=trigger_id,
                trigger_type=trigger_type,
                tradingsymbol=symbol,
                exchange=exchange,
                trigger_values=trigger_values,
                last_price=last_price,
                orders=orders,
            )
        except Exception as exc:
            logger.error("[KITE GTT] modify failed trigger_id={}: {}", trigger_id, exc)
            raise BrokerError(f"Kite GTT modify failed: {exc}") from exc
        modified_id = self._extract_trigger_id(raw_response) or str(trigger_id)
        logger.info("[KITE GTT] modified trigger_id={}", modified_id)
        return modified_id

    def delete_gtt(self, trigger_id: str) -> Any:
        self._assert_order_allowed()
        if self.dry_run:
            return {"trigger_id": trigger_id, "status": "deleted", "message": "dry_run delete"}
        try:
            return self._kite.delete_gtt(trigger_id)
        except Exception as exc:
            logger.error("[KITE GTT] delete failed trigger_id={}: {}", trigger_id, exc)
            raise BrokerError(f"Kite GTT delete failed: {exc}") from exc

    def get_gtt(self, trigger_id: str) -> Any:
        try:
            return self._kite.get_gtt(trigger_id)
        except Exception as exc:
            logger.error("[KITE GTT] lookup failed trigger_id={}: {}", trigger_id, exc)
            return None

    def _assert_order_allowed(self) -> None:
        if self.dry_run:
            return
        if self.mode != TradingMode.LIVE or not self.enable_live_trading:
            raise LiveTradingNotEnabledError()

    def _build_place_order_params(self, request: OrderRequest) -> dict[str, Any]:
        params: dict[str, Any] = {
            "variety": request.variety,
            "exchange": request.exchange,
            "tradingsymbol": request.symbol,
            "transaction_type": request.side.value,
            "quantity": request.quantity,
            "product": request.product,
            "order_type": self._kite_order_type(request.order_type),
            "validity": request.validity,
        }
        if request.price is not None:
            params["price"] = request.price
        if request.trigger_price is not None:
            params["trigger_price"] = request.trigger_price
        if request.market_protection is not None:
            params["market_protection"] = request.market_protection
        if request.tag:
            params["tag"] = request.tag[:20]
        return params

    def _kite_order_type(self, order_type: str) -> str:
        if order_type == "SL-M":
            return str(getattr(self._kite, "ORDER_TYPE_SLM", order_type))
        return order_type

    @staticmethod
    def _extract_order_id(raw_order_id: Any) -> str:
        if isinstance(raw_order_id, str):
            return raw_order_id
        if isinstance(raw_order_id, Mapping):
            return str(raw_order_id.get("order_id", raw_order_id))
        if isinstance(raw_order_id, list) and raw_order_id:
            first = raw_order_id[0]
            if isinstance(first, Mapping):
                return str(first.get("order_id", first))
        return str(raw_order_id)

    @staticmethod
    def _extract_trigger_id(raw_response: Any) -> str:
        if isinstance(raw_response, Mapping):
            data = raw_response.get("data")
            if isinstance(data, Mapping) and data.get("trigger_id") is not None:
                return str(data.get("trigger_id"))
            if raw_response.get("trigger_id") is not None:
                return str(raw_response.get("trigger_id"))
        return str(raw_response)