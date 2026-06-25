"""Strategy insight matrix for option strike and EMA comparisons."""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Iterable

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from config.settings import StrategyConfig
from src.core.enums import FillPolicy, TradingMode
from src.data.cache import DataCache
from src.data.kite_data_provider import KiteDataProvider
from src.engine.backtest_engine import BacktestEngine
from src.strategies.registry import create_strategy, get_strategy_definition
from src.ui.backtest.data import fetch_nfo_strikes, kite_credentials, raw_kite, resolve_nfo_token
from src.ui.backtest.models import BacktestFormValues
from src.ui.components.metrics_cards import estimate_trade_costs


INSIGHT_EMA_PROFILES: tuple[tuple[int, int], ...] = ((9, 21), (18, 40))
INSIGHT_WAIT_MINUTES = 45
INSIGHT_STRIKES_EACH_SIDE = 4

_INSIGHT_STATE_KEY = "_strategy_insight_result"
_INDEX_LTP_KEYS = {
    "NIFTY": "NSE:NIFTY 50",
    "BANKNIFTY": "NSE:NIFTY BANK",
    "FINNIFTY": "NSE:NIFTY FIN SERVICE",
    "MIDCPNIFTY": "NSE:NIFTY MID SELECT",
}


@dataclass(frozen=True)
class StrategyInsightResult:
    summary: pd.DataFrame
    daily_pnl: pd.DataFrame
    errors: tuple[str, ...]
    strikes: tuple[int, ...]
    center_strike: int
    center_source: str


def render_strategy_insight_tab(values: BacktestFormValues) -> None:
    st.html(
        """
        <div class="compact-section-title">
            <i class="fa-solid fa-magnifying-glass-chart" aria-hidden="true"></i>
            <span>Strategy Insight</span>
        </div>
        """
    )

    if values.asset_type != "Option" or values.data_source != "Kite Connect":
        st.info("Strategy Insight requires Option mode with Kite Connect data.")
        return

    signature = strategy_insight_signature(values)
    cached = st.session_state.get(_INSIGHT_STATE_KEY)
    result = cached["result"] if cached and cached.get("signature") == signature else None

    action_col, profile_col = st.columns([1, 3])
    with action_col:
        run_clicked = st.button(
            "\uf002  Run Strategy Insight",
            type="primary",
            width="stretch",
            key="bt_strategy_insight_run",
        )
    with profile_col:
        st.caption(
            f"RR 1:{values.rr:g} | wait after open 45 min | both CE/PE | "
            "four strikes below and above the current market strike"
        )

    if run_clicked:
        result = run_strategy_insight(values)
        st.session_state[_INSIGHT_STATE_KEY] = {"signature": signature, "result": result}

    if result is None:
        st.info("Run the insight scan to compare EMA 9/21 against EMA 18/40 across the strike basket.")
        return

    _render_insight_result(result)


def strategy_insight_signature(values: BacktestFormValues) -> tuple[object, ...]:
    return (
        values.strategy_key,
        values.asset_type,
        values.data_source,
        values.opt_underlying,
        str(values.opt_expiry),
        int(values.opt_strike),
        values.timeframe,
        str(values.from_date),
        str(values.to_date),
        int(values.effective_qty),
        int(values.max_trades),
        float(values.max_daily_loss),
        float(values.max_capital),
        values.fill_policy,
        float(values.rr),
        float(values.max_stop_loss_points),
        bool(values.dual_target),
        float(values.dual_target_t1_r),
        bool(values.dual_target_breakeven),
        float(values.breakeven_buffer_r),
        bool(values.time_breakeven_enabled),
        float(values.time_breakeven_minutes),
        bool(values.dual_target_risk_cap_enabled),
        float(values.dual_target_max_risk_points),
        int(values.force_exit_h),
        int(values.force_exit_m),
    )


