"""Advanced Quant Tests tab — strategy durability & cross-strike confidence.

Pure presentation. Statistics come from ``src.engine.quant_analysis`` and the
multi-strike sweep orchestration from ``src.ui.backtest.robustness``. Each metric
is colour-graded (very bad / bad / good / excellent) and carries a plain-English
explanation shown directly on the card (no hover required).
"""
from __future__ import annotations

import html

import numpy as np
import plotly.graph_objects as go
import streamlit as st

from src.engine.quant_analysis import (
    RATING_BAD,
    RATING_EXCELLENT,
    RATING_GOOD,
    RATING_NEUTRAL,
    RATING_VERY_BAD,
    DurabilityVerdict,
    QuantReport,
    run_quant_analysis,
)
from src.strategies.registry import list_strategy_definitions
from src.ui.backtest.models import BacktestFormValues
from src.ui.backtest.robustness import can_run_sweep, run_multi_strike_sweep, sweep_signature
from src.ui.backtest.rolling_sweep import (
    RollingSweepResult,
    can_run_rolling_sweep,
    rolling_signature,
    run_rolling_atm_sweep,
)
from src.ui.components.sticky_tabs import sticky_tabs

_RATING_COLOR = {
    RATING_EXCELLENT: "#15803d",
    RATING_GOOD: "#65a30d",
    RATING_BAD: "#ea8c00",
    RATING_VERY_BAD: "#dc2626",
    RATING_NEUTRAL: "#6b7280",
}

_RATING_LABEL = {
    RATING_EXCELLENT: "EXCELLENT",
    RATING_GOOD: "GOOD",
    RATING_BAD: "BAD",
    RATING_VERY_BAD: "VERY BAD",
    RATING_NEUTRAL: "INFO",
}

_CONFIDENCE_COLOR = {
    "HIGH": "#15803d",
    "MODERATE": "#65a30d",
    "LOW": "#ea8c00",
    "VERY LOW": "#dc2626",
    "NO DATA": "#6b7280",
}

_CATEGORY_ICON = {
    "Cross-Strike Confidence": "fa-layer-group",
    "Profitability & Edge": "fa-sack-dollar",
    "Risk-Adjusted Returns": "fa-scale-balanced",
    "Tail & Drawdown Risk": "fa-arrow-trend-down",
    "Stability & Consistency": "fa-wave-square",
    "Robustness & Significance": "fa-flask-vial",
    "Monte Carlo Stress Test": "fa-dice",
}

_CATEGORY_ORDER = [
    "Cross-Strike Confidence",
    "Robustness & Significance",
    "Risk-Adjusted Returns",
    "Profitability & Edge",
    "Tail & Drawdown Risk",
    "Stability & Consistency",
    "Monte Carlo Stress Test",
]


def _strategy_display_name(strategy_key: str) -> str:
    for definition in list_strategy_definitions():
        if definition.key == strategy_key:
            return definition.name
    return strategy_key


def _config_label(values: BacktestFormValues) -> str:
    """One-line summary of the strategy + key params a sweep actually ran with."""
    base = f"{_strategy_display_name(values.strategy_key)} · EMA {values.fast_ema}/{values.slow_ema}"
    uses_rr = next(
        (d.uses_risk_reward for d in list_strategy_definitions() if d.key == values.strategy_key),
        True,
    )
    if uses_rr:
        return f"{base} · RR {values.rr:g}"
    stop_txt = f"Max Stop {values.max_stop_loss_points:g}" if values.max_stop_loss_points else "no stop"
    if values.dual_target:
        return f"{base} · {stop_txt} · T1 {values.dual_target_t1_r:g}R"
    return f"{base} · {stop_txt}"


def _render_config_label(values: BacktestFormValues) -> None:
    """Stamp the active strategy/EMA onto a sweep result so it is self-verifying."""
    st.html(
        '<div class="compact-section-title"><i class="fa-solid fa-gear"></i>'
        f'<span>Ran with {html.escape(_config_label(values))}</span></div>'
    )


