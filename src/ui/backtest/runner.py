"""Backtest execution orchestration for the Streamlit UI."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date

import pandas as pd
import streamlit as st

from config.settings import StrategyConfig
from src.core.enums import FillPolicy, TradingMode
from src.engine.backtest_engine import BacktestEngine
from src.strategies.registry import create_strategy, get_strategy_definition
from src.ui.backtest.data import load_from_csv, load_from_kite, resolve_nfo_token
from src.ui.backtest.models import BacktestFormValues, BacktestRunResult


@dataclass(frozen=True)
class ForwardTestRunResult:
    in_sample: object
    forward: object
    split_date: date
    in_sample_days: int
    forward_days: int
    split_pct: int
    params: dict[str, object]


def run_backtest(values: BacktestFormValues) -> BacktestRunResult:
    if values.fast_ema >= values.slow_ema:
        st.error("Fast EMA must be less than Slow EMA.")
        st.stop()
    if values.data_source == "CSV File" and not values.csv_path:
        st.error("Enter a CSV file path.")
        st.stop()

    instrument_token = _resolve_instrument_token(values)
    candles = _load_candles(values, instrument_token)
    if candles is None or candles.empty:
        st.stop()

    config = _build_strategy_config(values, instrument_token)
    definition = get_strategy_definition(values.strategy_key)

    with st.spinner(f"Running {definition.name} backtest..."):
        strategy = create_strategy(values.strategy_key, config)
        engine = BacktestEngine(strategy, config)
        try:
            result = engine.run(candles)
        except Exception as exc:
            st.error(f"Backtest error: {exc}")
            st.exception(exc)
            st.stop()

    return BacktestRunResult(
        result=result,
        params={
            "strategy_key": values.strategy_key,
            "strategy_name": definition.name,
            "fast_ema": values.fast_ema,
            "slow_ema": values.slow_ema,
            "symbol": values.symbol,
            "timeframe": values.timeframe,
        },
    )


def _resolve_instrument_token(values: BacktestFormValues) -> int:
    if values.asset_type != "Option":
        return 0
    if values.data_source != "Kite Connect":
        st.error("Option data requires **Kite Connect**. Switch the data source or use a CSV for stocks.")
        st.stop()
    with st.spinner(
        f"Looking up {values.opt_underlying} {int(values.opt_strike)} "
        f"{values.opt_type} {values.opt_expiry} in NFO..."
    ):
        token = resolve_nfo_token(
            values.opt_underlying,
            values.opt_expiry,
            float(values.opt_strike),
            values.opt_type,
        )
    if token is None:
        st.error(
            f"Option not found: **{values.opt_underlying} {int(values.opt_strike)} {values.opt_type}** "
            f"expiry {values.opt_expiry}.  \n"
            "Verify that the contract exists and Kite is connected."
        )
        st.stop()
    return token


def _load_candles(values: BacktestFormValues, instrument_token: int):
    if values.data_source == "Kite Connect":
        return load_from_kite(
            values.symbol,
            values.exchange,
            instrument_token,
            values.from_date,
            values.to_date,
            values.timeframe,
        )
    with st.spinner("Loading CSV..."):
        return load_from_csv(values.csv_path or "", values.from_date, values.to_date, values.timeframe)


def _build_strategy_config(values: BacktestFormValues, instrument_token: int) -> StrategyConfig:
    try:
        return StrategyConfig(
            strategy_key=values.strategy_key,
            symbol=values.symbol,
            exchange=values.exchange,
            instrument_token=instrument_token,
            timeframe=values.timeframe,
            from_date=values.from_date,
            to_date=values.to_date,
            fast_ema_length=values.fast_ema,
            slow_ema_length=values.slow_ema,
            risk_reward=values.rr,
            max_stop_loss_points=float(values.max_stop_loss_points),
            dual_target=bool(values.dual_target),
            dual_target_t1_r=float(values.dual_target_t1_r),
            dual_target_breakeven=bool(values.dual_target_breakeven),
            breakeven_buffer_r=float(values.breakeven_buffer_r),
            time_breakeven_enabled=bool(values.time_breakeven_enabled),
            time_breakeven_minutes=float(values.time_breakeven_minutes),
            dual_target_risk_cap_enabled=bool(values.dual_target_risk_cap_enabled),
            dual_target_max_risk_points=float(values.dual_target_max_risk_points),
            wait_minutes_after_open=int(values.wait_min),
            force_exit_hour=int(values.force_exit_h),
            force_exit_minute=int(values.force_exit_m),
            quantity=int(values.effective_qty),
            max_quantity=max(100, int(values.effective_qty)),
            max_trades_per_day=int(values.max_trades),
            max_daily_loss=float(values.max_daily_loss),
            max_capital_per_trade=float(values.max_capital),
            fill_policy=FillPolicy(values.fill_policy),
            mode=TradingMode.BACKTEST,
        )
    except Exception as exc:
        st.error(f"Invalid configuration: {exc}")
        st.stop()


def run_forward_test(values: BacktestFormValues, split_pct: int = 50) -> ForwardTestRunResult:
    if values.fast_ema >= values.slow_ema:
        st.error("Fast EMA must be less than Slow EMA.")
        st.stop()

    instrument_token = _resolve_instrument_token(values)
    candles = _load_candles(values, instrument_token)
    if candles is None or candles.empty:
        st.stop()

    ts = pd.to_datetime(candles["timestamp"])
    trading_days = sorted(ts.dt.date.unique())
    n = len(trading_days)

    if n < 6:
        st.error(f"Need at least 6 trading days to split — only {n} found in the selected range.")
        st.stop()

    split_idx = max(3, min(n - 3, int(n * split_pct / 100)))
    split_date = trading_days[split_idx]

    in_candles = candles[ts.dt.date < split_date].reset_index(drop=True)
    fwd_candles = candles[ts.dt.date >= split_date].reset_index(drop=True)

    config = _build_strategy_config(values, instrument_token)
    definition = get_strategy_definition(values.strategy_key)

    with st.spinner(f"In-sample ({split_pct}% · {split_idx} days)..."):
        result_in = BacktestEngine(create_strategy(values.strategy_key, config), config).run(in_candles)

    with st.spinner(f"Forward test ({100 - split_pct}% · {n - split_idx} days)..."):
        result_fwd = BacktestEngine(create_strategy(values.strategy_key, config), config).run(fwd_candles)

    return ForwardTestRunResult(
        in_sample=result_in,
        forward=result_fwd,
        split_date=split_date,
        in_sample_days=split_idx,
        forward_days=n - split_idx,
        split_pct=split_pct,
        params={
            "strategy_key": values.strategy_key,
            "strategy_name": definition.name,
            "symbol": values.symbol,
            "timeframe": values.timeframe,
        },
    )
