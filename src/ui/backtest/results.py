"""Backtest page header, empty state, and result rendering."""
from __future__ import annotations

import math

import pandas as pd
import streamlit as st

from src.core.models import BacktestResult
from src.ui.backtest.models import BacktestFormValues
from src.ui.backtest.quant_tests import render_quant_tests_tab
from src.ui.backtest.strategy_insights import render_strategy_insight_tab
from src.ui.components.charts import (
    build_candlestick_chart,
    build_daily_pnl_chart,
    build_daily_points_chart,
    build_daily_trade_count_chart,
    build_drawdown_chart,
    build_equity_curve,
    build_hourly_pnl_heatmap,
    render_lightweight_chart,
)
from src.ui.components.metrics_cards import render_backtest_overview
from src.ui.components.tables import (
    download_signals_csv,
    download_trades_csv,
    render_signals_table,
    render_trade_table,
)


def render_header() -> None:
    st.html(
        """
        <section class="backtest-hero">
            <div class="backtest-hero-icon"><i class="fa-solid fa-chart-line" aria-hidden="true"></i></div>
            <div>
                <h1>Backtest</h1>
                <p>Evaluate registered strategies with controlled historical execution assumptions.</p>
            </div>
        </section>
        """
    )


def render_empty_state() -> None:
    st.html(
        """
        <div class="empty-state-panel">
            <i class="fa-solid fa-circle-info" aria-hidden="true"></i>
            <span>Configure parameters in the left panel, then run the backtest to generate results.</span>
        </div>
        """
    )
    with st.expander("Getting started"):
        st.markdown(
            """
**Stock / Index** - select a symbol from the dropdown, pick a date range, then run.

**Option** - select underlying + expiry + strike + CE/PE. Requires Kite Connect.

**CSV file** - columns needed: `timestamp, open, high, low, close, volume`
            """
        )


def render_results(result, params: dict[str, object], values: BacktestFormValues | None = None) -> None:
    _render_result_header(params)
    tabs = st.tabs([
        "\uf080  Overview", "\uf1fe  Analytics Charts", "\uf201  Chart", "\uf03a  Trades",
        "\uf0c3  Quant Tests", "\uf002  Strategy Insight", "\uf0e7  Forward Test"
    ])
    tab_overview, tab_analytics, tab_chart, tab_trades, tab_quant, tab_insight, tab_fwd = tabs

    with tab_overview:
        _render_overview(result)

    with tab_analytics:
        _render_analytics(result)

    with tab_chart:
        _render_chart(result, params, "single")

    with tab_trades:
        _render_trades(result, params, "single")

    with tab_quant:
        render_quant_tests_tab(result, params, "single", values)

    with tab_insight:
        if values is None:
            st.info("Strategy Insight is available after rendering the Backtest page controls.")
        else:
            render_strategy_insight_tab(values)

    with tab_fwd:
        _render_forward_test_tab()


def render_dual_option_results(
    results: dict[str, object],
    params_by_leg: dict[str, dict[str, object]],
    values: BacktestFormValues | None = None,
) -> None:
    first_params = params_by_leg.get("CE") or params_by_leg.get("PE") or {}
    strategy_name = first_params.get("strategy_name", "Strategy")
    timeframe = first_params.get("timeframe", "")
    symbol = str(first_params.get("symbol", "Option")).replace(" CE", " BOTH").replace(" PE", " BOTH")
    combined_params = {"strategy_name": strategy_name, "symbol": symbol, "timeframe": timeframe}
    combined_result = _combine_option_results(results)
    _render_result_header(combined_params)

    tabs = st.tabs([
        "\uf080  Overview", "\uf1fe  Analytics Charts", "\uf201  Chart", "\uf03a  Trades",
        "\uf0c3  Quant Tests", "\uf002  Strategy Insight", "\uf0e7  Forward Test"
    ])
    tab_overview, tab_analytics, tab_chart, tab_trades, tab_quant, tab_insight, tab_fwd = tabs

    with tab_overview:
        _render_overview(combined_result)

    with tab_analytics:
        _render_analytics(combined_result)

    with tab_chart:
        st.subheader("Price Chart")
        leg_tabs = st.tabs(["CE", "PE"])
        for leg, leg_tab in zip(("CE", "PE"), leg_tabs):
            with leg_tab:
                if leg in results:
                    _render_chart(results[leg], params_by_leg[leg], f"both_{leg.lower()}", show_heading=False)

    with tab_trades:
        _render_trades(combined_result, combined_params, "both_combined")

    with tab_quant:
        render_quant_tests_tab(combined_result, combined_params, "both_combined", values)

    with tab_insight:
        if values is None:
            st.info("Strategy Insight is available after rendering the Backtest page controls.")
        else:
            render_strategy_insight_tab(values)

    with tab_fwd:
        _render_forward_test_tab(dual=True)


