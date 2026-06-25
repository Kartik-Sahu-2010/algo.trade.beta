"""Multi-strike robustness sweep for option strategies.

Runs the configured strategy across many strikes (CE and PE) over the same period
so the Quant Tests tab can judge *durability/confidence* — does the edge hold across
the whole option chain, or only on one cherry-picked strike?

This is UI-layer orchestration (it loads data and drives the engine, like
``runner.py``). The cross-strike verdict math lives in
``src.engine.quant_analysis.aggregate_durability`` and is unit-tested there.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd
import streamlit as st

from config.settings import StrategyConfig
from src.core.enums import FillPolicy, TradingMode
from src.core.logger import get_logger
from src.engine.backtest_engine import BacktestEngine
from src.engine.quant_analysis import DurabilityVerdict, aggregate_durability
from src.strategies.registry import create_strategy
from src.ui.backtest.data import (
    fetch_nfo_strikes,
    kite_credentials,
    resolve_nfo_token,
    resolve_nfo_tradingsymbol,
)
from src.ui.backtest.models import BacktestFormValues

logger = get_logger(__name__)


@dataclass(frozen=True)
class SweepConfig:
    underlying: str
    expiry: object
    center_strike: float
    strike_count: int
    timeframe: str
    from_date: object
    to_date: object
    fast_ema: int
    slow_ema: int
    rr: float
    max_stop_loss_points: float
    wait_min: int
    force_exit_h: int
    force_exit_m: int
    quantity: int
    max_trades: int
    max_daily_loss: float
    max_capital: float
    fill_policy: str
    strategy_key: str
    dual_target: bool = False
    dual_target_t1_r: float = 0.0
    dual_target_breakeven: bool = False
    breakeven_buffer_r: float = 0.0
    time_breakeven_enabled: bool = False
    time_breakeven_minutes: float = 15.0
    dual_target_risk_cap_enabled: bool = False
    dual_target_max_risk_points: float = 0.0


def sweep_signature(values: BacktestFormValues, strike_count: int) -> tuple:
    return (
        values.opt_underlying, str(values.opt_expiry), int(values.opt_strike), int(strike_count),
        values.timeframe, str(values.from_date), str(values.to_date),
        values.fast_ema, values.slow_ema, values.rr, values.max_stop_loss_points, values.wait_min,
        values.force_exit_h, values.force_exit_m, values.effective_qty,
        values.max_trades, values.max_daily_loss, values.max_capital,
        values.fill_policy, values.strategy_key, bool(values.dual_target),
        float(values.dual_target_t1_r),
        bool(values.dual_target_breakeven), float(values.breakeven_buffer_r),
        bool(values.time_breakeven_enabled), float(values.time_breakeven_minutes),
        bool(values.dual_target_risk_cap_enabled), float(values.dual_target_max_risk_points),
    )


def select_strikes(underlying: str, expiry, center_strike: float, count: int) -> list[float]:
    """Pick the ``count`` available strikes nearest to the configured strike."""
    available = fetch_nfo_strikes(underlying, expiry)
    if not available:
        return []
    nearest = sorted(available, key=lambda s: abs(float(s) - float(center_strike)))[:count]
    return sorted(float(s) for s in nearest)


def can_run_sweep(values: BacktestFormValues) -> bool:
    return values.asset_type == "Option" and values.data_source == "Kite Connect"


def run_multi_strike_sweep(values: BacktestFormValues, strike_count: int) -> DurabilityVerdict | None:
    api_key, access_token = kite_credentials()
    if not api_key or not access_token:
        st.error("Kite credentials not found. Open **Kite Auth**, log in, then return to run the sweep.")
        return None

    strikes = select_strikes(values.opt_underlying, values.opt_expiry, float(values.opt_strike), strike_count)
    if not strikes:
        st.error("Could not load the option chain for the chosen underlying/expiry. Is Kite connected?")
        return None

    provider = _build_provider(api_key, access_token)
    if provider is None:
        return None

    cfg = _sweep_config(values, strike_count)
    variants: list[dict] = []
    total = len(strikes) * 2
    done = 0
    skipped: list[str] = []
    progress = st.progress(0.0, text="Starting multi-strike sweep...")

    for strike in strikes:
        for opt_type in ("CE", "PE"):
            done += 1
            label = f"{int(strike)} {opt_type}"
            progress.progress(done / total, text=f"Backtesting {values.opt_underlying} {label} ({done}/{total})")
            try:
                pnls = _backtest_variant(provider, cfg, strike, opt_type, values.opt_underlying)
            except Exception as exc:  # one bad strike must not abort the whole sweep
                logger.warning("Sweep variant {} failed: {}", label, exc)
                skipped.append(f"{label} (error)")
                continue
            if pnls is None:
                skipped.append(f"{label} (no data)")
                continue
            variants.append({"label": label, "strike": strike, "opt_type": opt_type, "pnls": pnls})

    progress.empty()

    if not variants:
        st.warning("No strike variant produced usable data. Check Kite session, expiry, and date range.")
        return None

    verdict = aggregate_durability(variants)
    if skipped:
        verdict.note = f"{len(skipped)} variant(s) skipped: {', '.join(skipped[:8])}{'…' if len(skipped) > 8 else ''}"
    return verdict


def _build_provider(api_key: str, access_token: str):
    try:
        from src.data.cache import DataCache
        from src.data.kite_data_provider import KiteDataProvider

        return KiteDataProvider(api_key, access_token, cache=DataCache("data/cache"))
    except Exception as exc:
        st.error(f"Could not initialise Kite provider: {exc}")
        return None


def _sweep_config(values: BacktestFormValues, strike_count: int) -> SweepConfig:
    return SweepConfig(
        underlying=values.opt_underlying,
        expiry=values.opt_expiry,
        center_strike=float(values.opt_strike),
        strike_count=strike_count,
        timeframe=values.timeframe,
        from_date=values.from_date,
        to_date=values.to_date,
        fast_ema=values.fast_ema,
        slow_ema=values.slow_ema,
        rr=values.rr,
        max_stop_loss_points=float(values.max_stop_loss_points),
        wait_min=int(values.wait_min),
        force_exit_h=int(values.force_exit_h),
        force_exit_m=int(values.force_exit_m),
        quantity=int(values.effective_qty),
        max_trades=int(values.max_trades),
        max_daily_loss=float(values.max_daily_loss),
        max_capital=float(values.max_capital),
        fill_policy=values.fill_policy,
        strategy_key=values.strategy_key,
        dual_target=bool(values.dual_target),
        dual_target_t1_r=float(values.dual_target_t1_r),
        dual_target_breakeven=bool(values.dual_target_breakeven),
        breakeven_buffer_r=float(values.breakeven_buffer_r),
        time_breakeven_enabled=bool(values.time_breakeven_enabled),
        time_breakeven_minutes=float(values.time_breakeven_minutes),
        dual_target_risk_cap_enabled=bool(values.dual_target_risk_cap_enabled),
        dual_target_max_risk_points=float(values.dual_target_max_risk_points),
    )


def _run_series_trades(
    provider,
    cfg: SweepConfig,
    strike: float,
    opt_type: str,
    underlying: str,
    dual_target: bool | None = None,
) -> pd.DataFrame | None:
    """Backtest one strike/type over the full range; return the raw trades DataFrame.

    `dual_target` overrides ``cfg.dual_target`` when provided, so the rolling sweep can
    run the same strikes both with and without scale-out for a side-by-side ledger.
    """
    token = resolve_nfo_token(underlying, cfg.expiry, strike, opt_type)
    if token is None:
        return None
    candles = provider.get_historical_candles(token, cfg.from_date, cfg.to_date, cfg.timeframe)
    if candles is None or candles.empty:
        return None
    use_dual = cfg.dual_target if dual_target is None else dual_target

    symbol = resolve_nfo_tradingsymbol(underlying, cfg.expiry, strike, opt_type) or f"{underlying}{int(strike)}{opt_type}"
    config = sweep_strategy_config(cfg, symbol, token, use_dual)
    strategy = create_strategy(cfg.strategy_key, config)
    result = BacktestEngine(strategy, config).run(candles)
    return result.trades


def sweep_strategy_config(cfg: SweepConfig, symbol: str, token: int, use_dual: bool) -> StrategyConfig:
    """Build the StrategyConfig for one sweep leg. Kept pure/separate so the knob wiring
    (every SweepConfig field reaching StrategyConfig) is unit-testable."""
    return StrategyConfig(
        strategy_key=cfg.strategy_key,
        symbol=symbol,
        exchange="NFO",
        instrument_token=token,
        timeframe=cfg.timeframe,
        from_date=cfg.from_date,
        to_date=cfg.to_date,
        fast_ema_length=cfg.fast_ema,
        slow_ema_length=cfg.slow_ema,
        risk_reward=cfg.rr,
        max_stop_loss_points=cfg.max_stop_loss_points,
        wait_minutes_after_open=cfg.wait_min,
        force_exit_hour=cfg.force_exit_h,
        force_exit_minute=cfg.force_exit_m,
        quantity=cfg.quantity,
        max_quantity=max(100, int(cfg.quantity)),
        max_trades_per_day=cfg.max_trades,
        max_daily_loss=cfg.max_daily_loss,
        max_capital_per_trade=cfg.max_capital,
        fill_policy=FillPolicy(cfg.fill_policy),
        mode=TradingMode.BACKTEST,
        dual_target=bool(use_dual),
        dual_target_t1_r=float(cfg.dual_target_t1_r),
        dual_target_breakeven=bool(cfg.dual_target_breakeven),
        breakeven_buffer_r=float(cfg.breakeven_buffer_r),
        time_breakeven_enabled=bool(cfg.time_breakeven_enabled),
        time_breakeven_minutes=float(cfg.time_breakeven_minutes),
        dual_target_risk_cap_enabled=bool(cfg.dual_target_risk_cap_enabled),
        dual_target_max_risk_points=float(cfg.dual_target_max_risk_points),
    )


def _backtest_variant(provider, cfg: SweepConfig, strike: float, opt_type: str, underlying: str) -> np.ndarray | None:
    trades = _run_series_trades(provider, cfg, strike, opt_type, underlying)
    if trades is None:
        return None
    return _variant_pnls(trades)


def _variant_pnls(trades: pd.DataFrame) -> np.ndarray:
    if trades is None or trades.empty or "pnl" not in trades.columns:
        return np.array([], dtype=float)
    closed = trades.copy()
    if "status" in closed.columns:
        closed = closed[closed["status"].isin(["CLOSED", "AMBIGUOUS"])]
    closed = closed.dropna(subset=["pnl"])
    return closed["pnl"].astype(float).to_numpy()