def render_quant_tests_tab(
    result,
    params: dict[str, object],
    key_prefix: str = "single",
    values: BacktestFormValues | None = None,
) -> None:
    st.subheader("Advanced Quant Tests — Strategy Durability & Confidence")
    st.caption(
        "Focus is on durability and confidence — does the edge survive luck and hold across the option chain — "
        "not on how much you'd make. Each result is colour-graded and explained in plain English on the card."
    )
    _render_legend()

    if values is not None and can_run_sweep(values):
        active = sticky_tabs(
            ["Fixed Strikes", "Rolling ATM (per-day)"],
            key=f"{key_prefix}_quant_tabs",
            default="Fixed Strikes",
        )
        if active == "Fixed Strikes":
            _render_sweep_section(values, key_prefix)
            st.divider()
            with st.expander("This instrument only (single-strike durability)", expanded=False):
                _render_single_durability(result, key_prefix)
        else:
            _render_rolling_section(values, key_prefix)
    else:
        _render_single_durability(result, key_prefix)


# ---------------------------------------------------------------------------
# Multi-strike robustness sweep (the headline confidence view)
# ---------------------------------------------------------------------------
def _render_sweep_section(values: BacktestFormValues, key_prefix: str) -> None:
    st.markdown("#### Multi-Strike Robustness Sweep")
    st.caption(
        f"Runs **{values.opt_underlying}** {values.opt_expiry} across many strikes for **both CE and PE** over the same "
        "period. A strategy you can trust makes money across most of the chain — not just one lucky strike."
    )

    ctrl, btn = st.columns([3, 1])
    with ctrl:
        strike_count = st.slider(
            "Strikes to test (each run for CE and PE)", min_value=4, max_value=20, value=10, step=1,
            key=f"{key_prefix}_sweep_strikes",
            help="10 strikes = 20 backtests (10 CE + 10 PE) centered on your chosen strike.",
        )
    with btn:
        st.write("")
        st.write("")
        run = st.button("Run Sweep", type="primary", key=f"{key_prefix}_run_sweep")

    state_key = f"_sweep_verdict_{key_prefix}"
    sig_key = f"_sweep_sig_{key_prefix}"
    signature = sweep_signature(values, strike_count)
    if st.session_state.get(sig_key) != signature:
        st.session_state.pop(state_key, None)

    if run:
        verdict = run_multi_strike_sweep(values, strike_count)
        if verdict is not None:
            st.session_state[state_key] = verdict
            st.session_state[sig_key] = signature

    verdict: DurabilityVerdict | None = st.session_state.get(state_key)
    if verdict is None:
        st.info(
            f"Press **Run Sweep** to backtest {strike_count} strikes × CE/PE and grade the strategy's confidence. "
            "This downloads option data per strike and may take a little while the first time."
        )
        return

    _render_confidence_banner(verdict)
    _render_config_label(values)
    if verdict.metrics:
        _render_metric_grid(verdict.metrics)
    _render_variant_table(verdict)
    if verdict.pooled_monte_carlo:
        _render_monte_carlo(verdict.pooled_monte_carlo, f"{key_prefix}_sweep", pooled=True)
    if verdict.note:
        st.caption(verdict.note)


