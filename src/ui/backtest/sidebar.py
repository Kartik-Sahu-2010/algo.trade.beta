"""Backtest sidebar composition."""
from __future__ import annotations

from datetime import date

import streamlit as st

from src.ui.backtest.execution_controls import session_execution_controls
from src.ui.backtest.instrument_controls import instrument_controls, option_contract_controls
from src.ui.backtest.models import BacktestFormValues
from src.ui.backtest.sidebar_components import (
    asset_type_control,
    data_source_controls,
    render_kite_status,
    render_panel_title,
)
from src.ui.backtest.state import form_state_values, init_form_defaults, persist_current_session_state, save_form_state
from src.ui.backtest.strategy_controls import strategy_controls


def render_sidebar() -> BacktestFormValues:
    init_form_defaults()
    with st.sidebar:
        render_panel_title()
        asset_type = asset_type_control()
        opt_underlying, opt_expiry = option_contract_controls(asset_type)
        values = _collect_values(asset_type, opt_underlying, opt_expiry)
        render_kite_status(values.data_source)
        _persist_values(values)
        return values


def _collect_values(asset_type: str, opt_underlying: str, opt_expiry) -> BacktestFormValues:
    today = date.today()
    symbol, exchange, timeframe, opt_strike, opt_type, lot_size = instrument_controls(
        asset_type,
        opt_underlying,
        opt_expiry,
    )
    with st.expander("\uf073  Date Range Settings", expanded=False):
        from_date = st.date_input(
            "From",
            key="bt_from_date",
            on_change=persist_current_session_state,
        )
        to_date = st.date_input(
            "To",
            key="bt_to_date",
            on_change=persist_current_session_state,
        )

    with st.expander("\uf0e7  Forward Test", expanded=False):
        st.checkbox(
            "Enable forward test split",
            key="bt_ft_enabled",
            help="Splits the date range into in-sample and forward test windows.",
        )
        if st.session_state.get("bt_ft_enabled"):
            st.slider(
                "In-sample %",
                min_value=30,
                max_value=80,
                value=st.session_state.get("bt_ft_split_pct", 50),
                step=5,
                key="bt_ft_split_pct",
                help="Percentage of trading days for in-sample. Remainder is the forward (unseen) window.",
                format="%d%%",
            )

    (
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
    ) = strategy_controls()
    wait_min, force_exit_h, force_exit_m, order_qty, effective_qty, max_trades, max_daily_loss, max_capital, fill_policy = (
        session_execution_controls(asset_type, lot_size)
    )
    data_source, csv_path = data_source_controls()

    return BacktestFormValues(
        strategy_key=strategy_key,
        asset_type=asset_type,
        symbol=symbol,
        exchange=exchange,
        timeframe=timeframe,
        opt_underlying=opt_underlying,
        opt_expiry=opt_expiry,
        opt_strike=opt_strike,
        opt_type=opt_type,
        fast_ema=fast_ema,
        slow_ema=slow_ema,
        rr=rr,
        max_stop_loss_points=max_stop_loss_points,
        dual_target=dual_target,
        dual_target_t1_r=dual_target_t1_r,
        dual_target_breakeven=dual_target_breakeven,
        breakeven_buffer_r=breakeven_buffer_r,
        time_breakeven_enabled=time_breakeven_enabled,
        time_breakeven_minutes=time_breakeven_minutes,
        dual_target_risk_cap_enabled=dual_target_risk_cap_enabled,
        dual_target_max_risk_points=dual_target_max_risk_points,
        from_date=from_date,
        to_date=to_date,
        wait_min=wait_min,
        force_exit_h=force_exit_h,
        force_exit_m=force_exit_m,
        qty=order_qty,
        effective_qty=effective_qty,
        max_trades=max_trades,
        max_daily_loss=max_daily_loss,
        max_capital=max_capital,
        fill_policy=fill_policy,
        data_source=data_source,
        csv_path=csv_path,
        run_requested=st.button("\uf021  Refresh Backtest", type="primary", width="stretch"),
    )


def _persist_values(values: BacktestFormValues) -> None:
    payload = values.__dict__.copy()
    payload.pop("run_requested", None)
    save_form_state(form_state_values(**payload))