def _combine_option_results(results: dict[str, object]) -> BacktestResult:
    trades = _combine_leg_frames(results, "trades")
    signals = _combine_leg_frames(results, "signals_df")
    equity_curve = _build_combined_equity_curve(trades)
    drawdown_curve = (
        equity_curve[["timestamp", "drawdown"]].copy()
        if not equity_curve.empty
        else pd.DataFrame(columns=["timestamp", "drawdown"])
    )
    daily_pnl = _build_combined_daily_pnl(trades)
    monthly_pnl = _build_combined_monthly_pnl(trades)

    return BacktestResult(
        trades=trades,
        equity_curve=equity_curve,
        drawdown_curve=drawdown_curve,
        signals_df=signals,
        candles_df=pd.DataFrame(),
        metrics=_calculate_combined_metrics(trades),
        daily_pnl=daily_pnl,
        monthly_pnl=monthly_pnl,
    )


def _combine_leg_frames(results: dict[str, object], attr: str) -> pd.DataFrame:
    frames = []
    for leg in ("CE", "PE"):
        result = results.get(leg)
        if result is None:
            continue
        frame = getattr(result, attr)
        if frame.empty:
            continue
        copy = frame.copy()
        copy.insert(0, "leg", leg)
        frames.append(copy)
    if not frames:
        return pd.DataFrame()
    combined = pd.concat(frames, ignore_index=True)
    sort_col = "exit_time" if "exit_time" in combined.columns else "timestamp"
    if sort_col in combined.columns:
        combined = combined.sort_values(sort_col, na_position="last").reset_index(drop=True)
    return combined


def _build_combined_equity_curve(trades: pd.DataFrame) -> pd.DataFrame:
    if trades.empty:
        return pd.DataFrame(columns=["timestamp", "equity", "pnl", "peak", "drawdown"])
    closed = trades.dropna(subset=["exit_time", "pnl"]).copy()
    if closed.empty:
        return pd.DataFrame(columns=["timestamp", "equity", "pnl", "peak", "drawdown"])
    closed["timestamp"] = pd.to_datetime(closed["exit_time"])
    closed["pnl"] = closed["pnl"].astype(float)
    closed = closed.sort_values("timestamp")
    equity = closed[["timestamp", "pnl"]].copy()
    equity["equity"] = equity["pnl"].cumsum()
    equity["peak"] = equity["equity"].cummax()
    equity["drawdown"] = equity["peak"] - equity["equity"]
    return equity[["timestamp", "equity", "pnl", "peak", "drawdown"]]


def _build_combined_daily_pnl(trades: pd.DataFrame) -> pd.DataFrame:
    if trades.empty:
        return pd.DataFrame(columns=["date", "pnl"])
    closed = trades.dropna(subset=["exit_time", "pnl"]).copy()
    if closed.empty:
        return pd.DataFrame(columns=["date", "pnl"])
    closed["date"] = pd.to_datetime(closed["exit_time"]).dt.date
    closed["pnl"] = closed["pnl"].astype(float)
    return closed.groupby("date", as_index=False)["pnl"].sum()


def _build_combined_monthly_pnl(trades: pd.DataFrame) -> pd.DataFrame:
    if trades.empty:
        return pd.DataFrame(columns=["month", "pnl"])
    closed = trades.dropna(subset=["exit_time", "pnl"]).copy()
    if closed.empty:
        return pd.DataFrame(columns=["month", "pnl"])
    closed["month"] = pd.to_datetime(closed["exit_time"]).dt.strftime("%Y-%m")
    closed["pnl"] = closed["pnl"].astype(float)
    return closed.groupby("month", as_index=False)["pnl"].sum()


