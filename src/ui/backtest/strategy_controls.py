"""Strategy selection and parameter controls for the Backtest sidebar."""
from __future__ import annotations

import streamlit as st

from src.strategies.registry import DEFAULT_STRATEGY_KEY, list_strategy_definitions
from src.ui.backtest.state import persist_current_session_state

BREAKEVEN_BUFFER_STEP_R = 0.05
# Upper bound for the T1 R-multiple when the strategy has no Risk:Reward target to cap it.
T1_R_MAX = 10.0
# Step granularity for the First Target (T1) slider (shared by backtest and live sidebars).
T1_R_STEP = 0.25


def strategy_controls() -> tuple[str, int, int, float, float, bool, float, bool, float, bool, float, bool, float]:
    definitions = list_strategy_definitions()
    definition_by_key = {definition.key: definition for definition in definitions}
    keys = list(definition_by_key)
    if st.session_state.get("bt_strategy_key") not in keys:
        st.session_state["bt_strategy_key"] = DEFAULT_STRATEGY_KEY

    with st.expander("\uf1de  Strategy Settings", expanded=False):
        strategy_key = st.selectbox(
            "Strategy",
            keys,
            format_func=lambda key: definition_by_key[key].name,
            key="bt_strategy_key",
            on_change=persist_current_session_state,
        )
        st.caption(definition_by_key[strategy_key].details.summary)
        uses_rr = definition_by_key[strategy_key].uses_risk_reward
        fast_ema, slow_ema = _ema_controls()
        if uses_rr:
            rr = st.slider(
                "Risk : Reward",
                min_value=1.0,
                max_value=10.0,
                step=0.5,
                key="bt_rr",
                on_change=persist_current_session_state,
            )
        else:
            # Risk:Reward does not apply to this strategy; keep the stored value (unused).
            rr = float(st.session_state.get("bt_rr", 4.0) or 4.0)
            st.caption("Risk : Reward does not apply — exit is the bearish crossover.")
        max_stop_loss_points = st.number_input(
            "Max Stop Loss (points, 0 = off)",
            min_value=0.0,
            max_value=500.0,
            step=0.5,
            key="bt_max_stop_loss_points",
            on_change=persist_current_session_state,
            help=(
                "Cap on stop distance (entry - stop). When the setup-low risk is wider "
                "than this, the stop is tightened to entry - cap while the target stays "
                "where the full risk put it, improving the realised reward:risk. "
                "0 disables the cap."
            ),
        )
        dual_target = st.checkbox(
            "Dual target (scale-out, backtest only)",
            key="bt_dual_target",
            on_change=persist_current_session_state,
            help=(
                "Take each entry with two lots sharing one stop: the first lot exits "
                "at the first-target R multiple (T1, default R/2) and the second lot "
                "exits at the full target. Stays one trade (partial exit), so the trade "
                "count is unchanged. Backtest only — paper/live execution ignores this."
            )
            if uses_rr
            else (
                "Take each entry with two lots: the first lot books at T1 (an R multiple "
                "of the Max Stop) and the remaining lot runs until the bearish crossover. "
                "Needs Max Stop Loss > 0. Stays one trade (partial exit). Backtest only."
            ),
        )
        t1_cap = float(rr) if uses_rr else T1_R_MAX
        t1_min, t1_step = 0.5, T1_R_STEP
        _clamp_t1_r(t1_cap, min_value=t1_min, step=t1_step)
        dual_target_t1_r = st.slider(
            "First target (T1) — R multiple",
            min_value=t1_min,
            max_value=t1_cap,
            step=t1_step,
            key="bt_dual_target_t1_r",
            format="%.2f R",
            on_change=persist_current_session_state,
            disabled=not dual_target,
            help=(
                "Where the first lot (T1) books, as an R multiple. Default RR/2 reproduces "
                "the legacy half-target. Must be below the full target (RR). The break-even "
                "buffer below is capped at this level."
            )
            if uses_rr
            else (
                "Where the first lot (T1) books, as an R multiple of the Max Stop Loss "
                "distance (e.g. Max Stop 10, T1 1.5 → first lot at entry + 15). The "
                "remaining lot rides until the bearish crossover."
            ),
        )
        dual_target_risk_cap_enabled = st.checkbox(
            "Single lot when risk too wide",
            key="bt_dual_target_risk_cap_enabled",
            on_change=persist_current_session_state,
            disabled=not dual_target,
            help=(
                "When a trade's risk (entry - stop, in points) is greater than the "
                "threshold below, skip the dual-target scale-out and take a single lot "
                "instead. Trades at or below the threshold still use dual target. "
                "Requires Dual target. Backtest only."
            ),
        )
        dual_target_max_risk_points = st.number_input(
            "Max risk for dual target (points)",
            min_value=0.0,
            max_value=2000.0,
            step=1.0,
            key="bt_dual_target_max_risk_points",
            on_change=persist_current_session_state,
            disabled=not (dual_target and dual_target_risk_cap_enabled),
            help=(
                "Risk threshold in points. If entry - stop exceeds this, the entry is "
                "taken as a single lot (no dual target). 0 leaves dual target unchanged."
            ),
        )
        dual_target_breakeven = st.checkbox(
            "Dual target break-even",
            key="bt_dual_target_breakeven",
            on_change=persist_current_session_state,
            disabled=not dual_target,
            help=(
                "When the first lot's R/2 target fills, move the remaining lot's stop "
                "to the entry (Buy) price plus the buffer below — so the second lot "
                "can only scratch or win. Requires Dual target."
            ),
        )
        time_breakeven_enabled = st.checkbox(
            "Time-based re-bracket",
            key="bt_time_breakeven_enabled",
            on_change=persist_current_session_state,
            help=(
                "Once a trade has been live for the minutes set below without booking its "
                "first target, re-bracket it: the target drops to entry + the buffer below "
                "and the stop rises to entry. Whichever price touches first wins (a tie on "
                "one candle goes to the stop / break-even). The original full target is "
                "abandoned. Trades that already booked T1 keep the dual-target break-even. "
                "Backtest only — shown on the chart as 'SSL' (stop→entry) and 'STT' "
                "(target→entry+buffer) markers."
            ),
        )
        time_breakeven_minutes = st.number_input(
            "Re-bracket after (minutes)",
            min_value=1.0,
            max_value=375.0,
            step=1.0,
            key="bt_time_breakeven_minutes",
            on_change=persist_current_session_state,
            disabled=not time_breakeven_enabled,
            help="Minutes since entry after which the trade is re-bracketed (target→entry+buffer, stop→entry).",
        )
        _clamp_breakeven_buffer_r(dual_target_t1_r)
        breakeven_buffer_r = st.slider(
            "Break-even buffer (R, 0 = no buffer)",
            min_value=0.0,
            max_value=breakeven_buffer_max_r(dual_target_t1_r),
            step=BREAKEVEN_BUFFER_STEP_R,
            key="bt_breakeven_buffer_r",
            format="%.2f R",
            on_change=persist_current_session_state,
            disabled=not ((dual_target and dual_target_breakeven) or time_breakeven_enabled),
            help=(
                "R multiple added above entry when the stop moves to breakeven (shared by "
                "dual-target break-even and time-based break-even). "
                "The backtest converts this to points from each trade's stop distance. "
                "The maximum is the first target (T1)."
            ),
        )
    return (
        strategy_key,
        fast_ema,
        slow_ema,
        rr,
        max_stop_loss_points,
        dual_target,
        dual_target_t1_r,
        dual_target_breakeven,
        breakeven_buffer_r,
        time_breakeven_enabled,
        time_breakeven_minutes,
        dual_target_risk_cap_enabled,
        dual_target_max_risk_points,
    )