def run_strategy_insight(values: BacktestFormValues) -> StrategyInsightResult:
    available_strikes = fetch_nfo_strikes(values.opt_underlying, values.opt_expiry)
    fallback_strike = int(values.opt_strike)
    center_strike, center_source = resolve_center_strike(
        values.opt_underlying,
        available_strikes,
        fallback_strike,
    )
    strikes = tuple(build_strike_basket(available_strikes, center_strike, INSIGHT_STRIKES_EACH_SIDE))
    if not strikes:
        return StrategyInsightResult(
            summary=pd.DataFrame(),
            daily_pnl=pd.DataFrame(),
            errors=("No option strikes were available for the selected expiry.",),
            strikes=tuple(),
            center_strike=center_strike,
            center_source=center_source,
        )

    try:
        provider = _kite_provider()
    except Exception as exc:
        return StrategyInsightResult(
            summary=pd.DataFrame(),
            daily_pnl=pd.DataFrame(),
            errors=(f"Kite setup failed: {exc}",),
            strikes=strikes,
            center_strike=center_strike,
            center_source=center_source,
        )

    definition = get_strategy_definition(values.strategy_key)
    summary_rows: list[dict[str, object]] = []
    daily_rows: list[dict[str, object]] = []
    errors: list[str] = []
    total_runs = len(strikes) * 2 * len(INSIGHT_EMA_PROFILES)
    completed = 0
    progress = st.progress(0.0, text="Preparing Strategy Insight...")

    for strike in strikes:
        for option_type in ("CE", "PE"):
            symbol = f"{values.opt_underlying} {strike} {option_type}"
            token = resolve_nfo_token(values.opt_underlying, values.opt_expiry, float(strike), option_type)
            if token is None:
                errors.append(f"Missing contract: {symbol} {values.opt_expiry}")
                completed += len(INSIGHT_EMA_PROFILES)
                progress.progress(completed / total_runs, text=f"Skipped {symbol}")
                continue

            try:
                candles = provider.get_historical_candles(token, values.from_date, values.to_date, values.timeframe)
            except Exception as exc:
                errors.append(f"Data failed for {symbol}: {exc}")
                completed += len(INSIGHT_EMA_PROFILES)
                progress.progress(completed / total_runs, text=f"Failed {symbol}")
                continue

            if candles.empty:
                errors.append(f"No candles returned for {symbol}")
                completed += len(INSIGHT_EMA_PROFILES)
                progress.progress(completed / total_runs, text=f"No data for {symbol}")
                continue

            for fast_ema, slow_ema in INSIGHT_EMA_PROFILES:
                profile = f"EMA {fast_ema}/{slow_ema}"
                progress.progress(
                    completed / total_runs,
                    text=f"Running {profile} - {symbol}",
                )
                try:
                    config = _strategy_config(values, token, symbol, fast_ema, slow_ema)
                    strategy = create_strategy(values.strategy_key, config)
                    result = BacktestEngine(strategy, config).run(candles)
                except Exception as exc:
                    errors.append(f"Backtest failed for {profile} {symbol}: {exc}")
                    completed += 1
                    continue

                summary_rows.append(
                    summarize_insight_trades(
                        result.trades,
                        strategy_name=definition.name,
                        profile=profile,
                        strike=strike,
                        option_type=option_type,
                        symbol=symbol,
                    )
                )
                daily_rows.extend(
                    _daily_pnl_rows(
                        result.trades,
                        strategy_name=definition.name,
                        profile=profile,
                        strike=strike,
                        option_type=option_type,
                    )
                )
                completed += 1

    progress.empty()
    return StrategyInsightResult(
        summary=pd.DataFrame(summary_rows),
        daily_pnl=pd.DataFrame(daily_rows),
        errors=tuple(errors),
        strikes=strikes,
        center_strike=center_strike,
        center_source=center_source,
    )


def build_strike_basket(
    available_strikes: Iterable[int],
    center_strike: int | float,
    each_side: int = INSIGHT_STRIKES_EACH_SIDE,
) -> list[int]:
    strikes = sorted({int(strike) for strike in available_strikes})
    if not strikes:
        step = 50
        center = int(round(float(center_strike) / step) * step)
        return [center + offset * step for offset in range(-each_side, each_side + 1) if center + offset * step > 0]

    center = min(strikes, key=lambda strike: abs(strike - float(center_strike)))
    center_idx = strikes.index(center)
    start = max(0, center_idx - each_side)
    end = min(len(strikes), center_idx + each_side + 1)
    target_size = each_side * 2 + 1

    while end - start < target_size and (start > 0 or end < len(strikes)):
        if start > 0:
            start -= 1
        elif end < len(strikes):
            end += 1

    return strikes[start:end]


