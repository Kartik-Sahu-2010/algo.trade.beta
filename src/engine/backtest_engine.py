"""
Backtest engine — iterates candles one-by-one, prevents lookahead bias.

Execution model (matches Pine Script process_orders_on_close=true):
  - At candle[i]: ask strategy for signal using candles[0..i]
  - If BUY signal: entry at candle[i].close
  - At candle[i+1] onward: check stop/target/force_exit using that candle's OHLC
  - Force exit: time-driven — close position at the OPEN of the candle that crosses
    force_exit_time (mirrors the live market square-off fired at force_exit_time)
"""
from __future__ import annotations

from src.core.logger import get_logger
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Optional

import pandas as pd
import pytz

from config.settings import StrategyConfig
from src.brokers.backtest_broker import BacktestBroker
from src.core.enums import ExitReason
from src.core.exceptions import RiskViolationError
from src.core.models import BacktestResult, Trade
from src.engine.metrics import (
    build_daily_pnl_df,
    build_equity_curve_df,
    build_monthly_pnl_df,
    calculate_metrics,
)
from src.engine.risk_manager import RiskManager
from src.indicators.daily_reset_ema import add_daily_reset_emas
from src.strategies.base import BaseStrategy

logger = get_logger(__name__)

IST = pytz.timezone("Asia/Kolkata")


