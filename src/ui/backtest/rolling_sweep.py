"""Rolling per-day ATM sweep for option strategies.

Unlike ``robustness.py`` (which runs a *fixed* set of strikes across the whole
period), this orchestration picks each day's strikes *relative to that day's
underlying level*. For every trading day it reads the index's daily OPEN, snaps
it to the nearest listed strike (the day's ATM), selects the ATM ± N neighbours,
and only counts that strike's trades on that day. Pooling by relative moneyness
(ATM, ATM+1, ATM-1, …) answers a sharper question than the fixed sweep: does the
edge hold for *whatever* is near-the-money each day, the way an intraday options
trader actually rolls strikes?

This is UI-layer orchestration (loads data, drives the engine like ``runner.py``
and ``robustness.py``). The cross-variant verdict math lives in
``src.engine.quant_analysis.aggregate_durability`` and is unit-tested there.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd
import streamlit as st

from src.core.logger import get_logger
from src.engine.quant_analysis import DurabilityVerdict, aggregate_durability
from src.ui.backtest.data import fetch_nfo_strikes, kite_credentials, resolve_nfo_token
from src.ui.backtest.models import BacktestFormValues
from src.ui.backtest.robustness import SweepConfig, _build_provider, _run_series_trades, _sweep_config
from src.ui.components.metrics_cards import estimate_trade_costs

logger = get_logger(__name__)

# Kite index tradingsymbols (NSE) used to read the daily OPEN that centres each day's ATM.
INDEX_SYMBOLS: dict[str, str] = {
    "NIFTY": "NIFTY 50",
    "BANKNIFTY": "NIFTY BANK",
    "FINNIFTY": "NIFTY FIN SERVICE",
    "MIDCPNIFTY": "NIFTY MID SELECT",
}


@dataclass
class RollingSweepResult:
    """Per-day rolling ATM sweep output: a confidence verdict plus a daily ledger."""

    verdict: DurabilityVerdict
    daily: pd.DataFrame
    days_traded: int
    strikes_per_day: int
    note: str = ""
    # The same per-day ledger recomputed for the opposite dual-target setting, so the
    # tab can show "with dual target" vs "without dual target" side by side.
    daily_alt: pd.DataFrame | None = None
    primary_dual_target: bool = False
    alt_dual_target: bool = False


def can_run_rolling_sweep(values: BacktestFormValues) -> bool:
    return values.asset_type == "Option" and values.data_source == "Kite Connect"


def rolling_signature(values: BacktestFormValues, offset_count: int) -> tuple:
    return (
        "rolling", values.opt_underlying, str(values.opt_expiry), int(offset_count),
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


def _offset_label(offset: int) -> str:
    if offset == 0:
        return "ATM"
    return f"ATM{offset:+d}"


def _daily_open_by_date(candles: pd.DataFrame) -> dict:
    """Map each trading date → that day's OPEN price from index daily candles."""
    if candles is None or candles.empty or "open" not in candles.columns:
        return {}
    df = candles.copy()
    df["d"] = pd.to_datetime(df["timestamp"]).dt.date
    # daily candles already have one row per day; keep the first open per date defensively.
    return {d: float(g["open"].iloc[0]) for d, g in df.groupby("d")}


def _series_pnls_by_date(trades: pd.DataFrame) -> dict:
    """Group one strike/type series' closed trades by entry date.

    Each date maps to ``{"pnls": ndarray, "cost": float}`` where ``cost`` is the
    estimated round-trip charges (brokerage, STT, exchange, SEBI, GST, stamp) for
    that day's trades, so the per-day ledger can show gross vs. net PnL.
    """
    if trades is None or trades.empty or "pnl" not in trades.columns:
        return {}
    closed = trades.copy()
    if "status" in closed.columns:
        closed = closed[closed["status"].isin(["CLOSED", "AMBIGUOUS"])]
    closed = closed.dropna(subset=["pnl", "entry_time"])
    if closed.empty:
        return {}
    closed["d"] = pd.to_datetime(closed["entry_time"]).dt.date
    out: dict = {}
    for d, g in closed.groupby("d"):
        out[d] = {
            "pnls": g["pnl"].astype(float).to_numpy(),
            "cost": estimate_trade_costs(g)["total_cost"],
        }
    return out