def _calculate_combined_metrics(trades: pd.DataFrame) -> dict[str, object]:
    if trades.empty or "pnl" not in trades.columns:
        return _empty_metrics()

    closed = trades.copy()
    if "status" in closed.columns:
        closed = closed[closed["status"].isin(["CLOSED", "AMBIGUOUS"])]
    closed = closed.dropna(subset=["pnl"])
    if closed.empty:
        return _empty_metrics()

    if "exit_time" in closed.columns:
        closed = closed.sort_values("exit_time", na_position="last")
    pnls = closed["pnl"].astype(float)
    wins = closed[pnls > 0]
    losses = closed[pnls <= 0]

    total_pnl = float(pnls.sum())
    gross_profit = float(wins["pnl"].astype(float).sum()) if not wins.empty else 0.0
    gross_loss = float(losses["pnl"].astype(float).abs().sum()) if not losses.empty else 0.0
    win_rate = len(wins) / len(closed) * 100
    avg_win = gross_profit / len(wins) if not wins.empty else 0.0
    avg_loss = gross_loss / len(losses) if not losses.empty else 0.0
    expectancy = (win_rate / 100 * avg_win) - ((1 - win_rate / 100) * avg_loss)

    win_moves = _trade_moves(wins)
    loss_moves = _trade_moves(losses)
    equity_curve = _build_combined_equity_curve(closed)
    max_drawdown = float(equity_curve["drawdown"].max()) if not equity_curve.empty else 0.0
    peak = float(equity_curve["peak"].max()) if not equity_curve.empty else 0.0
    sharpe = _combined_sharpe(pnls)

    return {
        "total_trades": len(closed),
        "winning_trades": len(wins),
        "losing_trades": len(losses),
        "win_rate": round(win_rate, 2),
        "total_pnl": round(total_pnl, 2),
        "gross_profit": round(gross_profit, 2),
        "gross_loss": round(gross_loss, 2),
        "avg_pnl": round(total_pnl / len(closed), 2),
        "avg_win": round(avg_win, 2),
        "avg_loss": round(avg_loss, 2),
        "profit_factor": round(gross_profit / gross_loss, 2) if gross_loss > 0 else float("inf"),
        "expectancy": round(expectancy, 2),
        "max_drawdown": round(max_drawdown, 2),
        "max_drawdown_pct": round((max_drawdown / peak * 100) if peak > 0 else 0.0, 2),
        "avg_win_move": round(float(win_moves.mean()) if not win_moves.empty else 0.0, 4),
        "avg_loss_move": round(float(loss_moves.mean()) if not loss_moves.empty else 0.0, 4),
        "total_win_move": round(float(win_moves.sum()) if not win_moves.empty else 0.0, 4),
        "total_loss_move": round(float(loss_moves.sum()) if not loss_moves.empty else 0.0, 4),
        "longest_win_streak": _longest_streak(pnls, True),
        "longest_loss_streak": _longest_streak(pnls, False),
        "sharpe_ratio": round(sharpe, 2) if sharpe is not None else None,
        "exit_reasons": closed["exit_reason"].fillna("UNKNOWN").value_counts().to_dict() if "exit_reason" in closed.columns else {},
        "risk_reward_used": round((avg_win / avg_loss) if avg_loss > 0 else 0.0, 2),
    }


def _empty_metrics() -> dict[str, object]:
    return {
        "total_trades": 0,
        "winning_trades": 0,
        "losing_trades": 0,
        "win_rate": 0.0,
        "total_pnl": 0.0,
        "gross_profit": 0.0,
        "gross_loss": 0.0,
        "avg_pnl": 0.0,
        "avg_win": 0.0,
        "avg_loss": 0.0,
        "profit_factor": 0.0,
        "expectancy": 0.0,
        "max_drawdown": 0.0,
        "max_drawdown_pct": 0.0,
        "avg_win_move": 0.0,
        "avg_loss_move": 0.0,
        "total_win_move": 0.0,
        "total_loss_move": 0.0,
        "longest_win_streak": 0,
        "longest_loss_streak": 0,
        "sharpe_ratio": None,
        "exit_reasons": {},
        "risk_reward_used": 0.0,
    }


