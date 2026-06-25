"""Backtest form persistence and session-state helpers."""
from __future__ import annotations

from datetime import date, timedelta

import streamlit as st

from src.core.enums import FillPolicy
from src.data import persistence as _db
from src.strategies.registry import DEFAULT_STRATEGY_KEY, strategy_keys


_SETTINGS_KEY = "bt_form"


def next_thursday() -> date:
    today = date.today()
    days = (3 - today.weekday()) % 7
    return today + timedelta(days=days or 7)


def _valid_strategy_key(raw: object) -> str:
    key = str(raw or DEFAULT_STRATEGY_KEY)
    return key if key in strategy_keys() else DEFAULT_STRATEGY_KEY


def init_form_defaults() -> None:
    if st.session_state.get("_bt_db_loaded"):
        return

    _db.init_db()
    saved = _db.load_setting(_SETTINGS_KEY, {})

    def set_default(ss_key: str, raw, converter=None) -> None:
        if raw is None or ss_key in st.session_state:
            return
        try:
            st.session_state[ss_key] = converter(raw) if converter else raw
        except Exception:
            pass

    set_default("bt_strategy_key", saved.get("strategy_key"), _valid_strategy_key)
    set_default("bt_asset_type", saved.get("asset_type"))
    set_default("bt_symbol", saved.get("symbol"))
    set_default("bt_exchange", saved.get("exchange"))
    set_default("bt_timeframe", saved.get("timeframe"))
    set_default("bt_opt_underlying", saved.get("opt_underlying"))
    set_default("bt_opt_expiry", saved.get("opt_expiry"), lambda value: date.fromisoformat(value))
    set_default("bt_opt_strike", saved.get("opt_strike"), int)
    set_default("bt_opt_type", saved.get("opt_type"))
    set_default("bt_fast_ema", saved.get("fast_ema"), int)
    set_default("bt_slow_ema", saved.get("slow_ema"), int)
    set_default("bt_rr", saved.get("rr"), float)
    set_default("bt_max_stop_loss_points", saved.get("max_stop_loss_points"), float)
    set_default("bt_dual_target", saved.get("dual_target"), bool)
    set_default("bt_dual_target_t1_r", saved.get("dual_target_t1_r"), float)
    set_default("bt_dual_target_breakeven", saved.get("dual_target_breakeven"), bool)
    set_default("bt_breakeven_buffer_r", saved.get("breakeven_buffer_r"), float)
    set_default("bt_time_breakeven_enabled", saved.get("time_breakeven_enabled"), bool)
    set_default("bt_time_breakeven_minutes", saved.get("time_breakeven_minutes"), float)
    set_default("bt_dual_target_risk_cap_enabled", saved.get("dual_target_risk_cap_enabled"), bool)
    set_default("bt_dual_target_max_risk_points", saved.get("dual_target_max_risk_points"), float)
    set_default("bt_wait_min", saved.get("wait_min"), int)
    set_default("bt_force_exit_h", saved.get("force_exit_h"), int)
    set_default("bt_force_exit_m", saved.get("force_exit_m"), int)
    set_default("bt_stock_qty", saved.get("stock_qty"), int)
    set_default("bt_option_lots", saved.get("option_lots"), int)
    set_default("bt_max_trades", saved.get("max_trades"), int)
    set_default("bt_max_daily_loss", saved.get("max_daily_loss"), float)
    set_default("bt_max_capital", saved.get("max_capital"), float)
    set_default("bt_fill_policy", saved.get("fill_policy"))
    set_default("bt_data_source", saved.get("data_source"))
    set_default("bt_csv_path", saved.get("csv_path"))
    set_default("bt_from_date", saved.get("from_date"), lambda value: date.fromisoformat(value))
    set_default("bt_to_date", saved.get("to_date"), lambda value: date.fromisoformat(value))

    fallback_defaults = {
        "bt_strategy_key": DEFAULT_STRATEGY_KEY,
        "bt_asset_type": "Stock / Index",
        "bt_symbol": "NIFTY",
        "bt_exchange": "NSE",
        "bt_timeframe": "5minute",
        "bt_opt_underlying": "NIFTY",
        "bt_opt_expiry": next_thursday(),
        "bt_opt_strike": 24000,
        "bt_opt_type": "CE",
        "bt_fast_ema": 20,
        "bt_slow_ema": 50,
        "bt_rr": 4.0,
        "bt_max_stop_loss_points": 0.0,
        "bt_dual_target": False,
        "bt_dual_target_t1_r": 2.0,
        "bt_dual_target_breakeven": False,
        "bt_breakeven_buffer_r": 0.0,
        "bt_time_breakeven_enabled": False,
        "bt_time_breakeven_minutes": 15.0,
        "bt_dual_target_risk_cap_enabled": False,
        "bt_dual_target_max_risk_points": 0.0,
        "bt_wait_min": 50,
        "bt_force_exit_h": 15,
        "bt_force_exit_m": 10,
        "bt_stock_qty": 1,
        "bt_option_lots": 1,
        "bt_max_trades": 1,
        "bt_max_daily_loss": 5000,
        "bt_max_capital": 100000,
        "bt_fill_policy": FillPolicy.CONSERVATIVE.value,
        "bt_data_source": "Kite Connect",
        "bt_csv_path": "",
        "bt_from_date": date.today() - timedelta(days=6),
        "bt_to_date": date.today(),
    }
    for key, value in fallback_defaults.items():
        st.session_state.setdefault(key, value)

    st.session_state["_bt_db_loaded"] = True