def _render_rolling_section(values: BacktestFormValues, key_prefix: str) -> None:
    st.markdown("#### Rolling ATM Sweep — strikes follow the index each day")
    st.caption(
        f"For every trading day, reads **{values.opt_underlying}**'s daily OPEN, snaps it to the nearest listed strike "
        f"(that day's ATM), tests **ATM ± N** strikes for both CE and PE, and only counts each strike on the day it was "
        "near-the-money. Results pool by relative moneyness (ATM, ATM+1, ATM-1, …) — the way an intraday options trader "
        "actually rolls strikes, rather than holding one fixed strike all period."
    )

    if not can_run_rolling_sweep(values):
        st.info("Rolling ATM sweep needs an **Option** underlying loaded from **Kite Connect**.")
        return

    ctrl, btn = st.columns([3, 1])
    with ctrl:
        offset_count = st.slider(
            "Strikes each side of ATM (per day)", min_value=0, max_value=5, value=1, step=1,
            key=f"{key_prefix}_rolling_offsets",
            help="0 = ATM only. 1 = ATM, ATM+1, ATM-1 (3 strikes/day × CE/PE). The center moves with the index each day.",
        )
    with btn:
        st.write("")
        st.write("")
        run = st.button("Run Rolling Sweep", type="primary", key=f"{key_prefix}_run_rolling")

    state_key = f"_rolling_result_{key_prefix}"
    sig_key = f"_rolling_sig_{key_prefix}"
    signature = rolling_signature(values, offset_count)
    if st.session_state.get(sig_key) != signature:
        st.session_state.pop(state_key, None)

    if run:
        outcome = run_rolling_atm_sweep(values, offset_count)
        if outcome is not None:
            st.session_state[state_key] = outcome
            st.session_state[sig_key] = signature

    outcome: RollingSweepResult | None = st.session_state.get(state_key)
    if outcome is None:
        _atm_label = "ATM only" if offset_count == 0 else f"ATM ± {offset_count} strikes"
        st.info(
            f"Press **Run Rolling Sweep** to test **{_atm_label}** per day across the period. "
            "This downloads the index daily candles plus each day's near-the-money option data, so the first run may take a while."
        )
        return

    verdict = outcome.verdict
    _render_confidence_banner(verdict)
    _render_config_label(values)
    _side = (outcome.strikes_per_day - 1) // 2
    _spread_label = "ATM only" if _side == 0 else f"ATM ± {_side}"
    st.caption(
        f"Traded on **{outcome.days_traded}** day(s) · {outcome.strikes_per_day} strike(s)/day planned "
        f"({_spread_label}) × CE/PE."
    )
    if verdict.metrics:
        _render_metric_grid(verdict.metrics)
    _render_variant_table(verdict)
    _render_rolling_daily(outcome)
    if verdict.pooled_monte_carlo:
        _render_monte_carlo(verdict.pooled_monte_carlo, f"{key_prefix}_rolling", pooled=True)
    note = outcome.note or verdict.note
    if note:
        st.caption(note)


def _dual_target_label(is_dual: bool) -> str:
    return "With Dual Target (2 lots: T1 + runner)" if is_dual else "Without Dual Target (single lot)"


def _render_rolling_daily(outcome: RollingSweepResult) -> None:
    daily = outcome.daily
    if daily is None or daily.empty:
        return
    primary_label = _dual_target_label(outcome.primary_dual_target)
    st.html(
        '<div class="compact-section-title"><i class="fa-solid fa-calendar-days"></i>'
        f'<span>Per-Day Ledger (ATM follows the index) — {primary_label}</span></div>'
    )
    st.dataframe(daily, width="stretch", hide_index=True)

    alt = outcome.daily_alt
    if alt is None or alt.empty:
        return
    alt_label = _dual_target_label(outcome.alt_dual_target)
    st.html(
        '<div class="compact-section-title"><i class="fa-solid fa-calendar-days"></i>'
        f'<span>Per-Day Ledger (ATM follows the index) — {alt_label}</span></div>'
    )
    st.caption(
        "Same strikes, same days — recomputed for the opposite dual-target setting so you "
        "can compare net PnL with vs without scale-out. Only the ledger above feeds the "
        "confidence verdict and Monte Carlo."
    )
    st.dataframe(alt, width="stretch", hide_index=True)


def _render_confidence_banner(verdict: DurabilityVerdict) -> None:
    color = _CONFIDENCE_COLOR.get(verdict.confidence_level, "#6b7280")
    st.html(
        f"""
        <div class="quant-overall" style="--accent:{color}">
            <div class="quant-overall-score" style="font-size:1.7rem;color:{color}">{html.escape(verdict.confidence_level)}<span> confidence</span></div>
            <div class="quant-overall-meta">
                <div class="quant-overall-sub">
                    Edge held on {verdict.variants_traded} traded variant(s) across the chain ·
                    {verdict.variants_total} tested ({verdict.variants_total // 2 if verdict.variants_total else 0} strikes × CE/PE)
                </div>
            </div>
        </div>
        """
    )