class BacktestEngine:
    """
    Runs a single strategy over historical candles.
    Returns a BacktestResult with trades, equity curve, and metrics.
    """

    def __init__(
        self,
        strategy: BaseStrategy,
        config: StrategyConfig,
        broker: Optional[BacktestBroker] = None,
        risk_manager: Optional[RiskManager] = None,
    ) -> None:
        self.strategy = strategy
        self.cfg = config
        self.broker = broker or BacktestBroker(fill_policy=config.fill_policy)
        self.risk = risk_manager or RiskManager(config)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def run(self, raw_df: pd.DataFrame) -> BacktestResult:
        """
        Run backtest on raw OHLCV DataFrame.
        Returns a BacktestResult with all trades and analytics.
        """
        logger.info(
            "Backtest start  strategy={}  candles={}  symbol={}",
            self.strategy.name,
            len(raw_df),
            self.cfg.symbol,
        )

        # Reset all stateful components
        self.strategy.reset()
        self.broker.reset()

        # Pre-compute all indicators up-front (no future leakage — EMA uses only past data)
        df = self._prepare_dataframe(raw_df)
        slow_ema_col = f"ema{self.cfg.slow_ema_length}"
        fast_ema_col = f"ema{self.cfg.fast_ema_length}"

        signal_rows = []

        for i in range(len(df)):
            row = df.iloc[i]
            ts = row["timestamp"]
            if ts.tzinfo is None:
                ts = IST.localize(ts)
            ts = ts.astimezone(IST)

            trade_date = ts.date()
            self.risk.reset_daily(trade_date)

            # --- Check existing open trades for exit conditions ---
            open_trades = self.broker.get_open_trades()
            is_force_exit = self._is_force_exit(ts, trade_date)

            for trade in list(open_trades):
                trade.exit_time = ts
                closed = self.broker.check_exit_on_candle(
                    trade=trade,
                    candle_high=float(row["high"]),
                    candle_low=float(row["low"]),
                    candle_close=float(row["close"]),
                    candle_open=float(row["open"]),
                    candle_timestamp=ts,
                    candle_slow_ema=float(row[slow_ema_col]) if slow_ema_col in row else None,
                    candle_fast_ema=float(row[fast_ema_col]) if fast_ema_col in row else None,
                    is_force_exit=is_force_exit,
                )
                if closed:
                    self.risk.record_trade_pnl(trade_date, trade.pnl)

            # --- Do not generate new signals if force exit time passed ---
            if is_force_exit:
                continue

            # --- Ask strategy for signal ---
            position_size = len(self.broker.get_open_trades())
            signal = self.strategy.on_candle(df, i, position_size)

            if signal and signal.is_entry:
                signal_rows.append(
                    {
                        "timestamp": signal.timestamp,
                        "side": signal.side.value,
                        "entry_price": signal.entry_price,
                        "stop_loss": signal.stop_loss,
                        "target": signal.target,
                        "reason": signal.reason,
                    }
                )
                try:
                    self.risk.validate_signal(
                        signal, trade_date, len(self.broker.get_open_trades())
                    )
                    entry_signal, entry_qty = self._entry_with_scale_out(signal)
                    trade = self.broker.place_order(entry_signal, entry_qty)
                    if trade:
                        trade.exit_time = ts  # initialise for same-candle safety
                except RiskViolationError as exc:
                    logger.warning("Risk rejection at {}: {}", ts, exc.reason)

        logger.info("Backtest complete  trades={}", len(self.broker.get_all_trades()))
        return self._build_result(df, signal_rows)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _entry_with_scale_out(self, signal) -> tuple:
        """
        Resolve the entry signal and quantity, applying dual-target scale-out.

        Dual target (backtest only) is ONE trade taken with two lots sharing a single
        stop: when price reaches the configured first-target R multiple (T1 — by default
        R/2, the midpoint between entry and the full target) one lot is booked as a
        partial exit, and the remaining lot rides to the full target. This stays a single
        Trade, so it does not increase the trade count; the broker handles the partial
        fill. Without dual target a single-lot entry on the original signal is returned.
        """
        time_be_meta = self._time_breakeven_metadata(signal)

        if not self.cfg.dual_target or self._risk_exceeds_dual_target_cap(signal):
            if time_be_meta:
                signal = replace(signal, metadata={**signal.metadata, **time_be_meta})
            return signal, self.cfg.quantity

        lot = self.cfg.quantity
        if signal.target > signal.entry_price:
            rr = float(self.cfg.risk_reward)
            t1_fraction = (self._t1_r_multiple() / rr) if rr > 0 else 0.5
            t1_target = signal.entry_price + t1_fraction * (signal.target - signal.entry_price)
        else:
            # Target-less strategy (e.g. EMA crossover): T1 is an R multiple of the hard-stop
            # risk. A risk-reference-only stop (e.g. Max Stop = 0) is not a tradable basis, so
            # there is nothing to scale against — skip scale-out and take a single lot.
            risk_points = signal.entry_price - signal.stop_loss
            no_real_stop = bool(signal.metadata.get("stop_loss_is_risk_reference"))
            if risk_points <= 0 or no_real_stop:
                if time_be_meta:
                    signal = replace(signal, metadata={**signal.metadata, **time_be_meta})
                return signal, self.cfg.quantity
            t1_target = signal.entry_price + self._effective_t1_r_multiple(signal) * risk_points
        scaled_signal = replace(
            signal,
            metadata={
                **signal.metadata,
                "scale_out_target": t1_target,
                "scale_out_qty": lot,
                "scale_out_done": False,
                "breakeven_on_partial": bool(self.cfg.dual_target_breakeven),
                "breakeven_buffer": self._breakeven_buffer_points(signal),
                "breakeven_buffer_r": float(getattr(self.cfg, "breakeven_buffer_r", 0.0) or 0.0),
                **time_be_meta,
            },
        )
        return scaled_signal, lot * 2

    def _risk_exceeds_dual_target_cap(self, signal) -> bool:
        """
        True when the dual-target risk cap is on and this trade's risk is too wide.

        Risk is the stop distance in points (entry - stop). When it exceeds the
        configured threshold the entry is taken as a single lot instead of the
        dual-target scale-out. A non-positive threshold leaves dual target unchanged.
        """
        if not getattr(self.cfg, "dual_target_risk_cap_enabled", False):
            return False
        threshold = float(getattr(self.cfg, "dual_target_max_risk_points", 0.0) or 0.0)
        if threshold <= 0:
            return False
        risk_points = float(signal.entry_price - signal.stop_loss)
        return risk_points > threshold

    def _time_breakeven_metadata(self, signal) -> dict:
        """
        Metadata stamped on every entry when time-based breakeven is enabled.

        The broker uses it to move the stop to breakeven once the trade has been open
        for `time_breakeven_minutes` without booking its first target. The buffer reuses
        the same breakeven buffer as the dual-target breakeven.
        """
        if not getattr(self.cfg, "time_breakeven_enabled", False):
            return {}
        return {
            "time_breakeven_enabled": True,
            "time_breakeven_minutes": float(getattr(self.cfg, "time_breakeven_minutes", 15.0) or 15.0),
            "time_breakeven_buffer": self._breakeven_buffer_points(signal),
        }

    def _t1_r_multiple(self) -> float:
        """
        R multiple at which the dual-target first lot (T1) books. A config value of 0
        means auto = risk_reward / 2 (the legacy half-target); any positive value is
        capped at risk_reward so T1 never exceeds the full target.
        """
        rr = float(self.cfg.risk_reward)
        t1_r = float(getattr(self.cfg, "dual_target_t1_r", 0.0) or 0.0)
        if t1_r <= 0:
            return rr / 2.0
        return min(t1_r, rr)

    def _effective_t1_r_multiple(self, signal) -> float:
        """
        T1 R multiple for the dual-target scale-out. RR strategies cap T1 at the full
        target (Risk:Reward). Target-less strategies (e.g. EMA crossover) have no RR, so
        T1 is the configured R multiple of the stop risk (default 1R).
        """
        if signal.target > signal.entry_price:
            return self._t1_r_multiple()
        t1_r = float(getattr(self.cfg, "dual_target_t1_r", 0.0) or 0.0)
        return t1_r if t1_r > 0 else 1.0

    def _breakeven_buffer_points(self, signal) -> float:
        buffer_r = float(getattr(self.cfg, "breakeven_buffer_r", 0.0) or 0.0)
        if buffer_r <= 0:
            return float(getattr(self.cfg, "breakeven_buffer_points", 0.0) or 0.0)

        risk = float(signal.metadata.get("risk") or signal.risk or 0.0)
        if risk <= 0:
            return 0.0

        max_buffer_r = max(0.0, self._effective_t1_r_multiple(signal))
        return min(buffer_r, max_buffer_r) * risk

    def _prepare_dataframe(self, raw: pd.DataFrame) -> pd.DataFrame:
        df = raw.copy()

        # Ensure timestamp is tz-aware IST
        if "timestamp" in df.columns:
            ts = pd.to_datetime(df["timestamp"])
            if ts.dt.tz is None:
                df["timestamp"] = ts.dt.tz_localize(IST)
            else:
                df["timestamp"] = ts.dt.tz_convert(IST)

        df = add_daily_reset_emas(
            df,
            fast_length=self.cfg.fast_ema_length,
            slow_length=self.cfg.slow_ema_length,
            timezone=self.cfg.timezone,
        )
        df = df.reset_index(drop=True)
        return df

    def _is_force_exit(self, ts: datetime, trade_date) -> bool:
        tz = pytz.timezone(self.cfg.timezone)
        force_exit = tz.localize(
            datetime(
                trade_date.year,
                trade_date.month,
                trade_date.day,
                self.cfg.force_exit_hour,
                self.cfg.force_exit_minute,
            )
        )
        return ts >= force_exit

    def _build_result(self, df: pd.DataFrame, signal_rows: list) -> BacktestResult:
        all_trades = self.broker.get_all_trades()
        trades_df = self._trades_to_df(all_trades)
        metrics = calculate_metrics(all_trades)
        equity_df = build_equity_curve_df(all_trades)
        daily_pnl = build_daily_pnl_df(all_trades)
        monthly_pnl = build_monthly_pnl_df(all_trades)

        # Drawdown curve from equity
        if not equity_df.empty:
            equity_df["peak"] = equity_df["equity"].cummax()
            equity_df["drawdown"] = equity_df["peak"] - equity_df["equity"]
        else:
            equity_df["peak"] = []
            equity_df["drawdown"] = []

        signals_df = (
            pd.DataFrame(signal_rows)
            if signal_rows
            else pd.DataFrame(
                columns=["timestamp", "side", "entry_price", "stop_loss", "target", "reason"]
            )
        )

        return BacktestResult(
            trades=trades_df,
            equity_curve=equity_df,
            drawdown_curve=equity_df[["timestamp", "drawdown"]].copy()
            if not equity_df.empty
            else pd.DataFrame(columns=["timestamp", "drawdown"]),
            signals_df=signals_df,
            candles_df=df,
            metrics=metrics,
            daily_pnl=daily_pnl,
            monthly_pnl=monthly_pnl,
        )

    @staticmethod
    def _trades_to_df(trades: list) -> pd.DataFrame:
        if not trades:
            return pd.DataFrame()
        rows = []
        for t in trades:
            rows.append(
                {
                    "trade_id": t.trade_id,
                    "symbol": t.symbol,
                    "side": t.side.value,
                    "entry_time": t.entry_time,
                    "exit_time": t.exit_time,
                    "entry_price": t.entry_price,
                    "exit_price": t.exit_price,
                    "quantity": t.quantity,
                    "stop_loss": t.stop_loss,
                    "target": t.target,
                    "pnl": t.pnl,
                    "pnl_percent": t.pnl_percent,
                    "exit_reason": t.exit_reason.value if t.exit_reason else None,
                    "status": t.status.value,
                    "duration_min": t.duration_minutes,
                    "risk": t.risk,
                    "r_multiple": t.r_multiple,
                    "exit_policy": t.metadata.get("exit_policy"),
                    "first_target": t.metadata.get("scale_out_target"),
                    "scaled_out": bool(t.metadata.get("scale_out_done", False)),
                    "partial_exit_price": t.metadata.get("partial_exit_price"),
                    "partial_exit_time": t.metadata.get("partial_exit_time"),
                    "partial_pnl": t.metadata.get("partial_pnl"),
                    "final_exit_price": t.metadata.get("final_exit_price"),
                    "breakeven_applied": bool(t.metadata.get("breakeven_applied", False)),
                    "breakeven_stop": t.metadata.get("breakeven_stop"),
                    "time_breakeven_applied": bool(t.metadata.get("time_breakeven_applied", False)),
                    "time_breakeven_stop": t.metadata.get("time_breakeven_stop"),
                    "time_breakeven_target": t.metadata.get("time_breakeven_target"),
                    "time_breakeven_time": t.metadata.get("time_breakeven_time"),
                    "stop_loss_is_risk_reference": t.metadata.get("stop_loss_is_risk_reference", False),
                }
            )
        return pd.DataFrame(rows)
