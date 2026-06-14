"""Reusable sidebar UI components for Backtest controls."""
from __future__ import annotations

import streamlit as st

from src.ui.backtest.data import kite_credentials
from src.ui.backtest.state import persist_current_session_state


def render_panel_title() -> None:
    st.html(
        """
        <div class="sidebar-panel-title">
            <i class="fa-solid fa-sliders" aria-hidden="true"></i>
            <div>
                <strong>Backtest Controls</strong>
                <span>Configure and run</span>
            </div>
        </div>
        """
    )


def sidebar_heading(label: str, icon: str) -> None:
    st.html(
        f"""
        <div class="sidebar-section-heading">
            <i class="fa-solid {icon}" aria-hidden="true"></i>
            <span>{label}</span>
        </div>
        """
    )


def asset_type_control() -> str:
    return st.radio(
        "Asset Type",
        ["Stock / Index", "Option"],
        horizontal=True,
        label_visibility="collapsed",
        key="bt_asset_type",
        on_change=persist_current_session_state,
    )


def data_source_controls() -> tuple[str, str | None]:
    sidebar_heading("Data Source", "fa-database")
    data_source = st.radio(
        "src",
        ["Kite Connect", "CSV File"],
        horizontal=True,
        label_visibility="collapsed",
        key="bt_data_source",
        on_change=persist_current_session_state,
    )
    csv_path = None
    if data_source == "CSV File":
        csv_path = st.text_input(
            "CSV path",
            placeholder="data/NIFTY_5min.csv",
            key="bt_csv_path",
            on_change=persist_current_session_state,
        )
    return data_source, csv_path


def render_kite_status(data_source: str) -> None:
    if data_source != "Kite Connect":
        return
    api_key, access_token = kite_credentials()
    if api_key and access_token:
        st.success("Kite connected")
    else:
        st.warning("Not logged in -> Kite Auth")
