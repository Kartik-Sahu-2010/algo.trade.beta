"""
Kite Connect broker — LIVE order placement.

SAFETY GATES (both must be satisfied to place any live order):
  1. config.mode == TradingMode.LIVE
  2. ENABLE_LIVE_TRADING=true in environment

If either gate fails, LiveTradingNotEnabledError is raised and NO order is sent.
Dry-run mode logs the order intent without placing it.
"""
from __future__ import annotations

from src.core.logger import get_logger
from datetime import datetime
from typing import List, Optional

from src.brokers.base import Broker
from src.core.enums import ExitReason, OrderType, Side, TradingMode, TradeStatus
from src.core.exceptions import BrokerError, LiveTradingNotEnabledError
from src.core.models import Signal, Trade

logger = get_logger(__name__)


class KiteBroker(Broker):
    """
    Live/paper order routing via Kite Connect.
    Instantiate only when you intend paper or live trading.
    """

    def __init__(
        self,
        api_key: str,
        access_token: str,
        mode: TradingMode = TradingMode.PAPER,
        enable_live_trading: bool = False,
        dry_run: bool = False,
    ) -> None:
        if not api_key or not access_token:
            raise BrokerError("KITE_API_KEY and KITE_ACCESS_TOKEN must be non-empty")

        self.mode = mode
        self.enable_live_trading = enable_live_trading
        self.dry_run = dry_run
        self._trades: List[Trade] = []

        try:
            from kiteconnect import KiteConnect  # type: ignore
            self._kite = KiteConnect(api_key=api_key)
            self._kite.set_access_token(access_token)
        except ImportError as exc:
            raise BrokerError("kiteconnect not installed: pip install kiteconnect") from exc

        logger.warning(
            "KiteBroker initialised in {} mode. live_gate={}  dry_run={}",
            mode.value,
            enable_live_trading,
            dry_run,
        )

    # ------------------------------------------------------------------
    # Safety gate
    # ------------------------------------------------------------------

    def _assert_live_allowed(self) -> None:
        """Raise if conditions for live trading are not met."""
        if self.mode != TradingMode.LIVE or not self.enable_live_trading:
            raise LiveTradingNotEnabledError()

    # ------------------------------------------------------------------
    # Broker interface
    # ------------------------------------------------------------------

    def place_order(self, signal: Signal, quantity: int) -> Optional[Trade]:
        self._assert_live_allowed()

        exchange = "NSE"
        transaction_type = (
            self._kite.TRANSACTION_TYPE_BUY
            if signal.side == Side.BUY
            else self._kite.TRANSACTION_TYPE_SELL
        )

        logger.info(
            "[KITE] {} order request  symbol={}  qty={}  price={:.2f}",
            signal.side.value,
            signal.symbol,
            quantity,
            signal.entry_price,
        )

        if self.dry_run:
            logger.info("[KITE DRY-RUN] Order NOT placed (dry_run=True)")
            return None

        try:
            order_id = self._kite.place_order(
                variety=self._kite.VARIETY_REGULAR,
                exchange=exchange,
                tradingsymbol=signal.symbol,
                transaction_type=transaction_type,
                quantity=quantity,
                product=self._kite.PRODUCT_MIS,
                order_type=self._kite.ORDER_TYPE_MARKET,
            )
            logger.info("[KITE] Order placed  order_id={}", order_id)
        except Exception as exc:
            logger.error("[KITE] Order placement failed: {}", exc)
            raise BrokerError(f"Kite order failed: {exc}") from exc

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
        self._assert_live_allowed()

        transaction_type = (
            self._kite.TRANSACTION_TYPE_SELL
            if trade.side == Side.BUY
            else self._kite.TRANSACTION_TYPE_BUY
        )

        logger.info(
            "[KITE] EXIT order request  id={}  symbol={}  qty={}  reason={}",
            trade.trade_id,
            trade.symbol,
            trade.quantity,
            reason.value,
        )

        if self.dry_run:
            logger.info("[KITE DRY-RUN] Exit NOT placed (dry_run=True)")
            return trade

        try:
            order_id = self._kite.place_order(
                variety=self._kite.VARIETY_REGULAR,
                exchange="NSE",
                tradingsymbol=trade.symbol,
                transaction_type=transaction_type,
                quantity=trade.quantity,
                product=self._kite.PRODUCT_MIS,
                order_type=self._kite.ORDER_TYPE_MARKET,
            )
            logger.info("[KITE] Exit order placed  order_id={}", order_id)
        except Exception as exc:
            logger.error("[KITE] Exit order failed: {}", exc)
            raise BrokerError(f"Kite exit order failed: {exc}") from exc

        trade.exit_time = datetime.now()
        trade.close_trade(exit_price, trade.exit_time, reason)
        return trade

    def get_open_trades(self) -> List[Trade]:
        return [t for t in self._trades if t.is_open]

    def get_all_trades(self) -> List[Trade]:
        return list(self._trades)

    def get_positions(self) -> dict:
        try:
            return self._kite.positions()
        except Exception as exc:
            logger.error("get_positions failed: {}", exc)
            return {}

    def get_orders(self) -> list:
        try:
            return self._kite.orders()
        except Exception as exc:
            logger.error("get_orders failed: {}", exc)
            return []

    def get_margins(self) -> dict:
        try:
            return self._kite.margins()
        except Exception as exc:
            logger.error("get_margins failed: {}", exc)
            return {}
