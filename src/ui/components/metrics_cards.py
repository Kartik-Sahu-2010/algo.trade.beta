"""
Streamlit metric card layouts.
"""
from __future__ import annotations

import html
from typing import Any, Dict

import pandas as pd
import streamlit as st


def _pnl_delta(pnl: float) -> str:
    sign = "▲" if pnl >= 0 else "▼"
    return f"{sign} ₹{abs(pnl):,.0f}"


def _money(value: object, decimals: int = 0) -> str:
    try:
        return f"₹{float(value):,.{decimals}f}"
    except Exception:
        return "₹0"


def _number(value: object, decimals: int = 2) -> str:
    try:
        value_float = float(value)
    except Exception:
        return "0"
    if value_float == float("inf"):
        return "∞"
    return f"{value_float:,.{decimals}f}"


_PROFIT = "#28a745"
_LOSS = "#dc3545"
_INFO = "#667085"


def _metric_card(label: str, value: str, help_text: str = "", accent: str = "#ff0000") -> str:
    return (
        f'<div class="compact-metric-card" style="--accent:{accent}">'
        f'<div class="compact-metric-label">{html.escape(label)}</div>'
        f'<div class="compact-metric-value">{html.escape(value)}</div>'
        f'<div class="compact-metric-help">{html.escape(help_text)}</div>'
        f'</div>'
    )


def _value_color(value: object, *, inverse: bool = False) -> str:
    try:
        numeric = float(value)
    except Exception:
        return "var(--text-color)"
    if numeric == 0:
        return "var(--text-color)"
    is_good = numeric > 0
    if inverse:
        is_good = not is_good
    return _PROFIT if is_good else _LOSS


def _kv_row(label: str, value: str, color: str | None = None) -> str:
    color_style = f' style="--value-color:{html.escape(color)}"' if color else ""
    return (
        f'<div class="compact-kv-row"{color_style}>'
        f'<span>{html.escape(label)}</span><span>{html.escape(value)}</span>'
        '</div>'
    )


def estimate_trade_costs(trades_df: pd.DataFrame) -> dict[str, float]:
    """Estimate Indian options-style round-trip charges from closed trades."""
    if trades_df.empty:
        return _empty_costs()

    closed = trades_df.dropna(subset=["entry_price", "exit_price", "quantity"])
    if closed.empty:
        return _empty_costs()

    entry_turnover = (closed["entry_price"].astype(float) * closed["quantity"].astype(float)).sum()
    exit_turnover = (closed["exit_price"].astype(float) * closed["quantity"].astype(float)).sum()
    turnover = entry_turnover + exit_turnover
    trade_count = len(closed)

    brokerage = trade_count * 40.0
    stt = exit_turnover * 0.001
    transaction_charges = turnover * 0.0003503
    sebi = turnover * 0.000001
    stamp = entry_turnover * 0.00003
    gst = 0.18 * (brokerage + transaction_charges + sebi)
    other = transaction_charges + sebi + gst
    total_cost = brokerage + stt + stamp + other

    return {
        "brokerage": round(brokerage, 2),
        "stt": round(stt, 2),
        "transaction_charges": round(transaction_charges, 2),
        "sebi": round(sebi, 2),
        "gst": round(gst, 2),
        "stamp": round(stamp, 2),
        "other": round(other, 2),
        "total_cost": round(total_cost, 2),
        "turnover": round(turnover, 2),
    }


def _empty_costs() -> dict[str, float]:
    return {
        "brokerage": 0.0,
        "stt": 0.0,
        "transaction_charges": 0.0,
        "sebi": 0.0,
        "gst": 0.0,
        "stamp": 0.0,
        "other": 0.0,
        "total_cost": 0.0,
        "turnover": 0.0,
    }