def resolve_center_strike(
    underlying: str,
    available_strikes: Iterable[int],
    fallback_strike: int,
) -> tuple[int, str]:
    strikes = sorted({int(strike) for strike in available_strikes})
    ltp_key = _INDEX_LTP_KEYS.get(underlying.upper())
    if ltp_key:
        try:
            kite = raw_kite()
            if kite is not None:
                payload = kite.ltp([ltp_key])
                last_price = float(payload[ltp_key]["last_price"])
                if strikes:
                    return min(strikes, key=lambda strike: abs(strike - last_price)), f"live {underlying} LTP {last_price:,.2f}"
                return int(round(last_price / 50) * 50), f"live {underlying} LTP {last_price:,.2f}"
        except Exception:
            pass
    if strikes:
        return min(strikes, key=lambda strike: abs(strike - float(fallback_strike))), "selected strike fallback"
    return fallback_strike, "selected strike fallback"


def summarize_insight_trades(
    trades: pd.DataFrame,
    *,
    strategy_name: str,
    profile: str,
    strike: int,
    option_type: str,
    symbol: str,
) -> dict[str, object]:
    closed = _closed_trades(trades)
    total_trades = len(closed)
    wins = closed[closed["pnl"].astype(float) > 0] if not closed.empty else pd.DataFrame()
    losses = closed[closed["pnl"].astype(float) <= 0] if not closed.empty else pd.DataFrame()
    gross_pnl = float(closed["pnl"].astype(float).sum()) if not closed.empty else 0.0
    costs = estimate_trade_costs(closed)

    return {
        "Strategy": profile,
        "Strategy Name": strategy_name,
        "Option": option_type,
        "Strike": int(strike),
        "Symbol": symbol,
        "Avg Loss Point": round(_average_points(losses), 2),
        "Avg Win Point": round(_average_points(wins), 2),
        "Total Net P&L": round(gross_pnl - costs["total_cost"], 2),
        "Win %": round((len(wins) / total_trades * 100) if total_trades else 0.0, 2),
        "Total Trade": total_trades,
        "Winning Trade": len(wins),
        "Sharpe Ratio": round(_sharpe(closed), 2) if total_trades > 1 else None,
    }


def build_strategy_day_heatmap(daily_pnl: pd.DataFrame, profile: str) -> go.Figure:
    if daily_pnl.empty:
        return go.Figure()

    df = daily_pnl[daily_pnl["Strategy"] == profile].copy()
    if df.empty:
        return go.Figure()

    heatmap = (
        df.pivot_table(index="Contract", columns="Day", values="Total P&L", aggfunc="sum", fill_value=0.0)
        .sort_index()
        .sort_index(axis=1)
    )

    fig = go.Figure(
        go.Heatmap(
            x=heatmap.columns,
            y=heatmap.index,
            z=heatmap.values,
            colorscale=[[0, "#dc3545"], [0.5, "#ffffff"], [1, "#28a745"]],
            zmid=0,
            colorbar=dict(title="P&L"),
            hovertemplate="%{y}<br>%{x}<br>P&L: ₹%{z:,.0f}<extra></extra>",
        )
    )
    fig.update_layout(
        title=f"{profile} Daily P&L Heatmap",
        template="plotly_white",
        height=max(340, min(780, 180 + 24 * len(heatmap.index))),
        margin=dict(l=90, r=20, t=45, b=45),
        xaxis_title="Trading Day",
        yaxis_title="Strike / Side",
    )
    return fig


def _render_insight_result(result: StrategyInsightResult) -> None:
    st.caption(
        f"Center strike: {result.center_strike} ({result.center_source}) | "
        f"Strike basket: {', '.join(str(strike) for strike in result.strikes)}"
    )

    if result.summary.empty:
        st.warning("No Strategy Insight rows were generated.")
    else:
        st.dataframe(
            result.summary[_summary_columns()],
            hide_index=True,
            width="stretch",
            column_config={
                "Total Net P&L": st.column_config.NumberColumn(format="₹ %.2f"),
                "Win %": st.column_config.NumberColumn(format="%.2f%%"),
                "Avg Loss Point": st.column_config.NumberColumn(format="%.2f"),
                "Avg Win Point": st.column_config.NumberColumn(format="%.2f"),
                "Sharpe Ratio": st.column_config.NumberColumn(format="%.2f"),
            },
        )

    if not result.daily_pnl.empty:
        profiles = [f"EMA {fast}/{slow}" for fast, slow in INSIGHT_EMA_PROFILES]
        heatmap_tabs = st.tabs(profiles)
        for profile, tab in zip(profiles, heatmap_tabs):
            with tab:
                st.plotly_chart(build_strategy_day_heatmap(result.daily_pnl, profile), width="stretch")

    if result.errors:
        with st.expander("Unavailable contracts / errors", expanded=False):
            for error in result.errors:
                st.write(f"- {error}")


