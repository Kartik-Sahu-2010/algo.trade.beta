"""Manual one-share live order test page."""
from __future__ import annotations

from dataclasses import asdict
import importlib
import os
from pathlib import Path
from typing import Any
from uuid import uuid4

import pandas as pd
import streamlit as st
from dotenv import load_dotenv

from config.settings import AppSettings, KiteSettings, LiveExecutionConfig
from src.core.enums import Side, TradingMode
from src.engine.live_order_client import KiteOrderClient
from src.engine import manual_test_order as manual_test_order_helpers

manual_test_order_helpers = importlib.reload(manual_test_order_helpers)
append_test_order_log = manual_test_order_helpers.append_test_order_log
build_manual_test_order_request = manual_test_order_helpers.build_manual_test_order_request
limit_price_from_quote = manual_test_order_helpers.limit_price_from_quote
position_quantity = manual_test_order_helpers.position_quantity
public_ip_snapshot = manual_test_order_helpers.public_ip_snapshot
snapshot_fields = manual_test_order_helpers.snapshot_fields
build_test_order_log_path = manual_test_order_helpers.test_order_log_path
build_test_order_text_log_path = manual_test_order_helpers.test_order_text_log_path
wait_for_terminal_order = manual_test_order_helpers.wait_for_terminal_order


_LOG_BASE_DIR = Path("logs/test_orders")


def _kite() -> Any:
    settings = KiteSettings()
    if not settings.api_key or not settings.access_token:
        raise RuntimeError("KITE_API_KEY and KITE_ACCESS_TOKEN are required")
    from kiteconnect import KiteConnect  # type: ignore

    kite = KiteConnect(api_key=settings.api_key)
    kite.set_access_token(settings.access_token)
    return kite


def _broker_state(kite: Any, exchange: str, symbol: str) -> dict[str, Any]:
    positions = kite.positions()
    orders = kite.orders()
    margins = kite.margins()
    tick_size = _instrument_tick_size(kite, exchange, symbol)
    quote_key = f"{exchange}:{symbol}"
    quote = {}
    try:
        quote = kite.quote([quote_key]).get(quote_key, {})
    except Exception as exc:
        quote = {"error": str(exc)}
    equity_cash = margins.get("equity", {}).get("available", {}).get("cash", "") if isinstance(margins, dict) else ""
    return {
        "positions": positions,
        "orders": orders,
        "margins": margins,
        "quote": quote,
        "tick_size": tick_size,
        "net_position": position_quantity(positions, exchange=exchange, symbol=symbol),
        "equity_cash": equity_cash,
        "order_count_today": len(orders) if isinstance(orders, list) else 0,
    }


def _instrument_tick_size(kite: Any, exchange: str, symbol: str) -> float:
    try:
        instruments = kite.instruments(exchange)
    except Exception:
        return 0.05
    clean_symbol = symbol.strip().upper()
    for row in instruments:
        if str(row.get("tradingsymbol", "")).upper() != clean_symbol:
            continue
        try:
            tick_size = float(row.get("tick_size") or 0.0)
        except Exception:
            tick_size = 0.0
        return tick_size if tick_size > 0 else 0.05
    return 0.05


def _log_event(event_type: str, row: dict[str, Any]) -> Path:
    payload = {
        "event_time": pd.Timestamp.now(tz="Asia/Kolkata").isoformat(),
        "event_type": event_type,
        "mode": TradingMode.LIVE.value,
        **row,
    }
    return append_test_order_log(payload, base_dir=_LOG_BASE_DIR)


def _base_log_row(test_id: str, exchange: str, symbol: str, state: dict[str, Any], ips: dict[str, str]) -> dict[str, Any]:
    return {
        "test_id": test_id,
        "exchange": exchange,
        "symbol": symbol,
        "public_ipv4": ips.get("public_ipv4", ""),
        "public_ip_auto": ips.get("public_ip_auto", ""),
        "net_position_before": state.get("net_position", ""),
        "equity_cash": state.get("equity_cash", ""),
        "order_count_today": state.get("order_count_today", ""),
        "tick_size": state.get("tick_size", ""),
    }


