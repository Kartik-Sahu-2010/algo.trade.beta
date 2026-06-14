"""
Live / Paper Trading Monitor page.
LIVE mode has multiple safety gates — all must pass before any order is placed.
"""
from __future__ import annotations

import os
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

import streamlit as st

from config.settings import app_settings
from src.core.enums import TradingMode

_LIVE_WARNING = """
**You are about to enable live order placement.**
This will send real orders to your Kite Connect account and may result in **real financial losses**.

Before proceeding, confirm all of the following:
- Strategy thoroughly tested in BACKTEST and PAPER modes
- Position sizes and stop losses are configured correctly
- Kite API credentials are valid with sufficient margin
- You understand and accept the risk of algorithmic trading

*Anthropic and the software authors accept no liability for trading losses.*
"""


def _kite_credentials() -> tuple[str, str]:
    ak = st.session_state.get("kite_api_key") or os.environ.get("KITE_API_KEY", "")
    at = st.session_state.get("kite_access_token") or os.environ.get("KITE_ACCESS_TOKEN", "")
    env_path = Path(".env")
    if env_path.exists() and (not ak or not at):
        for line in env_path.read_text().splitlines():
            if "=" in line and not line.strip().startswith("#"):
                k, _, v = line.partition("=")
                k, v = k.strip(), v.strip()
                if k == "KITE_API_KEY" and not ak:
                    ak = v
                if k == "KITE_ACCESS_TOKEN" and not at:
                    at = v
    return ak, at


def _fetch_kite_summary(api_key: str, access_token: str) -> dict:
    """Fetch today's positions, orders, and margins from Kite."""
    try:
        from kiteconnect import KiteConnect  # type: ignore
        kite = KiteConnect(api_key=api_key)
        kite.set_access_token(access_token)

        positions  = kite.positions().get("net", [])
        orders     = kite.orders()
        margins    = kite.margins()
        profile    = kite.profile()

        open_pos   = [p for p in positions if p.get("quantity", 0) != 0]
        today_ord  = [o for o in orders if o.get("status") not in ("CANCELLED", "REJECTED")]
        equity_avail = margins.get("equity", {}).get("available", {}).get("cash", 0)

        return {
            "ok": True,
            "name": profile.get("user_name", ""),
            "open_positions": open_pos,
            "orders": today_ord,
            "equity_cash": equity_avail,
            "raw_positions": positions,
        }
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def render() -> None:
    st.title("Live / Paper Trading Monitor")
    st.caption("Monitor positions and orders. Live trading requires explicit authorization.")

    api_key, access_token = _kite_credentials()
    kite_connected = bool(api_key and access_token)

    # ── Status row ────────────────────────────────────────────────────────────
    live_gate_env = os.environ.get("ENABLE_LIVE_TRADING", "false").lower() == "true"

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Kite", "Connected" if kite_connected else "Offline",
              delta=None, delta_color="off")
    c2.metric("Live Gate", "OPEN" if live_gate_env else "CLOSED",
              delta=None, delta_color="off")
    c3.metric("Date", date.today().strftime("%d %b %Y"), delta=None, delta_color="off")
    c4.metric("Mode", "LIVE" if live_gate_env else "PAPER/BACKTEST",
              delta=None, delta_color="off")

    st.divider()

    # ── Mode selector ─────────────────────────────────────────────────────────
    mode_tab, status_tab = st.tabs(["\uf013  Trading Mode", "\uf080  Positions & Orders"])

    with mode_tab:
        selected_mode = st.selectbox(
            "Select mode",
            [m.value for m in TradingMode],
            index=0,
            label_visibility="collapsed",
        )

        if selected_mode == TradingMode.LIVE.value:
            with st.container(border=True):
                st.error(_LIVE_WARNING)

                if not live_gate_env:
                    st.error(
                        "**ENABLE_LIVE_TRADING is not set to `true` in your `.env`.**  \n"
                        "Live orders are blocked until this is explicitly enabled.",
                    )
                else:
                    confirm = st.checkbox(
                        "I understand the risks and confirm I want to place LIVE orders",
                        value=False,
                    )
                    if confirm:
                        st.success(
                            "Live trading gate open. Implement `KiteTickAggregator` "
                            "and wire it to `ExecutionEngine.on_candle_close()`.",
                        )
                    else:
                        st.warning("Check the box above to enable live order placement.")

        elif selected_mode == TradingMode.PAPER.value:
            st.info(
                "**Paper trading mode** — orders are simulated at real market prices "
                "but nothing is sent to the exchange. Safe for strategy validation.",
            )

        else:
            st.info(
                "Backtest mode selected. Go to **Backtest** to run a historical simulation.",
            )

    with status_tab:
        if not kite_connected:
            st.info(
                "Connect Kite in **Kite Auth** to see live positions and orders.",
            )
            return

        if st.button("Refresh", type="secondary"):
            st.session_state.pop("_monitor_data", None)

        if "_monitor_data" not in st.session_state:
            with st.spinner("Fetching data from Kite…"):
                st.session_state["_monitor_data"] = _fetch_kite_summary(api_key, access_token)

        data = st.session_state["_monitor_data"]

        if not data.get("ok"):
            st.error(
                f"Could not fetch Kite data: {data.get('error')}  \n"
                "Token may have expired — go to **Kite Auth** and re-login.",
            )
            return

        import pandas as pd

        # Summary row
        open_pos = data["open_positions"]
        orders   = data["orders"]
        eq_cash  = data["equity_cash"]

        r1, r2, r3 = st.columns(3)
        r1.metric("Open Positions", len(open_pos))
        r2.metric("Orders Today",   len(orders))
        r3.metric("Available Cash", f"₹{eq_cash:,.0f}")

        st.markdown(f"**Account:** {data.get('name', '')}")
        st.divider()

        # Open positions
        st.markdown("##### Open Positions")
        if open_pos:
            pos_df = pd.DataFrame(open_pos)[
                [c for c in [
                    "tradingsymbol", "exchange", "quantity", "average_price",
                    "last_price", "pnl", "product",
                ] if c in pd.DataFrame(open_pos).columns]
            ]
            # Color-code PnL
            def _color_pnl(val):
                try:
                    v = float(val)
                    return "color: #28a745" if v >= 0 else "color: #dc3545"
                except Exception:
                    return ""
            styled = pos_df.style
            if "pnl" in pos_df.columns:
                styled = styled.map(_color_pnl, subset=["pnl"])
            st.dataframe(styled, width="stretch")
        else:
            st.info("No open positions.")

        # Orders today
        st.markdown("##### Orders Today")
        if orders:
            ord_df = pd.DataFrame(orders)[
                [c for c in [
                    "tradingsymbol", "transaction_type", "quantity",
                    "price", "status", "order_type", "placed_at",
                ] if c in pd.DataFrame(orders).columns]
            ]
            st.dataframe(ord_df, width="stretch")
        else:
            st.info("No orders today.")