def _render_variant_table(verdict: DurabilityVerdict) -> None:
    if not verdict.variants:
        return
    st.html(
        '<div class="compact-section-title"><i class="fa-solid fa-table-list"></i>'
        '<span>Per-Strike Breakdown</span></div>'
    )
    rows = []
    for v in verdict.variants:
        pf = "∞" if v.profit_factor == float("inf") else (f"{v.profit_factor:.2f}" if v.profit_factor is not None else "—")
        rows.append(
            {
                "Variant": v.label,
                "Trades": v.trades,
                "Net PnL (₹)": round(v.total_pnl, 0),
                "Profit Factor": pf,
                "SQN": round(v.sqn, 2) if v.sqn is not None else None,
                "MC Prob %": round(v.mc_prob, 1),
                "Verdict": "✅ Profitable" if v.profitable else ("➖ No trades" if v.trades == 0 else "❌ Loss"),
            }
        )
    st.dataframe(rows, width="stretch", hide_index=True)


# ---------------------------------------------------------------------------
# Single-instrument durability (existing behaviour)
# ---------------------------------------------------------------------------
def _render_single_durability(result, key_prefix: str) -> None:
    trades = getattr(result, "trades", None)
    trade_count = 0 if trades is None or trades.empty else len(trades)
    state_key = f"_quant_report_{key_prefix}"
    sig_key = f"_quant_sig_{key_prefix}"
    signature = _trades_signature(trades)
    if st.session_state.get(sig_key) != signature:
        st.session_state.pop(state_key, None)

    run = st.button(
        "Run Single-Instrument Analysis",
        type="secondary",
        key=f"{key_prefix}_run_quant",
        disabled=trade_count == 0,
        help="~25 durability tests plus a 5,000-path Monte Carlo simulation on this instrument's trades.",
    )
    if trade_count == 0:
        st.info("Run a backtest with at least one closed trade to enable the durability analysis.")
        return

    if run:
        with st.spinner("Running Monte Carlo and durability tests..."):
            st.session_state[state_key] = run_quant_analysis(trades)
            st.session_state[sig_key] = signature

    report: QuantReport | None = st.session_state.get(state_key)
    if report is None:
        st.markdown("Press **Run Single-Instrument Analysis** to grade this instrument's durability.")
        return
    if not report.metrics:
        st.warning(report.note or "Not enough data to analyse.")
        return

    _render_overall(report)
    _render_metric_categories(report)
    _render_monte_carlo(report.monte_carlo, key_prefix)
    st.caption(
        "Ratings use common industry thresholds and are guidance, not guarantees. Statistics ignore slippage/cost "
        "unless already reflected in trade PnL."
    )


# ---------------------------------------------------------------------------
# Shared renderers
# ---------------------------------------------------------------------------
def _render_legend() -> None:
    chips = "".join(
        f'<span class="quant-legend-chip" style="--c:{_RATING_COLOR[r]}">{_RATING_LABEL[r]}</span>'
        for r in (RATING_EXCELLENT, RATING_GOOD, RATING_BAD, RATING_VERY_BAD, RATING_NEUTRAL)
    )
    st.html(f'<div class="quant-legend">{chips}</div>')


def _render_overall(report: QuantReport) -> None:
    color = _RATING_COLOR[report.overall_rating]
    label = _RATING_LABEL[report.overall_rating]
    st.html(
        f"""
        <div class="quant-overall" style="--accent:{color}">
            <div class="quant-overall-score">{report.overall_score:.0f}<span>/100</span></div>
            <div class="quant-overall-meta">
                <div class="quant-overall-grade" style="color:{color}">{label}</div>
                <div class="quant-overall-sub">Durability score across {len(report.metrics)} tests · {report.trade_count} trades</div>
            </div>
        </div>
        """
    )


def _metric_card(metric) -> str:
    color = _RATING_COLOR.get(metric.rating, _RATING_COLOR[RATING_NEUTRAL])
    rating_label = _RATING_LABEL.get(metric.rating, "")
    detail = f'<div class="quant-card-detail">{html.escape(metric.detail)}</div>' if metric.detail else ""
    return (
        f'<div class="quant-card" style="--accent:{color}">'
        f'<div class="quant-card-head">'
        f'<span class="quant-card-label">{html.escape(metric.label)}</span>'
        f'<span class="quant-card-pill" style="background:{color}">{rating_label}</span>'
        f'</div>'
        f'<div class="quant-card-value">{html.escape(metric.display)}</div>'
        f'{detail}'
        f'<div class="quant-card-explain">{html.escape(metric.explanation)}</div>'
        f'</div>'
    )


