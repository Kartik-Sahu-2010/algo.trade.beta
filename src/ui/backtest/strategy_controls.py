"""Strategy selection and parameter controls for the Backtest sidebar."""
from __future__ import annotations

import streamlit as st

from src.strategies.registry import DEFAULT_STRATEGY_KEY, list_strategy_definitions
from src.ui.backtest.state import persist_current_session_state


def strategy_controls() -> tuple[str, int, int, float, float]:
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
        fast_ema, slow_ema = _ema_controls()
        rr = st.slider(
            "Risk : Reward",
            min_value=1.0,
            max_value=10.0,
            step=0.5,
            key="bt_rr",
            on_change=persist_current_session_state,
        )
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
    return strategy_key, fast_ema, slow_ema, rr, max_stop_loss_points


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
