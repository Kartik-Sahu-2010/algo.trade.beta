"""
Risk manager — validates every trade before the broker places it.
Used identically in backtest, paper, and live modes.
"""
from __future__ import annotations

from src.core.logger import get_logger
from datetime import date
from typing import Dict

from config.settings import StrategyConfig
from src.core.exceptions import RiskViolationError
from src.core.models import Signal

logger = get_logger(__name__)


class RiskManager:
    """
    Stateless per-trade validator + daily-loss tracker.
    Call validate_signal() before place_order().
    Call record_trade_pnl() after each closed trade.
    Call reset_daily() at the start of each trading day.
    """

    def __init__(self, config: StrategyConfig) -> None:
        self.cfg = config
        self._daily_pnl: Dict[date, float] = {}
        self._daily_trade_count: Dict[date, int] = {}

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def validate_signal(
        self,
        signal: Signal,
        current_date: date,
        open_trade_count: int = 0,
    ) -> None:
        """
        Raise RiskViolationError if the signal violates any rule.
        If this returns without raising, the trade is safe to place.
        """
        self._check_entry_price(signal)
        self._check_stop_and_target(signal)
        self._check_risk_positive(signal)
        self._check_no_duplicate_trade(open_trade_count)
        self._check_daily_trade_limit(current_date)
        self._check_daily_loss_limit(current_date)
        self._check_quantity_limit()
        self._check_capital_per_trade(signal)
        logger.debug(
            "Risk check passed  symbol={}  entry={:.2f}  sl={:.2f}  tgt={:.2f}",
            signal.symbol,
            signal.entry_price,
            signal.stop_loss,
            signal.target,
        )

    def record_trade_pnl(self, trade_date: date, pnl: float) -> None:
        self._daily_pnl[trade_date] = self._daily_pnl.get(trade_date, 0.0) + pnl
        self._daily_trade_count[trade_date] = (
            self._daily_trade_count.get(trade_date, 0) + 1
        )
        logger.debug(
            "Recorded trade pnl={:.2f}  date={}  cumulative={:.2f}",
            pnl,
            trade_date,
            self._daily_pnl[trade_date],
        )

    def reset_daily(self, trade_date: date) -> None:
        self._daily_pnl.setdefault(trade_date, 0.0)
        self._daily_trade_count.setdefault(trade_date, 0)

    def daily_pnl(self, trade_date: date) -> float:
        return self._daily_pnl.get(trade_date, 0.0)

    # ------------------------------------------------------------------
    # Individual checks
    # ------------------------------------------------------------------

    def _check_entry_price(self, signal: Signal) -> None:
        if signal.entry_price != signal.entry_price or signal.entry_price <= 0:
            raise RiskViolationError(
                f"Entry price is invalid: {signal.entry_price}"
            )

    def _check_stop_and_target(self, signal: Signal) -> None:
        # Some strategies manage exits purely on a signal (e.g. an EMA crossover) and
        # carry no fixed stop or target. They opt out of the level checks explicitly.
        if signal.metadata.get("no_fixed_stop_target"):
            return
        if signal.stop_loss <= 0 or signal.stop_loss != signal.stop_loss:
            raise RiskViolationError(
                f"Stop loss is invalid: {signal.stop_loss}"
            )
        if signal.target <= 0 or signal.target != signal.target:
            raise RiskViolationError(
                f"Target is invalid: {signal.target}"
            )
        if signal.stop_loss >= signal.entry_price:
            raise RiskViolationError(
                f"Stop loss {signal.stop_loss:.2f} must be below entry {signal.entry_price:.2f}"
            )
        if signal.target <= signal.entry_price:
            raise RiskViolationError(
                f"Target {signal.target:.2f} must be above entry {signal.entry_price:.2f}"
            )

    def _check_risk_positive(self, signal: Signal) -> None:
        if signal.metadata.get("no_fixed_stop_target"):
            return
        risk = signal.risk
        if risk <= 0:
            raise RiskViolationError(
                f"Risk per unit must be > 0, got {risk:.4f}"
            )

    def _check_no_duplicate_trade(self, open_trade_count: int) -> None:
        if open_trade_count >= 1:
            raise RiskViolationError(
                "Already in a trade — pyramiding is disabled"
            )

    def _check_daily_trade_limit(self, current_date: date) -> None:
        count = self._daily_trade_count.get(current_date, 0)
        if count >= self.cfg.max_trades_per_day:
            raise RiskViolationError(
                f"Max trades/day limit reached ({count}/{self.cfg.max_trades_per_day})"
            )

    def _check_daily_loss_limit(self, current_date: date) -> None:
        cumulative = self._daily_pnl.get(current_date, 0.0)
        if cumulative <= -self.cfg.max_daily_loss:
            raise RiskViolationError(
                f"Daily loss limit breached: {cumulative:.2f} ≤ -{self.cfg.max_daily_loss:.2f}"
            )

    def _check_capital_per_trade(self, signal: Signal) -> None:
        capital_needed = signal.entry_price * self.cfg.quantity
        if capital_needed > self.cfg.max_capital_per_trade:
            raise RiskViolationError(
                f"Capital required {capital_needed:.2f} > max {self.cfg.max_capital_per_trade:.2f}"
            )

    def _check_quantity_limit(self) -> None:
        if self.cfg.quantity > self.cfg.max_quantity:
            raise RiskViolationError(
                f"Quantity {self.cfg.quantity} > max_quantity {self.cfg.max_quantity}"
            )
