"""Session, quantity, risk, and fill-policy controls for the Backtest sidebar."""
from __future__ import annotations

import streamlit as st

from src.core.enums import FillPolicy
from src.ui.backtest.state import persist_current_session_state


def session_execution_controls(asset_type: str, lot_size: int):
    with st.expander("\uf017  Session & Execution"):
        wait_min = st.number_input(
            "Wait min after open",
            min_value=0,
            max_value=375,
            key="bt_wait_min",
            on_change=persist_current_session_state,
        )
        force_exit_h, force_exit_m = _force_exit_controls()
        st.divider()
        order_qty, effective_qty, max_trades = _quantity_controls(asset_type, lot_size)
        max_daily_loss, max_capital = _risk_controls()
        fill_policy = st.selectbox(
            "Fill policy",
            [policy.value for policy in FillPolicy],
            key="bt_fill_policy",
            on_change=persist_current_session_state,
        )
    return wait_min, force_exit_h, force_exit_m, order_qty, effective_qty, max_trades, max_daily_loss, max_capital, fill_policy


def _force_exit_controls() -> tuple[int, int]:
    exit_hour_col, exit_min_col = st.columns(2)
    with exit_hour_col:
        force_exit_h = st.number_input(
            "Exit hr",
            min_value=9,
            max_value=15,
            key="bt_force_exit_h",
            on_change=persist_current_session_state,
        )
    with exit_min_col:
        force_exit_m = st.number_input(
            "Exit min",
            min_value=0,
            max_value=59,
            key="bt_force_exit_m",
            on_change=persist_current_session_state,
        )
    return force_exit_h, force_exit_m


def _quantity_controls(asset_type: str, lot_size: int) -> tuple[int, int, int]:
    quantity_col, trades_col = st.columns(2)
    if asset_type == "Stock / Index":
        with quantity_col:
            order_qty = st.number_input(
                "Qty (shares)",
                min_value=1,
                key="bt_stock_qty",
                on_change=persist_current_session_state,
            )
        effective_qty = order_qty
    else:
        with quantity_col:
            order_qty = st.number_input(
                "Lots",
                min_value=1,
                step=1,
                key="bt_option_lots",
                on_change=persist_current_session_state,
            )
        effective_qty = order_qty * lot_size
        st.caption(f"Lot size: **{lot_size}** - Effective qty: **{effective_qty}**")
    with trades_col:
        max_trades = _max_trades_control()
    st.session_state["bt_effective_qty"] = int(effective_qty)
    return order_qty, effective_qty, max_trades


def _max_trades_control() -> int:
    return st.number_input(
        "Max trades/day",
        min_value=1,
        max_value=20,
        key="bt_max_trades",
        on_change=persist_current_session_state,
    )


def _risk_controls() -> tuple[float, float]:
    loss_col, capital_col = st.columns(2)
    with loss_col:
        max_daily_loss = st.number_input(
            "Max daily loss Rs",
            min_value=100,
            step=500,
            key="bt_max_daily_loss",
            on_change=persist_current_session_state,
        )
    with capital_col:
        max_capital = st.number_input(
            "Max capital/trade Rs",
            min_value=1000,
            step=5000,
            key="bt_max_capital",
            on_change=persist_current_session_state,
        )
    return max_daily_loss, max_capital