def _summary_columns() -> list[str]:
    return [
        "Strategy",
        "Option",
        "Strike",
        "Avg Loss Point",
        "Avg Win Point",
        "Total Net P&L",
        "Win %",
        "Total Trade",
        "Winning Trade",
        "Sharpe Ratio",
    ]


def _kite_provider() -> KiteDataProvider:
    api_key, access_token = kite_credentials()
    if not api_key or not access_token:
        raise ValueError("Kite credentials not found")
    return KiteDataProvider(api_key, access_token, cache=DataCache("data/cache"))


def _strategy_config(
    values: BacktestFormValues,
    instrument_token: int,
    symbol: str,
    fast_ema: int,
    slow_ema: int,
) -> StrategyConfig:
    return StrategyConfig(
        strategy_key=values.strategy_key,
        symbol=symbol,
        exchange="NFO",
        instrument_token=instrument_token,
        timeframe=values.timeframe,
        from_date=values.from_date,
        to_date=values.to_date,
        fast_ema_length=fast_ema,
        slow_ema_length=slow_ema,
        risk_reward=float(values.rr),
        max_stop_loss_points=float(values.max_stop_loss_points),
        wait_minutes_after_open=INSIGHT_WAIT_MINUTES,
        force_exit_hour=int(values.force_exit_h),
        force_exit_minute=int(values.force_exit_m),
        quantity=int(values.effective_qty),
        max_quantity=max(100, int(values.effective_qty)),
        max_trades_per_day=int(values.max_trades),
        max_daily_loss=float(values.max_daily_loss),
        max_capital_per_trade=float(values.max_capital),
        fill_policy=FillPolicy(values.fill_policy),
        mode=TradingMode.BACKTEST,
        dual_target=bool(values.dual_target),
        dual_target_t1_r=float(values.dual_target_t1_r),
        dual_target_breakeven=bool(values.dual_target_breakeven),
        breakeven_buffer_r=float(values.breakeven_buffer_r),
        time_breakeven_enabled=bool(values.time_breakeven_enabled),
        time_breakeven_minutes=float(values.time_breakeven_minutes),
        dual_target_risk_cap_enabled=bool(values.dual_target_risk_cap_enabled),
        dual_target_max_risk_points=float(values.dual_target_max_risk_points),
    )


def _closed_trades(trades: pd.DataFrame) -> pd.DataFrame:
    if trades.empty or "pnl" not in trades.columns:
        return pd.DataFrame(columns=["pnl", "entry_price", "exit_price", "quantity", "exit_time"])
    closed = trades.copy()
    if "status" in closed.columns:
        closed = closed[closed["status"].isin(["CLOSED", "AMBIGUOUS"])]
    return closed.dropna(subset=["pnl"])


def _average_points(trades: pd.DataFrame) -> float:
    if trades.empty or not {"entry_price", "exit_price"}.issubset(trades.columns):
        return 0.0
    return float((trades["exit_price"].astype(float) - trades["entry_price"].astype(float)).abs().mean())


def _sharpe(trades: pd.DataFrame) -> float | None:
    if trades.empty or len(trades) < 2:
        return None
    pnls = trades["pnl"].astype(float)
    std = float(pnls.std(ddof=0))
    if std == 0:
        return None
    return float(pnls.mean() / std * math.sqrt(252))


def _daily_pnl_rows(
    trades: pd.DataFrame,
    *,
    strategy_name: str,
    profile: str,
    strike: int,
    option_type: str,
) -> list[dict[str, object]]:
    closed = _closed_trades(trades)
    if closed.empty or not {"exit_time", "pnl"}.issubset(closed.columns):
        return []
    closed = closed.dropna(subset=["exit_time", "pnl"]).copy()
    if closed.empty:
        return []
    closed["Day"] = pd.to_datetime(closed["exit_time"]).dt.date.astype(str)
    closed["pnl"] = closed["pnl"].astype(float)
    daily = closed.groupby("Day", as_index=False)["pnl"].sum()
    contract = f"{option_type} {int(strike)}"
    return [
        {
            "Strategy": profile,
            "Strategy Name": strategy_name,
            "Contract": contract,
            "Option": option_type,
            "Strike": int(strike),
            "Day": row["Day"],
            "Total P&L": round(float(row["pnl"]), 2),
        }
        for _, row in daily.iterrows()
    ]