def _render_metric_grid(metrics: list) -> None:
    cards = "".join(_metric_card(m) for m in metrics)
    st.html(f'<div class="quant-grid">{cards}</div>')


def _render_metric_categories(report: QuantReport) -> None:
    grouped = report.by_category()
    ordered = [c for c in _CATEGORY_ORDER if c in grouped] + [c for c in grouped if c not in _CATEGORY_ORDER]
    for category in ordered:
        icon = _CATEGORY_ICON.get(category, "fa-chart-simple")
        st.html(
            f'<div class="compact-section-title"><i class="fa-solid {icon}"></i><span>{html.escape(category)}</span></div>'
        )
        _render_metric_grid(grouped[category])


def _render_monte_carlo(mc: dict, key_prefix: str, pooled: bool = False) -> None:
    if not mc:
        return
    scope = "Pooled across all strikes" if pooled else "This instrument"
    st.html(
        '<div class="compact-section-title"><i class="fa-solid fa-dice"></i>'
        f'<span>Monte Carlo Distribution — {scope} ({mc.get("sims", 0):,} simulations)</span></div>'
    )
    st.caption(
        "We reshuffle the trade history thousands of times to see the full range of luck. A result that stays profitable "
        "across the spread is durable; one that depends on a lucky order is fragile."
    )
    left, right = st.columns(2)
    with left:
        st.plotly_chart(_final_pnl_figure(mc), width="stretch", key=f"{key_prefix}_mc_final")
    with right:
        st.plotly_chart(_drawdown_figure(mc), width="stretch", key=f"{key_prefix}_mc_dd")


def _final_pnl_figure(mc: dict) -> go.Figure:
    data = np.asarray(mc["final_pnls"], dtype=float)
    fig = go.Figure()
    fig.add_trace(go.Histogram(x=data, nbinsx=60, marker_color="#2563eb", opacity=0.82, name="Outcomes"))
    _add_vline(fig, mc["final_p5"], "#dc2626", "5% worst")
    _add_vline(fig, mc["final_median"], "#15803d", "Median")
    _add_vline(fig, mc.get("actual_final", mc["final_median"]), "#7c3aed", "Backtest")
    _add_vline(fig, 0.0, "#6b7280", "Breakeven")
    fig.update_layout(
        title="Final PnL distribution", xaxis_title="Final PnL (₹)", yaxis_title="Simulations",
        showlegend=False, margin=dict(l=10, r=10, t=40, b=10), height=320, bargap=0.02,
    )
    return fig


def _drawdown_figure(mc: dict) -> go.Figure:
    data = np.asarray(mc["max_drawdowns"], dtype=float)
    fig = go.Figure()
    fig.add_trace(go.Histogram(x=data, nbinsx=60, marker_color="#ea8c00", opacity=0.82, name="Drawdowns"))
    _add_vline(fig, mc["dd_median"], "#15803d", "Median")
    _add_vline(fig, mc["dd_p95"], "#dc2626", "95% worst")
    fig.update_layout(
        title="Max drawdown distribution", xaxis_title="Max drawdown (₹)", yaxis_title="Simulations",
        showlegend=False, margin=dict(l=10, r=10, t=40, b=10), height=320, bargap=0.02,
    )
    return fig


def _add_vline(fig: go.Figure, x: float, color: str, label: str) -> None:
    fig.add_vline(x=x, line_width=2, line_dash="dash", line_color=color,
                  annotation_text=label, annotation_position="top",
                  annotation_font_size=10, annotation_font_color=color)


def _trades_signature(trades) -> tuple:
    if trades is None or trades.empty or "pnl" not in trades.columns:
        return (0, 0.0)
    pnl = trades["pnl"].astype(float)
    return (len(trades), round(float(pnl.sum()), 4), round(float(pnl.iloc[0]), 4), round(float(pnl.iloc[-1]), 4))
