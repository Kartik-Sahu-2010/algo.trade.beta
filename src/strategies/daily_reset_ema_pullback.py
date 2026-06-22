"""
Daily-Reset EMA Pullback Strategy — Python port of the Pine Script strategy.

State machine (mirrors Pine Script variables exactly):
  IDLE                → sees clean candle above EMA20 → READY_FOR_PULLBACK
  READY_FOR_PULLBACK  → sees valid pullback AND ≥N prior clean candles → SETUP_ACTIVE
  SETUP_ACTIVE        → close breaks pullback_high     → emit BUY signal (IN_TRADE handled by engine)
  Any state           → reset conditions met           → IDLE

Pullback confirmation:
  A dip only counts as a valid pullback when it was preceded by at least
  `min_clean_candles_before_pullback` (default 2) consecutive candles that sit
  entirely above the fast EMA (low > fast EMA, so all of O/H/L/C are above it).
  The consecutive count resets whenever a candle is not fully above the fast EMA,
  the trend turns invalid, or a new trading day begins.

Entry rules (all must hold):
  - can_trade window active (session_start + wait_minutes ≤ now < force_exit)
  - in date range
  - uptrend (EMA20 > EMA50)
  - setup_active
  - close > pullback_high
  - current bar > pullback_bar_index (cannot enter on same pullback candle)
  - no open position

Reset triggers:
  - new trading day
  - trend invalid (EMA20 ≤ EMA50)
  - candle low ≤ EMA50 (touches_50)
  - not in can_trade window
  - existing open position
"""
from __future__ import annotations

from src.core.logger import get_logger
from datetime import date, datetime, timedelta
from typing import Optional

import pandas as pd
import pytz

from config.settings import StrategyConfig
from src.core.enums import Side, SignalType, StrategyState
from src.core.models import Signal
from src.strategies.base import BaseStrategy

logger = get_logger(__name__)

IST = pytz.timezone("Asia/Kolkata")