def _place_limit_order(
    *,
    kite: Any,
    side: Side,
    exchange: str,
    symbol: str,
    product: str,
    limit_price: float,
    state: dict[str, Any],
    ips: dict[str, str],
    test_id: str,
) -> tuple[str, Path]:
    request = build_manual_test_order_request(symbol=symbol, exchange=exchange, side=side, price=limit_price, product=product)
    client = KiteOrderClient(kite, mode=TradingMode.LIVE, enable_live_trading=AppSettings().enable_live_trading)
    base = _base_log_row(test_id, exchange, symbol, state, ips)
    base.update(
        {
            "side": side.value,
            "quantity": request.quantity,
            "order_type": request.order_type,
            "product": request.product,
            "variety": request.variety,
            "validity": request.validity,
            "price": request.price,
            "request": asdict(request),
        }
    )
    _log_event(f"{side.value}_REQUEST", base)
    try:
        placed = client.place_order(request)
        placed_fields = snapshot_fields(placed)
        _log_event(f"{side.value}_PLACED", {**base, **placed_fields})
        terminal = wait_for_terminal_order(client.get_order, placed.order_id, timeout_seconds=5.0)
        if terminal is not None and not terminal.is_terminal:
            _log_event(f"{side.value}_CANCEL_REQUEST", {**base, **snapshot_fields(terminal)})
            cancelled = client.cancel_order(placed.order_id, request.variety)
            refreshed = client.get_order(placed.order_id) or cancelled
            after_cancel_state = _broker_state(kite, exchange, symbol)
            log_path = _log_event(
                f"{side.value}_CANCELLED",
                {**base, **snapshot_fields(refreshed), "net_position_after": after_cancel_state.get("net_position", "")},
            )
            return f"{side.value} order {placed.order_id} stayed open for 5s and was cancelled", log_path

        after_state = _broker_state(kite, exchange, symbol)
        terminal_fields = snapshot_fields(terminal)
        log_path = _log_event(
            f"{side.value}_TERMINAL",
            {**base, **terminal_fields, "net_position_after": after_state.get("net_position", "")},
        )
        status = terminal.status if terminal else placed.status
        return f"{side.value} order {placed.order_id} status: {status}", log_path
    except Exception as exc:
        log_path = _log_event(
            f"{side.value}_FAILED",
            {**base, "error_type": exc.__class__.__name__, "error_message": str(exc)},
        )
        raise RuntimeError(f"{side.value} test order failed: {exc}") from exc


def _read_log_tail(path: Path, rows: int = 50) -> pd.DataFrame:
    if not path.exists() or path.stat().st_size == 0:
        return pd.DataFrame()
    try:
        return pd.read_csv(path).tail(rows)
    except Exception:
        return pd.DataFrame()


def _read_text_tail(path: Path, lines: int = 160) -> str:
    if not path.exists() or path.stat().st_size == 0:
        return ""
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        return "".join(handle.readlines()[-lines:])