def _trade_moves(trades: pd.DataFrame) -> pd.Series:
    if trades.empty or not {"entry_price", "exit_price"}.issubset(trades.columns):
        return pd.Series(dtype=float)
    return (trades["exit_price"].astype(float) - trades["entry_price"].astype(float)).abs()


def _longest_streak(pnls: pd.Series, winning: bool) -> int:
    longest = current = 0
    for pnl in pnls:
        matched = pnl > 0 if winning else pnl <= 0
        if matched:
            current += 1
            longest = max(longest, current)
        else:
            current = 0
    return longest


def _combined_sharpe(pnls: pd.Series) -> float | None:
    if len(pnls) < 2:
        return None
    std = float(pnls.std(ddof=0))
    if std == 0:
        return None
    return float(pnls.mean() / std * math.sqrt(252))


def _render_result_header(params: dict[str, object]) -> None:
    st.html(
        f"""
        <div class="compact-section-title">
            <i class="fa-solid fa-gauge-high" aria-hidden="true"></i>
            <span>{params.get('strategy_name', 'Strategy')} - {params['symbol']} - {params['timeframe']}</span>
        </div>
        """
    )


def _render_overview(result) -> None:
    render_backtest_overview(result.metrics, result.trades)


def _render_analytics(result) -> None:
    curve_col, drawdown_col = st.columns(2)
    with curve_col:
        if not result.equity_curve.empty:
            st.plotly_chart(build_equity_curve(result.equity_curve, result.trades), width="stretch")
    with drawdown_col:
        if not result.drawdown_curve.empty:
            st.plotly_chart(build_drawdown_chart(result.drawdown_curve), width="stretch")
    daily_col, points_col = st.columns(2)
    with daily_col:
        if not result.daily_pnl.empty:
            st.plotly_chart(build_daily_pnl_chart(result.daily_pnl, result.trades), width="stretch")
    with points_col:
        if not result.trades.empty:
            st.plotly_chart(build_daily_points_chart(result.trades), width="stretch")
    trades_col, heatmap_col = st.columns(2)
    with trades_col:
        if not result.trades.empty:
            st.plotly_chart(build_daily_trade_count_chart(result.trades), width="stretch")
    with heatmap_col:
        if not result.trades.empty:
            st.plotly_chart(build_hourly_pnl_heatmap(result.trades), width="stretch")


def _render_chart(result, params: dict[str, object], key_prefix: str, show_heading: bool = True) -> None:
    trades_df = result.trades if not result.trades.empty else None
    fast_col = f"ema{params['fast_ema']}"
    slow_col = f"ema{params['slow_ema']}"
    title = f"{params['symbol']} - {params['timeframe']}"

    header_col, toggle_col = st.columns([6, 1])
    with header_col:
        if show_heading:
            st.subheader("Price Chart")
        else:
            st.caption(title)
    with toggle_col:
        use_tv = st.toggle("TradingView", value=True, key=f"{key_prefix}_tradingview")
    if use_tv:
        render_lightweight_chart(
            result.candles_df,
            trades_df=trades_df,
            fast_col=fast_col,
            slow_col=slow_col,
            title=title,
            key=f"lw_chart_{key_prefix}",
        )
    else:
        fig = build_candlestick_chart(
            result.candles_df,
            trades_df=trades_df,
            fast_col=fast_col,
            slow_col=slow_col,
            title=title,
        )
        st.plotly_chart(fig, width="stretch", key=f"plotly_chart_{key_prefix}")


def _render_trades(result, params: dict[str, object], key_prefix: str) -> None:
    st.subheader("Trade Journal")
    render_trade_table(result.trades)
    download_trades_csv(result.trades, f"{params['symbol']}_trades.csv", key=f"{key_prefix}_trades_csv")
    st.divider()
    st.subheader("Signals")
    render_signals_table(result.signals_df)
    download_signals_csv(result.signals_df, f"{params['symbol']}_signals.csv", key=f"{key_prefix}_signals_csv")