def breakeven_buffer_max_r(t1_r: float) -> float:
    return max(0.0, float(t1_r))


def _clamp_breakeven_buffer_r(t1_r: float) -> float:
    max_buffer_r = breakeven_buffer_max_r(t1_r)
    current = float(st.session_state.get("bt_breakeven_buffer_r", 0.0) or 0.0)
    clamped = min(max(current, 0.0), max_buffer_r)
    if current != clamped:
        st.session_state["bt_breakeven_buffer_r"] = clamped
    return clamped


def _clamp_t1_r(cap: float, *, min_value: float = 0.5, step: float = 0.5) -> float:
    default = max(min_value, float(cap) / 2.0)
    current = float(st.session_state.get("bt_dual_target_t1_r", default) or default)
    # Snap to the slider's step grid (and clamp into range) so Streamlit accepts the
    # persisted value when the step changes between strategies.
    snapped = round((current - min_value) / step) * step + min_value
    clamped = min(max(snapped, min_value), float(cap))
    if current != clamped:
        st.session_state["bt_dual_target_t1_r"] = clamped
    return clamped


def _ema_controls() -> tuple[int, int]:
    fast_col, slow_col = st.columns(2)
    with fast_col:
        fast_ema = st.number_input(
            "EMA Fast",
            min_value=1,
            max_value=200,
            step=1,
            key="bt_fast_ema",
            on_change=persist_current_session_state,
        )
    with slow_col:
        slow_ema = st.number_input(
            "EMA Slow",
            min_value=2,
            max_value=500,
            step=1,
            key="bt_slow_ema",
            on_change=persist_current_session_state,
        )
    return fast_ema, slow_ema