def save_form_state(values: dict[str, object]) -> None:
    _db.save_setting(_SETTINGS_KEY, values)
    st.session_state["_bt_saved"] = values


def form_state_values(
    *,
    strategy_key: str,
    asset_type: str,
    symbol: str,
    exchange: str,
    timeframe: str,
    opt_underlying: str,
    opt_expiry: date,
    opt_strike: int | float,
    opt_type: str,
    fast_ema: int,
    slow_ema: int,
    rr: float,
    max_stop_loss_points: float = 0.0,
    dual_target: bool = False,
    dual_target_t1_r: float = 0.0,
    dual_target_breakeven: bool = False,
    breakeven_buffer_r: float = 0.0,
    time_breakeven_enabled: bool = False,
    time_breakeven_minutes: float = 15.0,
    dual_target_risk_cap_enabled: bool = False,
    dual_target_max_risk_points: float = 0.0,
    from_date: date,
    to_date: date,
    wait_min: int,
    force_exit_h: int,
    force_exit_m: int,
    qty: int,
    effective_qty: int,
    max_trades: int,
    max_daily_loss: float,
    max_capital: float,
    fill_policy: str,
    data_source: str,
    csv_path: str | None,
) -> dict[str, object]:
    return {
        "strategy_key": _valid_strategy_key(strategy_key),
        "asset_type": asset_type,
        "symbol": symbol,
        "exchange": exchange,
        "timeframe": timeframe,
        "opt_underlying": opt_underlying,
        "opt_expiry": str(opt_expiry),
        "opt_strike": int(opt_strike) if opt_strike else 0,
        "opt_type": opt_type,
        "fast_ema": int(fast_ema),
        "slow_ema": int(slow_ema),
        "rr": float(rr),
        "max_stop_loss_points": float(max_stop_loss_points),
        "dual_target": bool(dual_target),
        "dual_target_t1_r": float(dual_target_t1_r),
        "dual_target_breakeven": bool(dual_target_breakeven),
        "breakeven_buffer_r": float(breakeven_buffer_r),
        "time_breakeven_enabled": bool(time_breakeven_enabled),
        "time_breakeven_minutes": float(time_breakeven_minutes),
        "dual_target_risk_cap_enabled": bool(dual_target_risk_cap_enabled),
        "dual_target_max_risk_points": float(dual_target_max_risk_points),
        "from_date": str(from_date),
        "to_date": str(to_date),
        "wait_min": int(wait_min),
        "force_exit_h": int(force_exit_h),
        "force_exit_m": int(force_exit_m),
        "qty": int(qty),
        "stock_qty": int(st.session_state.get("bt_stock_qty", qty if asset_type == "Stock / Index" else 1) or 1),
        "option_lots": int(st.session_state.get("bt_option_lots", qty if asset_type == "Option" else 1) or 1),
        "effective_qty": int(effective_qty),
        "max_trades": int(max_trades),
        "max_daily_loss": float(max_daily_loss),
        "max_capital": float(max_capital),
        "fill_policy": fill_policy,
        "data_source": data_source,
        "csv_path": csv_path or "",
    }


