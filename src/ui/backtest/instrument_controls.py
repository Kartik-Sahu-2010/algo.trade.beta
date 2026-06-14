"""Instrument and contract controls for the Backtest sidebar."""
from __future__ import annotations

from datetime import date

import streamlit as st

from src.ui.backtest.data import (
    OPTION_UNDERLYINGS,
    POPULAR_STOCKS,
    TIMEFRAMES,
    fetch_nfo_expiries,
    fetch_nfo_strikes,
    get_nfo_lot_size,
    raw_kite,
)
from src.ui.backtest.sidebar_components import sidebar_heading
from src.ui.backtest.state import next_thursday, persist_current_session_state


def option_contract_controls(asset_type: str) -> tuple[str, date]:
    opt_underlying = "NIFTY"
    opt_expiry = next_thursday()
    if asset_type != "Option":
        return opt_underlying, opt_expiry

    sidebar_heading("Contract", "fa-file-contract")
    opt_underlying = st.selectbox(
        "Underlying",
        OPTION_UNDERLYINGS,
        label_visibility="collapsed",
        key="bt_opt_underlying",
        on_change=persist_current_session_state,
    )
    expiries = fetch_nfo_expiries(opt_underlying)
    if expiries:
        saved_expiry = st.session_state.get("bt_opt_expiry")
        if saved_expiry not in expiries:
            st.session_state["bt_opt_expiry"] = expiries[0]
        opt_expiry = st.selectbox(
            "Expiry",
            expiries,
            format_func=lambda value: value.strftime("%d %b %Y"),
            key="bt_opt_expiry",
            on_change=persist_current_session_state,
        )
    else:
        if raw_kite() is not None:
            st.warning("No expiries found. Check Kite session.")
        else:
            st.caption("Connect Kite to auto-load expiries & strikes.")
        opt_expiry = st.date_input(
            "Expiry (manual)",
            key="bt_opt_expiry",
            on_change=persist_current_session_state,
        )
    return opt_underlying, opt_expiry


def instrument_controls(
    asset_type: str,
    opt_underlying: str,
    opt_expiry: date,
) -> tuple[str, str, str, int | float, str, int]:
    sidebar_heading("Instrument", "fa-chart-simple")
    if asset_type == "Stock / Index":
        symbol, exchange, timeframe = _stock_controls()
        return symbol, exchange, timeframe, 0, "CE", 1

    symbol, timeframe, opt_strike, opt_type = _option_controls(opt_underlying, opt_expiry)
    lot_size = get_nfo_lot_size(opt_underlying, opt_expiry)
    return symbol, "NFO", timeframe, opt_strike, opt_type, lot_size


def _stock_controls() -> tuple[str, str, str]:
    symbol = st.selectbox(
        "Symbol",
        POPULAR_STOCKS,
        help="Type to search the list",
        key="bt_symbol",
        on_change=persist_current_session_state,
    )
    exchange_col, timeframe_col = st.columns(2)
    with exchange_col:
        exchange = st.selectbox(
            "Exchange",
            ["NSE", "BSE"],
            key="bt_exchange",
            on_change=persist_current_session_state,
        )
    with timeframe_col:
        timeframe = _timeframe_selectbox()
    return symbol, exchange, timeframe


def _option_controls(opt_underlying: str, opt_expiry: date) -> tuple[str, str, int | float, str]:
    available_strikes = fetch_nfo_strikes(opt_underlying, opt_expiry)
    strike_col, type_col = st.columns(2)
    with strike_col:
        opt_strike = _strike_control(available_strikes)
    with type_col:
        opt_type = st.radio(
            "Type",
            ["CE", "PE", "BOTH"],
            horizontal=True,
            key="bt_opt_type",
            on_change=persist_current_session_state,
        )
    return f"{opt_underlying} {int(opt_strike)} {opt_type}", _timeframe_selectbox(), opt_strike, opt_type


def _strike_control(available_strikes: list[int]) -> int | float:
    if available_strikes:
        saved_strike = st.session_state.get("bt_opt_strike")
        if saved_strike not in available_strikes:
            st.session_state["bt_opt_strike"] = available_strikes[len(available_strikes) // 2]
        return st.selectbox(
            "Strike",
            available_strikes,
            key="bt_opt_strike",
            on_change=persist_current_session_state,
        )
    return st.number_input(
        "Strike",
        step=50,
        min_value=1,
        key="bt_opt_strike",
        on_change=persist_current_session_state,
    )


def _timeframe_selectbox() -> str:
    if st.session_state.get("bt_timeframe") not in TIMEFRAMES:
        st.session_state["bt_timeframe"] = "5minute"
    return st.selectbox(
        "Interval",
        TIMEFRAMES,
        key="bt_timeframe",
        on_change=persist_current_session_state,
    )
