"""Persistence for Live Monitor controls."""
from __future__ import annotations

from datetime import date, timedelta

import streamlit as st

from config.settings import live_execution_settings
from src.core.enums import FillPolicy, TradingMode
from src.data import persistence as _db
from src.strategies.registry import DEFAULT_STRATEGY_KEY, strategy_keys


_SETTINGS_KEY = "live_form"


def _next_thursday() -> date:
    today = date.today()
    days = (3 - today.weekday()) % 7
    return today + timedelta(days=days or 7)


def _date_from_saved(raw: object, fallback: date) -> date:
    if isinstance(raw, date):
        return raw
    if isinstance(raw, str):
        return date.fromisoformat(raw)
    return fallback


def _valid_strategy_key(raw: object) -> str:
    key = str(raw or DEFAULT_STRATEGY_KEY)
    return key if key in strategy_keys() else DEFAULT_STRATEGY_KEY


def _valid_mode(raw: object) -> str:
    try:
        return TradingMode(str(raw)).value
    except ValueError:
        return TradingMode.PAPER.value


def _software_stop_buffer(raw: object) -> float:
    from src.ui.live.sidebar import SOFTWARE_STOP_BUFFER_OPTIONS  # local import avoids circular dependency at module load

    if raw is None or raw == "":
        value = -1.0
    else:
        value = -abs(float(raw))
    # Snap to the nearest valid option so a stale saved value never breaks the selectbox.
    return min(SOFTWARE_STOP_BUFFER_OPTIONS, key=lambda opt: abs(opt - value))


def init_live_form_defaults() -> None:
    if st.session_state.get("_live_db_loaded"):
        return

    _db.init_db()
    saved = _db.load_setting(_SETTINGS_KEY, {}) or {}
    cfg = live_execution_settings

    def set_default(ss_key: str, raw: object, fallback: object, converter=None) -> None:
        if ss_key in st.session_state:
            return
        value = fallback if raw is None else raw
        try:
            st.session_state[ss_key] = converter(value) if converter else value
        except Exception:
            st.session_state[ss_key] = fallback

    set_default("live_mode", saved.get("mode"), TradingMode.PAPER.value, _valid_mode)
    set_default("live_strategy_key", saved.get("strategy_key"), DEFAULT_STRATEGY_KEY, _valid_strategy_key)
    set_default("live_asset_type", saved.get("asset_type"), "Stock / Index")
    set_default("live_symbol", saved.get("symbol"), "NIFTY")
    set_default("live_exchange", saved.get("exchange"), "NSE")
    set_default("live_timeframe", saved.get("timeframe"), "5minute")
    set_default("live_opt_underlying", saved.get("opt_underlying"), "NIFTY")
    set_default("live_opt_expiry", saved.get("opt_expiry"), _next_thursday(), lambda value: _date_from_saved(value, _next_thursday()))
    set_default("live_opt_strike", saved.get("opt_strike"), 24000, int)
    set_default("live_opt_type", saved.get("opt_type"), "CE")
    set_default("live_fast_ema", saved.get("fast_ema"), 20, int)
    set_default("live_slow_ema", saved.get("slow_ema"), 50, int)
    set_default("live_rr", saved.get("rr"), 4.0, float)
    set_default("live_max_stop_loss_points", saved.get("max_stop_loss_points"), 0.0, float)
    set_default("live_dual_target", saved.get("dual_target"), False, bool)
    set_default("live_dual_target_t1_r", saved.get("dual_target_t1_r"), 2.0, float)
    set_default("live_dual_target_breakeven", saved.get("dual_target_breakeven"), False, bool)
    set_default("live_breakeven_buffer_r", saved.get("breakeven_buffer_r"), 0.0, float)
    set_default("live_time_breakeven_enabled", saved.get("time_breakeven_enabled"), False, bool)
    set_default("live_time_breakeven_minutes", saved.get("time_breakeven_minutes"), 15.0, float)
    set_default("live_dual_target_risk_cap_enabled", saved.get("dual_target_risk_cap_enabled"), False, bool)
    set_default("live_dual_target_max_risk_points", saved.get("dual_target_max_risk_points"), 0.0, float)
    set_default("live_from_date", saved.get("from_date"), date.today() - timedelta(days=6), lambda value: _date_from_saved(value, date.today() - timedelta(days=6)))
    set_default("live_to_date", saved.get("to_date"), date.today(), lambda value: _date_from_saved(value, date.today()))
    set_default("live_wait_min", saved.get("wait_min"), 50, int)
    set_default("live_force_exit_h", saved.get("force_exit_h"), 15, int)
    set_default("live_force_exit_m", saved.get("force_exit_m"), 10, int)
    set_default("live_stock_qty", saved.get("stock_qty"), saved.get("qty", 1), int)
    set_default("live_option_lots", saved.get("option_lots"), 1, int)
    set_default("live_max_trades", saved.get("max_trades"), 1, int)
    set_default("live_max_daily_loss", saved.get("max_daily_loss"), 5000.0, float)
    set_default("live_max_capital", saved.get("max_capital"), 100000.0, float)
    set_default("live_fill_policy", saved.get("fill_policy"), FillPolicy.CONSERVATIVE.value)
    set_default("live_data_source", saved.get("data_source"), "Kite Connect")
    set_default("live_csv_path", saved.get("csv_path"), "")
    set_default("live_entry_bandwidth_points", saved.get("entry_bandwidth_points"), cfg.entry_bandwidth_points, float)
    set_default("live_max_entry_slippage_points", saved.get("max_entry_slippage_points"), cfg.max_entry_slippage_points, float)
    set_default("live_max_entry_slippage_risk_fraction", saved.get("max_entry_slippage_risk_fraction"), cfg.max_entry_slippage_risk_fraction, float)
    set_default("live_entry_wait_timeout_seconds", saved.get("entry_wait_timeout_seconds"), cfg.entry_wait_timeout_seconds, float)
    set_default("live_price_check_interval_ms", saved.get("price_check_interval_ms"), cfg.price_check_interval_ms, int)
    set_default("live_order_checks_per_second", saved.get("order_checks_per_second"), cfg.order_checks_per_second, float)
    set_default("live_entry_order_timeout_seconds", saved.get("entry_order_timeout_seconds"), cfg.entry_order_timeout_seconds, float)
    set_default("live_exit_timeout_seconds", saved.get("exit_timeout_seconds"), cfg.exit_timeout_seconds, float)
    set_default("live_exit_retry_delay_seconds", saved.get("exit_retry_delay_seconds"), cfg.exit_retry_delay_seconds, float)
    set_default("live_stop_limit_retries_before_market", saved.get("stop_limit_retries_before_market"), cfg.stop_limit_retries_before_market, int)
    set_default("live_stop_loss_market_exit", saved.get("stop_loss_market_exit"), True, bool)
    set_default("live_tick_buffer_points", saved.get("tick_buffer_points"), cfg.tick_buffer_points, float)
    set_default("live_software_stop_buffer_points", saved.get("software_stop_buffer_points"), cfg.software_stop_buffer_points, _software_stop_buffer)
    set_default("live_max_tick_age_seconds", saved.get("max_tick_age_seconds"), cfg.max_tick_age_seconds, float)
    set_default("live_audit_log_dir", saved.get("audit_log_dir"), cfg.audit_log_dir)
    set_default("live_software_exit_only", saved.get("software_exit_only"), cfg.software_exit_only, bool)
    set_default("live_place_gtt_stop_backup", saved.get("place_gtt_stop_backup"), cfg.place_gtt_stop_backup, bool)
    set_default("live_place_target_order", saved.get("place_target_order"), cfg.place_target_order, bool)
    set_default("live_place_protective_stop", saved.get("place_protective_stop"), cfg.place_protective_stop, bool)
    set_default("live_use_stop_market", saved.get("use_stop_market"), cfg.use_stop_market, bool)
    set_default("live_chart_previous_days", saved.get("chart_previous_days"), 0, int)
    set_default("live_chart_refresh_seconds", saved.get("chart_refresh_seconds"), 30, int)
    set_default("live_socket_reconcile_settle_seconds", saved.get("socket_reconcile_settle_seconds"), 3, int)
    set_default("live_execute_instant", saved.get("execute_instant"), False, bool)

    st.session_state["_live_db_loaded"] = True