def _plan_day_strikes(open_price: float, strikes: list[int], offset_count: int) -> tuple[int, list[tuple[int, int]]]:
    """Return (atm_strike, [(strike, offset), …]) for one day, or (0, []) if unplaceable."""
    if not strikes:
        return 0, []
    atm = min(strikes, key=lambda s: abs(s - open_price))
    idx = strikes.index(atm)
    plan: list[tuple[int, int]] = []
    for offset in range(-offset_count, offset_count + 1):
        j = idx + offset
        if 0 <= j < len(strikes):
            plan.append((int(strikes[j]), offset))
    return int(atm), plan


def run_rolling_atm_sweep(values: BacktestFormValues, offset_count: int) -> RollingSweepResult | None:
    api_key, access_token = kite_credentials()
    if not api_key or not access_token:
        st.error("Kite credentials not found. Open **Kite Auth**, log in, then return to run the rolling sweep.")
        return None

    index_symbol = INDEX_SYMBOLS.get(values.opt_underlying)
    if index_symbol is None:
        st.error(f"No index spot mapping for **{values.opt_underlying}**. Supported: {', '.join(INDEX_SYMBOLS)}.")
        return None

    provider = _build_provider(api_key, access_token)
    if provider is None:
        return None

    underlying_token = provider.get_instrument_token(index_symbol, "NSE")
    if underlying_token is None:
        st.error(f"Could not resolve **{index_symbol}** spot token on NSE. Is Kite connected?")
        return None

    daily = provider.get_historical_candles(underlying_token, values.from_date, values.to_date, "day")
    open_by_date = _daily_open_by_date(daily)
    if not open_by_date:
        st.error("No daily index candles returned for this range — cannot determine each day's ATM.")
        return None

    strikes = fetch_nfo_strikes(values.opt_underlying, values.opt_expiry)
    if not strikes:
        st.error("Could not load the option chain for the chosen underlying/expiry. Is Kite connected?")
        return None

    # Plan each day's strikes from its OPEN, and collect the unique strikes we must fetch.
    day_plans: dict = {}
    needed_strikes: set[int] = set()
    for d, open_price in sorted(open_by_date.items()):
        atm, plan = _plan_day_strikes(open_price, strikes, offset_count)
        if not plan:
            continue
        day_plans[d] = {"open": open_price, "atm": atm, "plan": plan}
        needed_strikes.update(strike for strike, _ in plan)

    if not day_plans:
        st.warning("No tradable strikes could be planned for any day. Check the expiry vs. the date range.")
        return None

    cfg = _sweep_config(values, offset_count)
    # Run every strike both ways so the tab can compare with/without dual-target.
    series_by_mode = _fetch_series_pnls(provider, cfg, values.opt_underlying, sorted(needed_strikes))
    primary_dual = bool(cfg.dual_target)
    alt_dual = not primary_dual

    # Primary ledger reflects the current dual-target setting; it also feeds the verdict.
    daily_rows, buckets, days_traded = _build_daily_ledger(
        day_plans, series_by_mode[primary_dual], offset_count
    )
    # Alternate ledger is the opposite setting, shown as a second comparison table.
    alt_rows, _, _ = _build_daily_ledger(day_plans, series_by_mode[alt_dual], offset_count)

    variants_input = _bucket_variants(buckets, offset_count)
    if not variants_input:
        return RollingSweepResult(
            verdict=aggregate_durability([]),
            daily=_daily_with_totals(daily_rows),
            daily_alt=_daily_with_totals(alt_rows),
            primary_dual_target=primary_dual,
            alt_dual_target=alt_dual,
            days_traded=0,
            strikes_per_day=2 * offset_count + 1,
            note="No trades were produced on any planned strike across the period.",
        )

    verdict = aggregate_durability(variants_input)
    return RollingSweepResult(
        verdict=verdict,
        daily=_daily_with_totals(daily_rows),
        daily_alt=_daily_with_totals(alt_rows),
        primary_dual_target=primary_dual,
        alt_dual_target=alt_dual,
        days_traded=days_traded,
        strikes_per_day=2 * offset_count + 1,
    )