def _render_forward_test_tab(dual: bool = False) -> None:
    fwd = st.session_state.get("bt_fwd_result")
    if fwd is None:
        st.info(
            "Enable **Forward Test** in the sidebar (⚡ Forward Test expander) "
            "and re-run the backtest to split your date range into in-sample and forward windows."
        )
        return

    if dual and isinstance(fwd, dict):
        leg_tabs = st.tabs(["CE", "PE"])
        for leg, leg_tab in zip(("CE", "PE"), leg_tabs):
            with leg_tab:
                if leg in fwd:
                    _render_single_forward_result(fwd[leg], key_suffix=leg.lower())
        return

    _render_single_forward_result(fwd, key_suffix="single")


def _render_single_forward_result(fwd: object, key_suffix: str = "single") -> None:
    ins = fwd.in_sample
    out = fwd.forward
    split_pct = fwd.split_pct

    st.markdown(
        f"**Split:** {split_pct}% in-sample · {fwd.in_sample_days} trading days  "
        f"→  {100 - split_pct}% forward · {fwd.forward_days} trading days  \n"
        f"**Cutoff date:** `{fwd.split_date}`"
    )
    st.divider()

    _render_forward_comparison(ins, fwd)

    st.subheader("Equity Curves")
    col1, col2 = st.columns(2)
    with col1:
        st.caption(f"In-Sample — {fwd.in_sample_days} days")
        if not ins.equity_curve.empty:
            st.plotly_chart(build_equity_curve(ins.equity_curve, ins.trades), width="stretch", key=f"ft_eq_in_{key_suffix}")
        else:
            st.info("No closed trades in in-sample period.")
    with col2:
        st.caption(f"Forward Test — {fwd.forward_days} days")
        if not out.equity_curve.empty:
            st.plotly_chart(build_equity_curve(out.equity_curve, out.trades), width="stretch", key=f"ft_eq_fwd_{key_suffix}")
        else:
            st.info("No closed trades in forward test period.")


def _render_forward_comparison(ins, fwd) -> None:
    out = fwd.forward
    im = ins.metrics
    fm = out.metrics

    def _pnl(v: object) -> str:
        return f"₹{float(v or 0):,.0f}"

    def _pct(v: object) -> str:
        return f"{float(v or 0):.1f}%"

    def _num(v: object) -> str:
        f = float(v or 0)
        return "∞" if f == float("inf") else f"{f:.2f}"

    def _held(ok: bool) -> str:
        return "✅" if ok else "❌"

    in_label = f"In-Sample ({fwd.in_sample_days}d)"
    fwd_label = f"Forward ({fwd.forward_days}d)"

    rows = [
        ("Total Trades",  str(im.get("total_trades", 0)),        str(fm.get("total_trades", 0)),        _held(fm.get("total_trades", 0) > 0)),
        ("Win Rate",      _pct(im.get("win_rate", 0)),            _pct(fm.get("win_rate", 0)),            _held(abs(float(fm.get("win_rate", 0) or 0) - float(im.get("win_rate", 0) or 0)) <= 15)),
        ("Total PnL",     _pnl(im.get("total_pnl", 0)),           _pnl(fm.get("total_pnl", 0)),           _held(float(fm.get("total_pnl", 0) or 0) > 0)),
        ("Avg Trade PnL", _pnl(im.get("avg_pnl", 0)),             _pnl(fm.get("avg_pnl", 0)),             _held(float(fm.get("avg_pnl", 0) or 0) > 0)),
        ("Profit Factor", _num(im.get("profit_factor", 0)),        _num(fm.get("profit_factor", 0)),        _held(float(fm.get("profit_factor", 0) or 0) > 1.0)),
        ("Max Drawdown",  _pnl(im.get("max_drawdown", 0)),         _pnl(fm.get("max_drawdown", 0)),         _held(float(fm.get("max_drawdown", 0) or 0) <= float(im.get("max_drawdown", 0) or 1) * 1.5)),
        ("Expectancy",    _pnl(im.get("expectancy", 0)),           _pnl(fm.get("expectancy", 0)),           _held(float(fm.get("expectancy", 0) or 0) > 0)),
        ("Sharpe Ratio",  _num(im.get("sharpe_ratio") or 0),       _num(fm.get("sharpe_ratio") or 0),       _held(float(fm.get("sharpe_ratio") or 0) > 0)),
    ]

    df = pd.DataFrame(rows, columns=["Metric", in_label, fwd_label, "Held?"])
    st.dataframe(df, width="stretch", hide_index=True)