class DailyResetEMAPullbackStrategy(BaseStrategy):
    """
    Pine Script EMA pullback strategy with daily-reset EMAs.

    All state is owned by this class. The engine resets it via reset()
    at the start of each backtest run.
    """

    def __init__(self, config: StrategyConfig) -> None:
        self.cfg = config
        self._state = StrategyState.IDLE
        self._pullback_high: float = 0.0
        self._setup_low: float = float("inf")
        self._pullback_bar_index: int = -1
        self._clean_above_fast_count: int = 0
        self._current_trading_date: Optional[date] = None
        self._fast_col = f"ema{config.fast_ema_length}"
        self._slow_col = f"ema{config.slow_ema_length}"

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    def reset(self) -> None:
        self._state = StrategyState.IDLE
        self._pullback_high = 0.0
        self._setup_low = float("inf")
        self._pullback_bar_index = -1
        self._clean_above_fast_count = 0
        self._current_trading_date = None
        logger.debug("Strategy state reset")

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

        # --- Per-candle computed values ---
        ema20: float = float(row[self._fast_col])
        ema50: float = float(row[self._slow_col])
        o: float = float(row["open"])
        h: float = float(row["high"])
        lo: float = float(row["low"])
        c: float = float(row["close"])

        new_day = trade_date != self._current_trading_date
        if new_day:
            self._current_trading_date = trade_date

        in_date_range = self._in_date_range(trade_date)
        can_trade = self._can_trade(ts, trade_date, in_date_range)
        no_open_trade = position_size == 0

        # Indicator conditions
        up_trend = ema20 > ema50
        trend_invalid = ema20 <= ema50
        clean_above_20 = lo > ema20
        pullback_valid = lo < ema20 and lo > ema50
        touches_50 = lo <= ema50

        # --- RESET conditions ---
        should_reset = (
            new_day
            or trend_invalid
            or touches_50
            or not can_trade
            or not no_open_trade  # already in a trade → clear setup
        )

        if should_reset:
            if self._state in (StrategyState.READY_FOR_PULLBACK, StrategyState.SETUP_ACTIVE):
                reset_reason = self._reset_reason(
                    new_day, trend_invalid, touches_50, can_trade, no_open_trade
                )
                logger.debug("Setup reset at {} — {}", ts, reset_reason)
            self._state = StrategyState.IDLE
            self._clean_above_fast_count = 0

        if not can_trade or not in_date_range or not no_open_trade:
            self._clean_above_fast_count = 0
            return None

        # --- STATE MACHINE ---

        # Step 1: IDLE → READY_FOR_PULLBACK
        if (
            self._state == StrategyState.IDLE
            and up_trend
            and clean_above_20
        ):
            self._state = StrategyState.READY_FOR_PULLBACK
            logger.debug("State → READY_FOR_PULLBACK at {} (clean above EMA20)", ts)

        # Step 2: READY_FOR_PULLBACK → SETUP_ACTIVE
        # Requires ≥ min_clean_candles_before_pullback consecutive candles fully
        # above the fast EMA to have preceded this dip.
        elif (
            self._state == StrategyState.READY_FOR_PULLBACK
            and up_trend
            and pullback_valid
            and self._clean_above_fast_count >= self.cfg.min_clean_candles_before_pullback
        ):
            self._state = StrategyState.SETUP_ACTIVE
            self._pullback_high = h
            self._setup_low = lo
            self._pullback_bar_index = current_idx
            logger.debug(
                "State → SETUP_ACTIVE at {}  pullback_high={:.2f}  setup_low={:.2f}  "
                "clean_candles={}",
                ts,
                self._pullback_high,
                self._setup_low,
                self._clean_above_fast_count,
            )

        # Step 3: While SETUP_ACTIVE — update setup_low and check entry
        elif self._state == StrategyState.SETUP_ACTIVE:
            # Track the lowest low of the setup (Pine Script: setup_low := math.min(setup_low, low))
            self._setup_low = min(self._setup_low, lo)

            entry_condition = (
                up_trend
                and c > self._pullback_high
                and current_idx > self._pullback_bar_index
            )

            if entry_condition:
                risk = c - self._setup_low
                if risk <= 0:
                    logger.warning(
                        "Entry skipped at {} — risk={:.4f} ≤ 0", ts, risk
                    )
                    return None

                # Target stays anchored to the natural setup-low risk; only the stop
                # is tightened when the natural risk exceeds the configured cap.
                target = c + risk * self.cfg.risk_reward
                cap = self.cfg.max_stop_loss_points
                stop_capped = cap > 0 and risk > cap
                stop_loss = c - cap if stop_capped else self._setup_low
                effective_risk = c - stop_loss
                signal = Signal(
                    timestamp=ts,
                    symbol=self.cfg.symbol,
                    side=Side.BUY,
                    signal_type=SignalType.ENTRY,
                    reason="Close broke pullback high after valid EMA pullback",
                    entry_price=c,
                    stop_loss=stop_loss,
                    target=target,
                    metadata={
                        "ema20": ema20,
                        "ema50": ema50,
                        "pullback_high": self._pullback_high,
                        "setup_low": self._setup_low,
                        "risk": effective_risk,
                        "natural_risk": risk,
                        "stop_loss_capped": stop_capped,
                        "state_before": self._state.value,
                    },
                )
                # Reset setup after signal — Pine resets after entry
                self._state = StrategyState.IDLE
                self._pullback_high = 0.0
                self._setup_low = float("inf")
                self._pullback_bar_index = -1
                self._clean_above_fast_count = 0
                logger.info(
                    "BUY signal at {}  entry={:.2f}  sl={:.2f}  target={:.2f}  risk={:.2f}{}",
                    ts,
                    c,
                    signal.stop_loss,
                    target,
                    effective_risk,
                    f"  (capped from {risk:.2f})" if stop_capped else "",
                )
                return signal

        # Track consecutive candles fully above the fast EMA (low > fast EMA) in an
        # uptrend. Read by Step 2 (on the dip candle) to confirm the pullback, then
        # updated here so it reflects the run ending at the current candle.
        if up_trend and clean_above_20:
            self._clean_above_fast_count += 1
        else:
            self._clean_above_fast_count = 0

        return None

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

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
        touches_50: bool,
        can_trade: bool,
        no_open_trade: bool,
    ) -> str:
        reasons = []
        if new_day:
            reasons.append("new_day")
        if trend_invalid:
            reasons.append("trend_invalid")
        if touches_50:
            reasons.append("touches_ema50")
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
        return "DailyResetEMAPullback"