def render() -> None:
    load_dotenv(".env", override=True)
    st.title("Manual Test Order")
    st.caption("One-share live order probe with a separate detailed audit log.")

    settings = AppSettings()
    live_execution = LiveExecutionConfig()
    with st.sidebar:
        st.html(
            """
            <div class="sidebar-panel-title">
                <i class="fa-solid fa-vial" aria-hidden="true"></i>
                <div>
                    <strong>Test Order Controls</strong>
                    <span>One-share probe</span>
                </div>
            </div>
            """
        )
        exchange = st.selectbox("Exchange", ["NSE", "BSE"], index=0)
        symbol = st.text_input("Symbol", value="RELIANCE").strip().upper()
        st.text_input("Quantity", value="1", disabled=True, help="Manual test orders are hard-limited to one share.")
        st.text_input("Order type", value="LIMIT", disabled=True)
        product = st.text_input("Product", value=live_execution.order_product, disabled=True)

    notice = st.session_state.pop("manual_test_notice", "") if "manual_test_notice" in st.session_state else ""
    if notice:
        st.success(notice)

    if not settings.enable_live_trading:
        st.error("ENABLE_LIVE_TRADING is not true. This page will not place orders until the live gate is enabled.")

    try:
        kite = _kite()
    except Exception as exc:
        st.error(str(exc))
        return

    ips = public_ip_snapshot()
    try:
        state = _broker_state(kite, exchange, symbol)
    except Exception as exc:
        state = {"net_position": "", "equity_cash": "", "order_count_today": "", "error": str(exc)}
        st.error(f"Kite read check failed: {exc}")

    metric_cols = st.columns(4)
    metric_cols[0].metric("IPv4", ips.get("public_ipv4", ""))
    metric_cols[1].metric("Auto IP", ips.get("public_ip_auto", ""))
    metric_cols[2].metric("Net Position", state.get("net_position", ""))
    metric_cols[3].metric("Orders Today", state.get("order_count_today", ""))
    tick_size = float(state.get("tick_size") or 0.05)

    quote = state.get("quote", {}) if isinstance(state, dict) else {}
    if quote:
        st.caption(f"Quote snapshot: `{quote}`")

    try:
        buy_limit_price = limit_price_from_quote(quote, Side.BUY, tick_size=tick_size)
    except Exception:
        buy_limit_price = 0.0
    try:
        sell_limit_price = limit_price_from_quote(quote, Side.SELL, tick_size=tick_size)
    except Exception:
        sell_limit_price = 0.0
    price_cols = st.columns(3)
    price_cols[0].metric("BUY Limit", f"{buy_limit_price:.2f}" if buy_limit_price > 0 else "NA")
    price_cols[1].metric("SELL Limit", f"{sell_limit_price:.2f}" if sell_limit_price > 0 else "NA")
    price_cols[2].metric("Tick Size", f"{tick_size:.2f}")

    if "manual_test_id" not in st.session_state:
        st.session_state.manual_test_id = uuid4().hex[:12]
    test_id = st.session_state.manual_test_id
    log_path = build_test_order_log_path(_LOG_BASE_DIR)
    text_log_path = build_test_order_text_log_path(_LOG_BASE_DIR)

    with st.sidebar:
        st.divider()
        st.markdown("**Preflight Log**")
        if st.button("Write read-only preflight log"):
            row = _base_log_row(test_id, exchange, symbol, state, ips)
            row.update({"response": {"positions": state.get("positions"), "orders": state.get("orders"), "quote": quote}})
            path = _log_event("PREFLIGHT", row)
            st.success(f"Preflight written to `{path}` and `{text_log_path}`")

    with st.sidebar:
        st.divider()
        st.markdown("**Buy Test**")
        buy_confirm = st.checkbox(
            f"Confirm BUY 1 {exchange}:{symbol}",
            value=False,
            help="Enable the one-share LIMIT BUY test button.",
        )
        buy_ready = settings.enable_live_trading and bool(symbol) and buy_confirm and buy_limit_price > 0
        if st.button("Place BUY 1 share", type="primary", disabled=not buy_ready):
            try:
                message, path = _place_limit_order(
                    kite=kite,
                    side=Side.BUY,
                    exchange=exchange,
                    symbol=symbol,
                    product=product,
                    limit_price=buy_limit_price,
                    state=state,
                    ips=ips,
                    test_id=test_id,
                )
                st.session_state.manual_test_notice = f"{message}. Audit CSV: {path}. Diagnostics log: {text_log_path}"
                st.rerun()
            except Exception as exc:
                st.error(str(exc))

    net_position = state.get("net_position", 0) or 0
    try:
        can_exit = int(net_position) > 0
    except Exception:
        can_exit = False

    with st.sidebar:
        st.divider()
        st.markdown("**Exit Test**")
        exit_confirm = st.checkbox(
            f"Enable SELL 1 {exchange}:{symbol}",
            value=False,
            disabled=not can_exit,
            help="Enabled only when Kite reports a positive net position for this symbol.",
        )
        exit_ready = settings.enable_live_trading and can_exit and exit_confirm and sell_limit_price > 0
        if st.button("Exit SELL 1 share", disabled=not exit_ready):
            try:
                message, path = _place_limit_order(
                    kite=kite,
                    side=Side.SELL,
                    exchange=exchange,
                    symbol=symbol,
                    product=product,
                    limit_price=sell_limit_price,
                    state=state,
                    ips=ips,
                    test_id=test_id,
                )
                st.session_state.manual_test_notice = f"{message}. Audit CSV: {path}. Diagnostics log: {text_log_path}"
                st.rerun()
            except Exception as exc:
                st.error(str(exc))

    if not can_exit:
        st.caption("Exit is disabled until Kite reports a positive net position for the selected symbol.")

    st.markdown("#### Test Order Audit")
    st.caption(f"`{log_path}`")
    log_df = _read_log_tail(log_path)
    if log_df.empty:
        st.info("No test-order log rows yet.")
    else:
        st.dataframe(log_df, width="stretch", hide_index=True)

    st.markdown("#### Diagnostics Log")
    st.caption(f"`{text_log_path}`")
    text_tail = _read_text_tail(text_log_path)
    if text_tail:
        st.code(text_tail, language="text")
    else:
        st.info("No diagnostics log rows yet.")