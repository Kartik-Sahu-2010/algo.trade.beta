"""
Daily-reset EMA pullback variant.

Same entry and target calculation as DailyResetEMAPullbackStrategy, but setup
and trade invalidation happen only when a candle closes below the slow EMA.
Open trades ignore stop-loss fills; they exit on target, slow-EMA close, or the
engine's force-exit safety.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Optional

import pandas as pd
import pytz

from config.settings import StrategyConfig
from src.core.enums import Side, SignalType, StrategyState
from src.core.logger import get_logger
from src.core.models import Signal
from src.strategies.base import BaseStrategy

logger = get_logger(__name__)

IST = pytz.timezone("Asia/Kolkata")
TARGET_OR_SLOW_EMA_CLOSE_EXIT = "TARGET_OR_SLOW_EMA_CLOSE"


class DailyResetEMAPullbackCloseExitStrategy(BaseStrategy):
    """
    EMA pullback strategy that uses setup low for risk/target calculation only.

    Entry:
      - fast daily-reset EMA > slow daily-reset EMA
      - clean candle above fast EMA
      - pullback dips below fast EMA and closes at/above slow EMA
      - later candle closes above pullback high

    Exit policy is carried in signal metadata and applied by the broker.
    """

    def __init__(self, config: StrategyConfig) -> None:
        self.cfg = config
        self._state = StrategyState.IDLE
        self._pullback_high: float = 0.0
        self._setup_low: float = float("inf")
        self._pullback_bar_index: int = -1
        self._current_trading_date: Optional[date] = None
        self._fast_col = f"ema{config.fast_ema_length}"
        self._slow_col = f"ema{config.slow_ema_length}"

    def reset(self) -> None:
        self._state = StrategyState.IDLE
        self._pullback_high = 0.0
        self._setup_low = float("inf")
        self._pullback_bar_index = -1
        self._current_trading_date = None
        logger.debug("Close-exit strategy state reset")

    def on_candle(
        self,
        candles: pd.DataFrame,
        current_idx: int,
        position_size: int = 0,
    ) -> Optional[Signal]:
        row = candles.iloc[current_idx]
        ts: datetime = row["timestamp"]
        if ts.tzinfo is None:
            ts = IST.localize(ts)
        else:
            ts = ts.astimezone(IST)

        trade_date = ts.date()
        fast_ema = float(row[self._fast_col])
        slow_ema = float(row[self._slow_col])
        high = float(row["high"])
        low = float(row["low"])
        close = float(row["close"])

        new_day = trade_date != self._current_trading_date
        if new_day:
            self._current_trading_date = trade_date

        in_date_range = self._in_date_range(trade_date)
        can_trade = self._can_trade(ts, trade_date, in_date_range)
        no_open_trade = position_size == 0

        up_trend = fast_ema > slow_ema
        trend_invalid = fast_ema <= slow_ema
        clean_above_fast = low > fast_ema
        closes_below_slow = close < slow_ema
        pullback_valid = low < fast_ema and close >= slow_ema

        should_reset = (
            new_day
            or trend_invalid
            or closes_below_slow
            or not can_trade
            or not no_open_trade
        )

        if should_reset:
            if self._state in (StrategyState.READY_FOR_PULLBACK, StrategyState.SETUP_ACTIVE):
                reset_reason = self._reset_reason(
                    new_day, trend_invalid, closes_below_slow, can_trade, no_open_trade
                )
                logger.debug("Close-exit setup reset at {} - {}", ts, reset_reason)
            self._state = StrategyState.IDLE

        if not can_trade or not in_date_range or not no_open_trade:
            return None

        if self._state == StrategyState.IDLE and up_trend and clean_above_fast:
            self._state = StrategyState.READY_FOR_PULLBACK
            logger.debug("Close-exit state -> READY_FOR_PULLBACK at {}", ts)

        elif self._state == StrategyState.READY_FOR_PULLBACK and up_trend and pullback_valid:
            self._state = StrategyState.SETUP_ACTIVE
            self._pullback_high = high
            self._setup_low = low
            self._pullback_bar_index = current_idx
            logger.debug(
                "Close-exit state -> SETUP_ACTIVE at {}  pullback_high={:.2f}  setup_low={:.2f}",
                ts,
                self._pullback_high,
                self._setup_low,
            )

        elif self._state == StrategyState.SETUP_ACTIVE:
            self._setup_low = min(self._setup_low, low)
            entry_condition = (
                up_trend
                and not closes_below_slow
                and close > self._pullback_high
                and current_idx > self._pullback_bar_index
            )

            if entry_condition:
                risk = close - self._setup_low
                if risk <= 0:
                    logger.warning("Close-exit entry skipped at {} - risk={:.4f}", ts, risk)
                    return None

                # Target stays anchored to the natural setup-low risk; the stop (here a
                # risk reference only) is tightened when the natural risk exceeds the cap.
                target = close + risk * self.cfg.risk_reward
                cap = self.cfg.max_stop_loss_points
                stop_capped = cap > 0 and risk > cap
                stop_loss = close - cap if stop_capped else self._setup_low
                effective_risk = close - stop_loss
                signal = Signal(
                    timestamp=ts,
                    symbol=self.cfg.symbol,
                    side=Side.BUY,
                    signal_type=SignalType.ENTRY,
                    reason="Close broke pullback high; exit on target or close below slow EMA",
                    entry_price=close,
                    stop_loss=stop_loss,
                    target=target,
                    metadata={
                        "ema_fast": fast_ema,
                        "ema_slow": slow_ema,
                        "pullback_high": self._pullback_high,
                        "setup_low": self._setup_low,
                        "risk": effective_risk,
                        "natural_risk": risk,
                        "stop_loss_capped": stop_capped,
                        "exit_policy": TARGET_OR_SLOW_EMA_CLOSE_EXIT,
                        "slow_ema_col": self._slow_col,
                        "stop_loss_is_risk_reference": True,
                        "state_before": self._state.value,
                    },
                )
                self._state = StrategyState.IDLE
                self._pullback_high = 0.0
                self._setup_low = float("inf")
                self._pullback_bar_index = -1
                logger.info(
                    "BUY signal at {}  entry={:.2f}  risk_ref={:.2f}  target={:.2f}  risk={:.2f}{}",
                    ts,
                    close,
                    signal.stop_loss,
                    target,
                    effective_risk,
                    f"  (capped from {risk:.2f})" if stop_capped else "",
                )
                return signal

        return None

    def _in_date_range(self, trade_date: date) -> bool:
        if not self.cfg.use_date_filter:
            return True
        return self.cfg.from_date <= trade_date <= self.cfg.to_date

    def _can_trade(self, ts: datetime, trade_date: date, in_date_range: bool) -> bool:
        if not in_date_range:
            return False

        tz = pytz.timezone(self.cfg.timezone)
        session_open = tz.localize(
            datetime(
                trade_date.year,
                trade_date.month,
                trade_date.day,
                self.cfg.session_start_hour,
                self.cfg.session_start_minute,
            )
        )
        trade_start = session_open + timedelta(minutes=self.cfg.wait_minutes_after_open)
        force_exit = tz.localize(
            datetime(
                trade_date.year,
                trade_date.month,
                trade_date.day,
                self.cfg.force_exit_hour,
                self.cfg.force_exit_minute,
            )
        )
        return trade_start <= ts < force_exit

    @staticmethod
    def _reset_reason(
        new_day: bool,
        trend_invalid: bool,
        closes_below_slow: bool,
        can_trade: bool,
        no_open_trade: bool,
    ) -> str:
        reasons = []
        if new_day:
            reasons.append("new_day")
        if trend_invalid:
            reasons.append("trend_invalid")
        if closes_below_slow:
            reasons.append("close_below_slow_ema")
        if not can_trade:
            reasons.append("outside_trade_window")
        if not no_open_trade:
            reasons.append("open_trade_exists")
        return ", ".join(reasons) or "unknown"

    @property
    def state(self) -> StrategyState:
        return self._state

    @property
    def name(self) -> str:
        return "DailyResetEMAPullbackCloseExit"