def persist_current_session_state() -> None:
    asset_type = st.session_state.get("bt_asset_type", "Stock / Index")
    opt_underlying = st.session_state.get("bt_opt_underlying", "NIFTY")
    opt_strike = st.session_state.get("bt_opt_strike", 0) or 0
    opt_type = st.session_state.get("bt_opt_type", "CE")
    symbol = (
        f"{opt_underlying} {int(opt_strike)} {opt_type}"
        if asset_type == "Option" and opt_strike
        else st.session_state.get("bt_symbol", "NIFTY")
    )
    exchange = "NFO" if asset_type == "Option" else st.session_state.get("bt_exchange", "NSE")
    qty = int(st.session_state.get("bt_option_lots" if asset_type == "Option" else "bt_stock_qty", 1) or 1)
    values = {
        "strategy_key": _valid_strategy_key(st.session_state.get("bt_strategy_key")),
        "asset_type": asset_type,
        "symbol": symbol,
        "exchange": exchange,
        "timeframe": st.session_state.get("bt_timeframe", "5minute"),
        "opt_underlying": opt_underlying,
        "opt_expiry": str(st.session_state.get("bt_opt_expiry", next_thursday())),
        "opt_strike": int(opt_strike),
        "opt_type": opt_type,
        "fast_ema": int(st.session_state.get("bt_fast_ema", 20) or 20),
        "slow_ema": int(st.session_state.get("bt_slow_ema", 50) or 50),
        "rr": float(st.session_state.get("bt_rr", 4.0) or 4.0),
        "max_stop_loss_points": float(st.session_state.get("bt_max_stop_loss_points", 0.0) or 0.0),
        "dual_target": bool(st.session_state.get("bt_dual_target", False)),
        "dual_target_t1_r": float(st.session_state.get("bt_dual_target_t1_r", 2.0) or 2.0),
        "dual_target_breakeven": bool(st.session_state.get("bt_dual_target_breakeven", False)),
        "breakeven_buffer_r": float(st.session_state.get("bt_breakeven_buffer_r", 0.0) or 0.0),
        "time_breakeven_enabled": bool(st.session_state.get("bt_time_breakeven_enabled", False)),
        "time_breakeven_minutes": float(st.session_state.get("bt_time_breakeven_minutes", 15.0) or 15.0),
        "dual_target_risk_cap_enabled": bool(st.session_state.get("bt_dual_target_risk_cap_enabled", False)),
        "dual_target_max_risk_points": float(st.session_state.get("bt_dual_target_max_risk_points", 0.0) or 0.0),
        "from_date": str(st.session_state.get("bt_from_date", date.today() - timedelta(days=6))),
        "to_date": str(st.session_state.get("bt_to_date", date.today())),
        "wait_min": int(st.session_state.get("bt_wait_min", 50) or 50),
        "force_exit_h": int(st.session_state.get("bt_force_exit_h", 15) or 15),
        "force_exit_m": int(st.session_state.get("bt_force_exit_m", 10) or 10),
        "qty": qty,
        "stock_qty": int(st.session_state.get("bt_stock_qty", 1) or 1),
        "option_lots": int(st.session_state.get("bt_option_lots", 1) or 1),
        "effective_qty": int(st.session_state.get("bt_effective_qty", qty) or qty),
        "max_trades": int(st.session_state.get("bt_max_trades", 1) or 1),
        "max_daily_loss": float(st.session_state.get("bt_max_daily_loss", 5000) or 5000),
        "max_capital": float(st.session_state.get("bt_max_capital", 100000) or 100000),
        "fill_policy": st.session_state.get("bt_fill_policy", FillPolicy.CONSERVATIVE.value),
        "data_source": st.session_state.get("bt_data_source", "Kite Connect"),
        "csv_path": st.session_state.get("bt_csv_path", ""),
    }
    save_form_state(values)
