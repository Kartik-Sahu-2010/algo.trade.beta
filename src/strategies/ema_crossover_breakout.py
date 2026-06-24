"""
EMA Crossover Breakout strategy.

A self-contained strategy (not a variant of the EMA pullback) that trades the
confirmation of a bullish daily-reset EMA crossover.

Entry:
  - A bullish crossover happens: the fast daily-reset EMA crosses above the slow
    daily-reset EMA (prev fast <= prev slow AND fast > slow).
  - The candle that forms immediately after the crossover is the reference candle;
    its high is remembered.
  - Entry triggers when a *later* candle closes above that reference high. Entry is
    the close of that candle.

Risk / target:
  - Risk:Reward does not apply (there is no R-based target).
  - The stop comes from Max Stop Loss points: stop = entry - max_stop_loss_points.
    0 = no hard stop; the slow EMA at entry is then stored as a risk reference only.

Exit (carried in signal metadata, applied by the broker):
  - Bearish crossover (fast EMA back at/below slow EMA) -> exit at candle close.
  - Hard stop at entry - max_stop_loss_points, when configured (> 0).
  - With dual target on, the first lot books at T1 (an R-multiple of the Max Stop) and
    the remaining lot rides until the crossover.
  - The engine force-exit safety still squares off at the configured time.

Invalidation before entry (back to IDLE):
  - new trading day
  - outside the trade window
  - an open position already exists
  - a bearish crossover occurs while the setup is pending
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

BEARISH_CROSSOVER_EXIT = "BEARISH_CROSSOVER"


class EMACrossoverBreakoutStrategy(BaseStrategy):
    """
    Bullish EMA crossover with a breakout-of-reference-candle entry confirmation.

    State mapping (reuses the shared StrategyState values):
      IDLE                -> waiting for a bullish crossover
      READY_FOR_PULLBACK  -> crossover just happened; capture the next candle's high
      SETUP_ACTIVE        -> reference high captured; waiting for a close above it
    """

    def __init__(self, config: StrategyConfig) -> None:
        self.cfg = config
        self._state = StrategyState.IDLE
        self._reference_high: float = 0.0
        self._reference_bar_index: int = -1
        self._prev_fast: float = float("nan")
        self._prev_slow: float = float("nan")
        self._current_trading_date: Optional[date] = None
        self._fast_col = f"ema{config.fast_ema_length}"
        self._slow_col = f"ema{config.slow_ema_length}"

    def reset(self) -> None:
        self._state = StrategyState.IDLE
        self._reference_high = 0.0
        self._reference_bar_index = -1
        self._prev_fast = float("nan")
        self._prev_slow = float("nan")
        self._current_trading_date = None
        logger.debug("EMA crossover breakout strategy state reset")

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
        close = float(row["close"])

        prev_fast = self._prev_fast
        prev_slow = self._prev_slow
        # Record this candle's EMAs for the next call before any early return below.
        self._prev_fast = fast_ema
        self._prev_slow = slow_ema

        new_day = trade_date != self._current_trading_date
        if new_day:
            self._current_trading_date = trade_date

        in_date_range = self._in_date_range(trade_date)
        can_trade = self._can_trade(ts, trade_date, in_date_range)
        no_open_trade = position_size == 0

        have_prev = prev_fast == prev_fast and prev_slow == prev_slow  # NaN guard
        bullish_crossover = have_prev and prev_fast <= prev_slow and fast_ema > slow_ema
        bearish_crossover = fast_ema <= slow_ema

        should_reset = (
            new_day
            or not can_trade
            or not no_open_trade
            or bearish_crossover
        )
        if should_reset:
            if self._state in (StrategyState.READY_FOR_PULLBACK, StrategyState.SETUP_ACTIVE):
                logger.debug(
                    "Crossover setup reset at {} - {}",
                    ts,
                    self._reset_reason(new_day, can_trade, no_open_trade, bearish_crossover),
                )
            self._state = StrategyState.IDLE
            self._reference_high = 0.0
            self._reference_bar_index = -1

        if not can_trade or not in_date_range or not no_open_trade:
            return None

        # IDLE -> READY_FOR_PULLBACK: a bullish crossover arms the setup. The reference
        # candle is the *next* candle, captured on the following call.
        if self._state == StrategyState.IDLE and bullish_crossover:
            self._state = StrategyState.READY_FOR_PULLBACK
            logger.debug("Crossover state -> READY_FOR_PULLBACK at {} (bullish crossover)", ts)
            return None

        # READY_FOR_PULLBACK -> SETUP_ACTIVE: this is the candle immediately after the
        # crossover; remember its high as the breakout reference.
        if self._state == StrategyState.READY_FOR_PULLBACK:
            self._reference_high = high
            self._reference_bar_index = current_idx
            self._state = StrategyState.SETUP_ACTIVE
            logger.debug(
                "Crossover state -> SETUP_ACTIVE at {}  reference_high={:.2f}",
                ts,
                self._reference_high,
            )
            return None

        # SETUP_ACTIVE: enter when a later candle closes above the reference high.
        if self._state == StrategyState.SETUP_ACTIVE:
            entry_condition = (
                close > self._reference_high
                and current_idx > self._reference_bar_index
            )
            if entry_condition:
                entry = close
                # Max Stop Loss is the hard stop and the risk basis. 0 = no hard stop:
                # the trade then exits only on the bearish crossover (or force-exit) and
                # the slow EMA is stored as a risk reference for reporting only.
                max_stop = float(self.cfg.max_stop_loss_points)
                has_hard_stop = max_stop > 0
                stop_loss = entry - max_stop if has_hard_stop else slow_ema
                signal = Signal(
                    timestamp=ts,
                    symbol=self.cfg.symbol,
                    side=Side.BUY,
                    signal_type=SignalType.ENTRY,
                    reason="Close broke reference-candle high after bullish EMA crossover",
                    entry_price=entry,
                    stop_loss=stop_loss,
                    target=0.0,
                    metadata={
                        "ema_fast": fast_ema,
                        "ema_slow": slow_ema,
                        "reference_high": self._reference_high,
                        "exit_policy": BEARISH_CROSSOVER_EXIT,
                        "no_fixed_stop_target": True,
                        "has_hard_stop": has_hard_stop,
                        "stop_loss_is_risk_reference": not has_hard_stop,
                        "risk": max_stop if has_hard_stop else (entry - slow_ema),
                        "fast_ema_col": self._fast_col,
                        "slow_ema_col": self._slow_col,
                        "state_before": self._state.value,
                    },
                )
                self._state = StrategyState.IDLE
                self._reference_high = 0.0
                self._reference_bar_index = -1
                logger.info(
                    "BUY signal at {}  entry={:.2f}  stop={}  (exit on bearish crossover)",
                    ts,
                    entry,
                    f"{stop_loss:.2f}" if has_hard_stop else "none",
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
        can_trade: bool,
        no_open_trade: bool,
        bearish_crossover: bool,
    ) -> str:
        reasons = []
        if new_day:
            reasons.append("new_day")
        if not can_trade:
            reasons.append("outside_trade_window")
        if not no_open_trade:
            reasons.append("open_trade_exists")
        if bearish_crossover:
            reasons.append("bearish_crossover")
        return ", ".join(reasons) or "unknown"

    @property
    def state(self) -> StrategyState:
        return self._state

    @property
    def name(self) -> str:
        return "EMACrossoverBreakout"