def render_backtest_overview(metrics: Dict[str, Any], trades_df: pd.DataFrame | None = None) -> None:
    """Render a dense, scan-friendly summary of actual backtest metrics."""
    pnl = float(metrics.get("total_pnl", 0.0) or 0.0)
    costs = estimate_trade_costs(trades_df if trades_df is not None else pd.DataFrame())
    net_after_cost = pnl - costs["total_cost"]
    wins = int(metrics.get("winning_trades", 0) or 0)
    losses = int(metrics.get("losing_trades", 0) or 0)
    total = int(metrics.get("total_trades", 0) or 0)
    pnl_accent = _PROFIT if pnl >= 0 else _LOSS
    net_accent = _PROFIT if net_after_cost >= 0 else _LOSS

    cards = [
        _metric_card("Total PnL", _money(pnl), "Net closed-trade result", pnl_accent),
        _metric_card("Net Profit", _money(net_after_cost), f"After costs {_money(costs['total_cost'])}", net_accent),
        _metric_card("Win Rate", f"{_number(metrics.get('win_rate', 0), 1)}%", f"{wins}W / {losses}L", "#0d6efd"),
        _metric_card("Trades", str(total), "Closed + ambiguous", "#6f42c1"),
        _metric_card("Profit Factor", _number(metrics.get("profit_factor", 0), 2), "Gross profit / loss", "#fd7e14"),
        _metric_card("Max Drawdown", _money(metrics.get("max_drawdown", 0)), f"{_number(metrics.get('max_drawdown_pct', 0), 1)}%", "#dc3545"),
        _metric_card("Expectancy", _money(metrics.get("expectancy", 0)), "Average edge / trade", "#20c997"),
    ]
    st.html(f'<div class="compact-metric-grid">{"".join(cards)}</div>')

    st.html(
        '<div class="compact-section-title"><i class="fa-solid fa-table-cells"></i>'
        '<span>Actual Metrics Matrix</span></div>'
    )
    rows = [
        _kv_row("Avg PnL", _money(metrics.get("avg_pnl", 0)), _value_color(metrics.get("avg_pnl", 0))),
        _kv_row("Avg Win", _money(metrics.get("avg_win", 0)), _PROFIT),
        _kv_row("Avg Loss", _money(metrics.get("avg_loss", 0)), _LOSS),
        _kv_row("Gross Profit", _money(metrics.get("gross_profit", 0)), _PROFIT),
        _kv_row("Gross Loss", _money(metrics.get("gross_loss", 0)), _LOSS),
        _kv_row("Sharpe", _number(metrics.get("sharpe_ratio", 0) or 0, 2)),
        _kv_row("RR Used", f"{_number(metrics.get('risk_reward_used', 0), 2)}x"),
        _kv_row("Win Streak", str(metrics.get("longest_win_streak", 0))),
        _kv_row("Loss Streak", str(metrics.get("longest_loss_streak", 0)), _LOSS),
        _kv_row("Avg Win Move", f"{_number(metrics.get('avg_win_move', 0), 2)} pts"),
        _kv_row("Avg Loss Move", f"{_number(metrics.get('avg_loss_move', 0), 2)} pts"),
        _kv_row("Total Move", f"{_number(metrics.get('total_win_move', 0), 1)} / { _number(metrics.get('total_loss_move', 0), 1)} pts"),
    ]
    st.html(f'<div class="compact-kv-table">{"".join(rows)}</div>')

    st.html(
        '<div class="compact-section-title"><i class="fa-solid fa-receipt"></i>'
        '<span>Cost & Net Profit Estimate</span></div>'
    )
    cost_rows = [
        _kv_row("Gross PnL", _money(pnl), _value_color(pnl)),
        _kv_row("Net Profit After Costs", _money(net_after_cost), _value_color(net_after_cost)),
        _kv_row("Total Cost", _money(costs["total_cost"]), _LOSS if costs["total_cost"] else None),
        _kv_row("Brokerage", _money(costs["brokerage"]), _LOSS if costs["brokerage"] else None),
        _kv_row("STT", _money(costs["stt"]), _LOSS if costs["stt"] else None),
        _kv_row("Stamp Duty", _money(costs["stamp"]), _LOSS if costs["stamp"] else None),
        _kv_row("Txn Charges", _money(costs["transaction_charges"]), _LOSS if costs["transaction_charges"] else None),
        _kv_row("SEBI", _money(costs["sebi"]), _LOSS if costs["sebi"] else None),
        _kv_row("GST", _money(costs["gst"]), _LOSS if costs["gst"] else None),
        _kv_row("Other Charges", _money(costs["other"]), _LOSS if costs["other"] else None),
        _kv_row("Turnover", _money(costs["turnover"]), _INFO),
    ]
    st.html(f'<div class="compact-kv-table">{"".join(cost_rows)}</div>')
    st.caption("Costs are estimated for Indian options-style round trips: brokerage, STT, exchange transaction charges, SEBI fee, GST, and stamp duty.")

    exit_reasons = metrics.get("exit_reasons", {}) or {}
    if exit_reasons:
        chips = "".join(
            _metric_card(str(reason).replace("_", " "), str(count), "Exit count", "#6c757d")
            for reason, count in sorted(exit_reasons.items())
        )
        st.html(
            '<div class="compact-section-title"><i class="fa-solid fa-right-from-bracket"></i>'
            '<span>Exit Mix</span></div>'
            f'<div class="compact-metric-grid">{chips}</div>'
        )