def persist_current_live_state() -> None:
    save_live_form_state(live_state_values())


def save_live_form_state(values: dict[str, object]) -> None:
    _db.save_setting(_SETTINGS_KEY, values)
    st.session_state["_live_saved"] = values


def live_state_values() -> dict[str, object]:
    asset_type = str(st.session_state.get("live_asset_type", "Stock / Index"))
    software_stop_buffer = _software_stop_buffer(st.session_state.get("live_software_stop_buffer_points", -1.0))
    opt_underlying = str(st.session_state.get("live_opt_underlying", "NIFTY"))
    opt_strike = int(st.session_state.get("live_opt_strike", 0) or 0)
    opt_type = str(st.session_state.get("live_opt_type", "CE"))
    symbol = (
        f"{opt_underlying} {opt_strike} {opt_type}"
        if asset_type == "Option" and opt_strike
        else str(st.session_state.get("live_symbol", "NIFTY"))
    )
    exchange = "NFO" if asset_type == "Option" else str(st.session_state.get("live_exchange", "NSE"))
    qty = int(st.session_state.get("live_option_lots" if asset_type == "Option" else "live_stock_qty", 1) or 1)
    return {
        "mode": str(st.session_state.get("live_mode", TradingMode.PAPER.value)),
        "strategy_key": _valid_strategy_key(st.session_state.get("live_strategy_key")),
        "asset_type": asset_type,
        "symbol": symbol,
        "exchange": exchange,
        "timeframe": str(st.session_state.get("live_timeframe", "5minute")),
        "opt_underlying": opt_underlying,
        "opt_expiry": str(st.session_state.get("live_opt_expiry", _next_thursday())),
        "opt_strike": opt_strike,
        "opt_type": opt_type,
        "fast_ema": int(st.session_state.get("live_fast_ema", 20) or 20),
        "slow_ema": int(st.session_state.get("live_slow_ema", 50) or 50),
        "rr": float(st.session_state.get("live_rr", 4.0) or 4.0),
        "max_stop_loss_points": float(st.session_state.get("live_max_stop_loss_points", 0.0) or 0.0),
        "dual_target": bool(st.session_state.get("live_dual_target", False)),
        "dual_target_t1_r": float(st.session_state.get("live_dual_target_t1_r", 2.0) or 2.0),
        "dual_target_breakeven": bool(st.session_state.get("live_dual_target_breakeven", False)),
        "breakeven_buffer_r": float(st.session_state.get("live_breakeven_buffer_r", 0.0) or 0.0),
        "time_breakeven_enabled": bool(st.session_state.get("live_time_breakeven_enabled", False)),
        "time_breakeven_minutes": float(st.session_state.get("live_time_breakeven_minutes", 15.0) or 15.0),
        "dual_target_risk_cap_enabled": bool(st.session_state.get("live_dual_target_risk_cap_enabled", False)),
        "dual_target_max_risk_points": float(st.session_state.get("live_dual_target_max_risk_points", 0.0) or 0.0),
        "from_date": str(st.session_state.get("live_from_date", date.today() - timedelta(days=6))),
        "to_date": str(st.session_state.get("live_to_date", date.today())),
        "wait_min": int(st.session_state.get("live_wait_min", 50) or 50),
        "force_exit_h": int(st.session_state.get("live_force_exit_h", 15) or 15),
        "force_exit_m": int(st.session_state.get("live_force_exit_m", 10) or 10),
        "qty": qty,
        "stock_qty": int(st.session_state.get("live_stock_qty", 1) or 1),
        "option_lots": int(st.session_state.get("live_option_lots", 1) or 1),
        "effective_qty": int(st.session_state.get("live_effective_qty", qty) or qty),
        "max_trades": int(st.session_state.get("live_max_trades", 1) or 1),
        "max_daily_loss": float(st.session_state.get("live_max_daily_loss", 5000) or 5000),
        "max_capital": float(st.session_state.get("live_max_capital", 100000) or 100000),
        "fill_policy": str(st.session_state.get("live_fill_policy", FillPolicy.CONSERVATIVE.value)),
        "data_source": str(st.session_state.get("live_data_source", "Kite Connect")),
        "csv_path": str(st.session_state.get("live_csv_path", "") or ""),
        "entry_bandwidth_points": float(st.session_state.get("live_entry_bandwidth_points", 1.5) or 1.5),
        "max_entry_slippage_points": float(st.session_state.get("live_max_entry_slippage_points", 1.25) or 1.25),
        "max_entry_slippage_risk_fraction": float(st.session_state.get("live_max_entry_slippage_risk_fraction", 0.25) or 0.25),
        "entry_wait_timeout_seconds": float(st.session_state.get("live_entry_wait_timeout_seconds", 10.0) or 10.0),
        "price_check_interval_ms": int(st.session_state.get("live_price_check_interval_ms", 75) or 75),
        "order_checks_per_second": float(st.session_state.get("live_order_checks_per_second", 2.0) or 2.0),
        "entry_order_timeout_seconds": float(st.session_state.get("live_entry_order_timeout_seconds", 5.0) or 5.0),
        "exit_timeout_seconds": float(st.session_state.get("live_exit_timeout_seconds", 2.0) or 2.0),
        "exit_retry_delay_seconds": float(st.session_state.get("live_exit_retry_delay_seconds", 0.25) or 0.25),
        "stop_limit_retries_before_market": int(st.session_state.get("live_stop_limit_retries_before_market", 0) or 0),
        "stop_loss_market_exit": bool(st.session_state.get("live_stop_loss_market_exit", True)),
        "tick_buffer_points": float(st.session_state.get("live_tick_buffer_points", 0.0) or 0.0),
        "software_stop_buffer_points": software_stop_buffer,
        "max_tick_age_seconds": float(st.session_state.get("live_max_tick_age_seconds", 2.0) or 2.0),
        "audit_log_dir": str(st.session_state.get("live_audit_log_dir", "logs/live") or "logs/live"),
        "software_exit_only": bool(st.session_state.get("live_software_exit_only", True)),
        "place_gtt_stop_backup": bool(st.session_state.get("live_place_gtt_stop_backup", False)),
        "place_target_order": bool(st.session_state.get("live_place_target_order", True)),
        "place_protective_stop": bool(st.session_state.get("live_place_protective_stop", True)),
        "use_stop_market": bool(st.session_state.get("live_use_stop_market", True)),
        "chart_previous_days": int(st.session_state.get("live_chart_previous_days", 0) or 0),
        "chart_refresh_seconds": int(st.session_state.get("live_chart_refresh_seconds", 30) or 30),
        "socket_reconcile_settle_seconds": int(st.session_state.get("live_socket_reconcile_settle_seconds", 3) or 3),
        "execute_instant": bool(st.session_state.get("live_execute_instant", False)),
    }
