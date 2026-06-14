"""
DataFrame formatters for Streamlit trade journal and signal tables.
"""
from __future__ import annotations

from typing import Optional

import pandas as pd
import streamlit as st


def _style_pnl(val: object) -> str:
    try:
        s = str(val).replace("₹", "").replace(",", "").strip()
        return "color: #28a745; font-weight:600" if float(s) >= 0 else "color: #dc3545; font-weight:600"
    except Exception:
        return ""


def render_trade_table(trades_df: pd.DataFrame) -> None:
    if trades_df.empty:
        st.info("No trades to display.")
        return

    display = trades_df.copy()

    for col in ["entry_price", "exit_price", "stop_loss", "target"]:
        if col in display.columns:
            display[col] = display[col].map(lambda x: f"{x:.2f}" if pd.notna(x) else "")

    if "pnl" in display.columns:
        display["pnl"] = display["pnl"].map(
            lambda x: f"₹{x:,.2f}" if pd.notna(x) else ""
        )
    if "pnl_percent" in display.columns:
        display["pnl_percent"] = display["pnl_percent"].map(
            lambda x: f"{x:.2f}%" if pd.notna(x) else ""
        )
    if "duration_min" in display.columns:
        display["duration_min"] = display["duration_min"].map(
            lambda x: f"{x:.0f} min" if pd.notna(x) else ""
        )
    if "r_multiple" in display.columns:
        display["r_multiple"] = display["r_multiple"].map(
            lambda x: f"{x:.2f}R" if pd.notna(x) else ""
        )

    styled = display.style
    if "pnl" in display.columns:
        styled = styled.map(_style_pnl, subset=["pnl"])
    if "exit_reason" in display.columns:
        def _style_reason(val: object) -> str:
            s = str(val)
            if "TARGET" in s.upper():
                return "color: #28a745"
            if "STOP" in s.upper():
                return "color: #dc3545"
            if "FORCE" in s.upper():
                return "color: #ffc107"
            return ""
        styled = styled.map(_style_reason, subset=["exit_reason"])

    st.dataframe(styled, width="stretch", hide_index=True)


def render_signals_table(signals_df: pd.DataFrame) -> None:
    if signals_df.empty:
        st.info("No signals to display.")
        return
    st.dataframe(signals_df, width="stretch", hide_index=True)


def download_trades_csv(trades_df: pd.DataFrame, filename: str = "trades.csv", key: str | None = None) -> None:
    if trades_df.empty:
        return
    st.download_button(
        label="\uf019  Download Trade Journal (CSV)",
        data=trades_df.to_csv(index=False),
        file_name=filename,
        mime="text/csv",
        key=key,
    )

def download_signals_csv(signals_df: pd.DataFrame, filename: str = "signals.csv", key: str | None = None) -> None:
    if signals_df.empty:
        return
    st.download_button(
        label="\uf019  Download Signals (CSV)",
        data=signals_df.to_csv(index=False),
        file_name=filename,
        mime="text/csv",
        key=key,
    )