def render_summary_metrics(metrics: Dict[str, Any]) -> None:
    pnl = metrics.get("total_pnl", 0.0)
    c1, c2, c3, c4, c5, c6 = st.columns(6)
    c1.metric("Total PnL",     f"₹{pnl:,.0f}",     delta=_pnl_delta(pnl))
    c2.metric("Win Rate",      f"{metrics.get('win_rate', 0):.1f}%")
    c3.metric("Trades",
              metrics.get("total_trades", 0),
              f"{metrics.get('winning_trades',0)}W / {metrics.get('losing_trades',0)}L")
    c4.metric("Profit Factor", f"{metrics.get('profit_factor', 0):.2f}")
    c5.metric("Max Drawdown",  f"₹{metrics.get('max_drawdown', 0):,.0f}")
    c6.metric("Expectancy",    f"₹{metrics.get('expectancy', 0):.0f}")


def render_extended_metrics(metrics: Dict[str, Any]) -> None:
    st.markdown("##### Detailed Metrics")

    col1, col2, col3, col4 = st.columns(4)

    with col1:
        st.markdown("**Wins**")
        st.metric("Avg Win",        f"₹{metrics.get('avg_win', 0):,.0f}")
        st.metric("Avg Move",       f"{metrics.get('avg_win_move', 0):.1f} pts")
        st.metric("Longest Streak", metrics.get("longest_win_streak", 0))

    with col2:
        st.markdown("**Losses**")
        st.metric("Avg Loss",       f"₹{metrics.get('avg_loss', 0):,.0f}")
        st.metric("Avg Move",       f"{metrics.get('avg_loss_move', 0):.1f} pts")
        st.metric("Longest Streak", metrics.get("longest_loss_streak", 0))

    with col3:
        st.markdown("**Gross**")
        st.metric("Gross Profit",  f"₹{metrics.get('gross_profit', 0):,.0f}")
        st.metric("Gross Loss",    f"₹{metrics.get('gross_loss', 0):,.0f}")
        sharpe = metrics.get("sharpe_ratio")
        st.metric("Sharpe Ratio",  f"{sharpe:.2f}" if sharpe is not None else "N/A")

    with col4:
        st.markdown("**Move Points**")
        st.metric("Total Win Move",  f"{metrics.get('total_win_move', 0):.1f} pts")
        st.metric("Total Loss Move", f"{metrics.get('total_loss_move', 0):.1f} pts")
        st.metric("RR Used",         f"{metrics.get('risk_reward_used', 0):.2f}×")

    st.divider()
    st.caption("Pine Script strategy summary replica")
    p1, p2, p3, p4 = st.columns(4)
    p1.metric("Win Trades",      metrics.get("winning_trades", 0))
    p2.metric("Win Move (avg)",  f"{metrics.get('avg_win_move', 0):.2f}")
    p3.metric("Loss Trades",     metrics.get("losing_trades", 0))
    p4.metric("Loss Move (avg)", f"{metrics.get('avg_loss_move', 0):.2f}")