def _build_daily_ledger(day_plans: dict, series_pnls: dict, offset_count: int):
    """Pool one mode's per-(strike,date) PnLs into the per-day ledger rows + buckets.

    Returns ``(daily_rows, buckets, days_traded)`` where ``buckets`` keys are
    ``(offset, opt_type)`` for the durability verdict.
    """
    buckets: dict[tuple[int, str], list[float]] = {}
    daily_rows: list[dict] = []
    days_traded = 0
    for d in sorted(day_plans):
        info = day_plans[d]
        day_gross = 0.0
        day_cost = 0.0
        day_trades = 0
        day_wins = 0
        for strike, offset in info["plan"]:
            for opt_type in ("CE", "PE"):
                entry = series_pnls.get((strike, opt_type), {}).get(d)
                if entry is None:
                    continue
                pnls = entry["pnls"]
                if len(pnls) == 0:
                    continue
                buckets.setdefault((offset, opt_type), []).extend(pnls.tolist())
                day_gross += float(np.sum(pnls))
                day_cost += float(entry["cost"])
                day_trades += int(len(pnls))
                day_wins += int(np.sum(pnls > 0))
        if day_trades:
            days_traded += 1
        daily_rows.append({
            "Date": d,
            "Index Open": round(info["open"], 2),
            "ATM Strike": info["atm"],
            "Strikes": len(info["plan"]),
            "Trades": day_trades,
            "Wins": day_wins,
            "Gross PnL (₹)": round(day_gross, 2),
            "Costs (₹)": round(day_cost, 2),
            "Net PnL (₹)": round(day_gross - day_cost, 2),
        })
    return daily_rows, buckets, days_traded


def _daily_with_totals(daily_rows: list[dict]) -> pd.DataFrame:
    """Build the per-day ledger DataFrame with a trailing TOTAL row summing each numeric column.

    The TOTAL row leaves the non-additive label columns (Index Open, ATM Strike)
    blank. To stay Arrow-serialisable each column must keep one dtype, so Date is
    held as text and ATM Strike as a nullable integer.
    """
    df = pd.DataFrame(daily_rows)
    if df.empty:
        return df
    df["Date"] = df["Date"].astype(str)
    df["ATM Strike"] = df["ATM Strike"].astype("Int64")
    total = {
        "Date": "TOTAL",
        "Index Open": np.nan,
        "ATM Strike": pd.NA,
        "Strikes": int(df["Strikes"].sum()),
        "Trades": int(df["Trades"].sum()),
        "Wins": int(df["Wins"].sum()),
        "Gross PnL (₹)": round(float(df["Gross PnL (₹)"].sum()), 2),
        "Costs (₹)": round(float(df["Costs (₹)"].sum()), 2),
        "Net PnL (₹)": round(float(df["Net PnL (₹)"].sum()), 2),
    }
    out = pd.concat([df, pd.DataFrame([total])], ignore_index=True)
    out["ATM Strike"] = out["ATM Strike"].astype("Int64")
    return out


def _fetch_series_pnls(provider, cfg: SweepConfig, underlying: str, strikes: list[int]) -> dict:
    """Run the engine per (strike, type) for BOTH dual-target settings over the full range.

    Returns ``{dual_target_bool: {(strike, type): {date: {pnls, cost}}}}``. Candle data
    is fetched once and cached, so the second engine pass only re-runs the backtest.
    """
    out: dict[bool, dict[tuple[int, str], dict]] = {False: {}, True: {}}
    total = len(strikes) * 2
    done = 0
    progress = st.progress(0.0, text="Starting rolling ATM sweep...")
    for strike in strikes:
        for opt_type in ("CE", "PE"):
            done += 1
            progress.progress(done / total, text=f"Backtesting {underlying} {strike} {opt_type} ({done}/{total})")
            token = resolve_nfo_token(underlying, cfg.expiry, float(strike), opt_type)
            if token is None:
                continue
            for dual in (False, True):
                try:
                    trades = _run_series_trades(
                        provider, cfg, float(strike), opt_type, underlying, dual_target=dual
                    )
                except Exception as exc:  # one bad strike must not abort the whole sweep
                    logger.warning("Rolling series {} {} (dual={}) failed: {}", strike, opt_type, dual, exc)
                    continue
                if trades is None:
                    continue
                out[dual][(int(strike), opt_type)] = _series_pnls_by_date(trades)
    progress.empty()
    return out


def _bucket_variants(buckets: dict[tuple[int, str], list[float]], offset_count: int) -> list[dict]:
    """Order buckets (CE then PE, offset ascending) into aggregate_durability inputs."""
    variants: list[dict] = []
    for opt_type in ("CE", "PE"):
        for offset in range(-offset_count, offset_count + 1):
            pnls = buckets.get((offset, opt_type))
            if not pnls:
                continue
            variants.append({
                "label": f"{_offset_label(offset)} {opt_type}",
                "strike": float(offset),
                "opt_type": opt_type,
                "pnls": np.asarray(pnls, dtype=float),
            })
    return variants
