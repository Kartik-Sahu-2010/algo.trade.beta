"""Backtest dashboard page."""
from __future__ import annotations

import sys
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

import streamlit as st

from src.ui.backtest.models import BacktestFormValues
from src.ui.backtest.results import render_dual_option_results, render_empty_state, render_header, render_results
from src.ui.backtest.runner import run_backtest, run_forward_test
from src.ui.backtest.sidebar import render_sidebar
from src.ui.backtest.state import form_state_values, save_form_state


_AUTO_RUN_SIGNATURE_KEY = "_bt_auto_run_signature"


def render() -> None:
    values = render_sidebar()
    render_header()

    auto_requested = _should_auto_run(values)
    should_run = values.run_requested or auto_requested
    if should_run:
        if auto_requested:
            st.session_state[_AUTO_RUN_SIGNATURE_KEY] = _option_auto_run_signature(values)
        _execute_backtest(values)
        if values.run_requested and values.asset_type == "Option" and values.data_source == "Kite Connect":
            st.session_state[_AUTO_RUN_SIGNATURE_KEY] = _option_auto_run_signature(values)

    if "bt_result" not in st.session_state:
        render_empty_state()
        return

    if st.session_state.get("bt_result_mode") == "BOTH":
        render_dual_option_results(st.session_state["bt_result"], st.session_state["bt_params"], values)
    else:
        render_results(st.session_state["bt_result"], st.session_state["bt_params"], values)


def _execute_backtest(values: BacktestFormValues) -> None:
    if values.asset_type == "Option" and values.opt_type == "BOTH":
        _execute_dual_option_backtest(values)
        return

    run_result = run_backtest(values)
    st.session_state["bt_result"] = run_result.result
    st.session_state["bt_params"] = run_result.params
    st.session_state["bt_result_mode"] = values.opt_type

    if st.session_state.get("bt_ft_enabled"):
        split_pct = int(st.session_state.get("bt_ft_split_pct", 50))
        st.session_state["bt_fwd_result"] = run_forward_test(values, split_pct)
    else:
        st.session_state.pop("bt_fwd_result", None)

    payload = values.__dict__.copy()
    payload.pop("run_requested", None)
    save_form_state(form_state_values(**payload))


def _execute_dual_option_backtest(values: BacktestFormValues) -> None:
    results = {}
    params = {}
    for opt_type in ("CE", "PE"):
        leg_values = _with_option_type(values, opt_type)
        run_result = run_backtest(leg_values)
        results[opt_type] = run_result.result
        params[opt_type] = run_result.params

    st.session_state["bt_result"] = results
    st.session_state["bt_params"] = params
    st.session_state["bt_result_mode"] = "BOTH"

    if st.session_state.get("bt_ft_enabled"):
        split_pct = int(st.session_state.get("bt_ft_split_pct", 50))
        fwd_dual: dict[str, object] = {}
        for opt_type in ("CE", "PE"):
            leg_values = _with_option_type(values, opt_type)
            fwd_dual[opt_type] = run_forward_test(leg_values, split_pct)
        st.session_state["bt_fwd_result"] = fwd_dual
    else:
        st.session_state.pop("bt_fwd_result", None)

    payload = values.__dict__.copy()
    payload.pop("run_requested", None)
    save_form_state(form_state_values(**payload))


def _with_option_type(values: BacktestFormValues, opt_type: str) -> BacktestFormValues:
    return replace(
        values,
        opt_type=opt_type,
        symbol=f"{values.opt_underlying} {int(values.opt_strike)} {opt_type}",
        run_requested=False,
    )


def _should_auto_run(values: BacktestFormValues) -> bool:
    if values.asset_type != "Option" or values.data_source != "Kite Connect":
        return False
    if not values.opt_underlying or not values.opt_expiry or not values.opt_strike or not values.opt_type:
        return False
    signature = _option_auto_run_signature(values)
    return st.session_state.get(_AUTO_RUN_SIGNATURE_KEY) != signature


def _option_auto_run_signature(values: BacktestFormValues) -> tuple[object, ...]:
    return (
        values.opt_underlying,
        str(values.opt_expiry),
        int(values.opt_strike),
        values.opt_type,
        values.timeframe,
        str(values.from_date),
        str(values.to_date),
    )
