"""
Live / Paper Trading Monitor page.
LIVE mode has multiple safety gates — all must pass before any order is placed.
"""
from __future__ import annotations

import os
import json
import signal
import shutil
import subprocess
import sys
from datetime import date
from html import escape
from pathlib import Path
from typing import Any
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

import streamlit as st
import pandas as pd

from src.core.enums import TradingMode
from src.core.logger import get_logger
from src.engine.live_candles import reconcile_interval_seconds
from src.engine.live_session import (
    LiveWorkerState,
    is_process_running,
    load_worker_state,
    mark_worker_stopped,
    save_worker_state,
    stale_state_as_stopped,
)
from src.indicators.daily_reset_ema import add_daily_reset_emas
from src.ui.backtest.data import resolve_nfo_token, resolve_nfo_tradingsymbol
from src.ui.components.charts import build_candlestick_chart, render_lightweight_chart
from src.ui.live.models import LiveExecutionFormValues, LiveMonitorFormValues
from src.ui.live.sidebar import render_sidebar

_REPO_ROOT = Path(__file__).resolve().parents[3]
logger = get_logger(__name__)

_LIVE_WARNING = "LIVE can place real Kite orders. Confirm Paper results, quantity, risk limits, margin, and stops before starting the worker."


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


def _run_live_mock(values: LiveMonitorFormValues, scenario: str, audit_dir: str) -> dict[str, Any]:
    script_path = _REPO_ROOT / "scripts" / "run_live_mock.py"
    common = values.common
    execution = values.execution
    command = [
        sys.executable,
        str(script_path),
        "--scenario",
        scenario,
        "--symbol",
        _mock_symbol(values),
        "--token",
        str(_mock_instrument_token(values)),
        "--bandwidth",
        str(execution.entry_bandwidth_points),
        "--qty",
        str(common.effective_qty),
        "--entry-wait-timeout",
        str(execution.entry_wait_timeout_seconds),
        "--entry-order-timeout",
        str(execution.entry_order_timeout_seconds),
        "--exit-timeout",
        str(execution.exit_timeout_seconds),
        "--watchdog-ms",
        str(100),
        "--order-checks-per-second",
        str(execution.order_checks_per_second),
        "--tick-buffer",
        str(execution.tick_buffer_points),
        "--max-tick-age",
        str(execution.max_tick_age_seconds),
        "--exit-retry-delay",
        str(execution.exit_retry_delay_seconds),
        "--audit-dir",
        audit_dir,
    ]
    result = subprocess.run(
        command,
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    return {
        "ok": result.returncode == 0,
        "returncode": result.returncode,
        "stdout": result.stdout.strip(),
        "stderr": result.stderr.strip(),
        "command": " ".join(command),
    }


def _mock_instrument_token(values: LiveMonitorFormValues) -> int:
    common = values.common
    if common.asset_type == "Option" and common.opt_type in {"CE", "PE"}:
        token = resolve_nfo_token(
            common.opt_underlying,
            common.opt_expiry,
            float(common.opt_strike),
            common.opt_type,
        )
        return int(token or 12345)
    return 0


def _mock_symbol(values: LiveMonitorFormValues) -> str:
    common = values.common
    if common.asset_type == "Option" and common.opt_type in {"CE", "PE"}:
        symbol = resolve_nfo_tradingsymbol(
            common.opt_underlying,
            common.opt_expiry,
            float(common.opt_strike),
            common.opt_type,
        )
        return symbol or common.symbol
    return common.symbol


def _latest_audit_day(audit_dir: str) -> Path | None:
    base = (_REPO_ROOT / audit_dir).resolve() if not Path(audit_dir).is_absolute() else Path(audit_dir)
    if not base.exists():
        return None
    day_dirs = sorted([path for path in base.iterdir() if path.is_dir()], reverse=True)
    return day_dirs[0] if day_dirs else None


def _json_default(value: Any) -> str:
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if hasattr(value, "value"):
        return str(value.value)
    return str(value)


def _worker_root(session_id: str) -> Path:
    return _REPO_ROOT / "data" / "live_sessions" / date.today().isoformat() / session_id


def _worker_config_snapshot(values: LiveMonitorFormValues) -> dict[str, Any]:
    common = values.common
    execution = values.execution
    chart = values.chart
    return {
        "mode": values.mode.value,
        "common": {
            "strategy_key": common.strategy_key,
            "asset_type": common.asset_type,
            "symbol": common.symbol,
            "exchange": common.exchange,
            "timeframe": common.timeframe,
            "opt_underlying": common.opt_underlying,
            "opt_expiry": common.opt_expiry,
            "opt_strike": common.opt_strike,
            "opt_type": common.opt_type,
            "fast_ema": common.fast_ema,
            "slow_ema": common.slow_ema,
            "rr": common.rr,
            "from_date": common.from_date,
            "to_date": common.to_date,
            "wait_min": common.wait_min,
            "force_exit_h": common.force_exit_h,
            "force_exit_m": common.force_exit_m,
            "qty": common.qty,
            "effective_qty": common.effective_qty,
            "max_trades": common.max_trades,
            "max_daily_loss": common.max_daily_loss,
            "max_capital": common.max_capital,
            "fill_policy": common.fill_policy,
            "data_source": common.data_source,
            "csv_path": common.csv_path,
        },
        "execution": {
            "entry_bandwidth_points": execution.entry_bandwidth_points,
            "max_entry_slippage_risk_fraction": execution.max_entry_slippage_risk_fraction,
            "entry_wait_timeout_seconds": execution.entry_wait_timeout_seconds,
            "order_checks_per_second": execution.order_checks_per_second,
            "entry_order_timeout_seconds": execution.entry_order_timeout_seconds,
            "exit_timeout_seconds": execution.exit_timeout_seconds,
            "exit_retry_delay_seconds": execution.exit_retry_delay_seconds,
            "tick_buffer_points": execution.tick_buffer_points,
            "max_tick_age_seconds": execution.max_tick_age_seconds,
            "socket_reconcile_settle_seconds": chart.socket_reconcile_settle_seconds,
            "execute_instant": chart.execute_instant,
            "candle_lookback_days": chart.previous_days,
            "audit_log_dir": execution.audit_log_dir,
            "place_target_order": execution.place_target_order,
            "place_protective_stop": execution.place_protective_stop,
            "use_stop_market": execution.use_stop_market,
        },
    }


def _load_effective_worker_state() -> LiveWorkerState | None:
    state = load_worker_state()
    if state is None or state.status in {"STOPPED", "ERROR"}:
        return state
    if not is_process_running(state.pid):
        return stale_state_as_stopped(state)
    return state


def _read_worker_status(state: LiveWorkerState | None) -> dict[str, Any]:
    if state is None or not state.status_path:
        return {}
    path = Path(state.status_path)
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text())
    except Exception:
        return {}


def _with_sleep_prevention(command: list[str]) -> list[str]:
    caffeinate_path = shutil.which("caffeinate") if sys.platform == "darwin" else None
    if not caffeinate_path:
        return command
    return [caffeinate_path, "-dimsu", *command]


def _start_worker(values: LiveMonitorFormValues) -> LiveWorkerState:
    existing = _load_effective_worker_state()
    if existing and existing.status not in {"STOPPED", "ERROR"} and is_process_running(existing.pid):
        logger.info("Worker start requested but existing worker is active session_id={} pid={} status={}", existing.session_id, existing.pid, existing.status)
        return existing

    session_id = uuid4().hex[:12]
    root = _worker_root(session_id)
    root.mkdir(parents=True, exist_ok=True)
    config_path = root / "config.json"
    status_path = root / "status.json"
    log_path = root / "worker.log"
    tick_log_path = root / "ticks.csv"
    config_path.write_text(json.dumps(_worker_config_snapshot(values), indent=2, default=_json_default))

    base_command = [
        sys.executable,
        str(_REPO_ROOT / "scripts" / "run_live_session.py"),
        "--config",
        str(config_path),
        "--session-id",
        session_id,
        "--status-path",
        str(status_path),
        "--tick-log-path",
        str(tick_log_path),
    ]
    command = _with_sleep_prevention(base_command)
    logger.info(
        "Launching live worker session_id={} mode={} config={} status={} tick_log={} log={} command={}",
        session_id,
        values.mode.value,
        config_path,
        status_path,
        tick_log_path,
        log_path,
        " ".join(command),
    )
    with log_path.open("a") as log_handle:
        process = subprocess.Popen(
            command,
            cwd=_REPO_ROOT,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )

    state = LiveWorkerState(
        session_id=session_id,
        pid=process.pid,
        mode=values.mode.value,
        status="STARTING",
        started_at=date.today().isoformat(),
        config_path=str(config_path),
        status_path=str(status_path),
        log_path=str(log_path),
        command=command,
        message="Worker process launched",
    )
    save_worker_state(state)
    logger.info("Live worker process launched session_id={} pid={} log={}", session_id, process.pid, log_path)
    return state


def _stop_worker(state: LiveWorkerState) -> LiveWorkerState:
    if not is_process_running(state.pid):
        logger.info("Stop worker requested but process is already stopped session_id={} pid={}", state.session_id, state.pid)
        return mark_worker_stopped(state, "Worker was already stopped")
    try:
        logger.warning("Sending SIGTERM to worker process group session_id={} pid={}", state.session_id, state.pid)
        os.killpg(state.pid, signal.SIGTERM)
    except Exception:
        try:
            logger.warning("Process-group SIGTERM failed; sending SIGTERM to worker process session_id={} pid={}", state.session_id, state.pid)
            os.kill(state.pid, signal.SIGTERM)
        except ProcessLookupError:
            logger.info("Stop worker requested but process disappeared session_id={} pid={}", state.session_id, state.pid)
            return mark_worker_stopped(state, "Worker was already stopped")
    return mark_worker_stopped(state, "Stop requested from dashboard")


def _read_audit_csv(day_dir: Path, prefix: str) -> tuple[Path | None, pd.DataFrame]:
    files = sorted(day_dir.glob(f"{prefix}_*.csv"))
    if not files:
        return None, pd.DataFrame()
    path = files[-1]
    return path, pd.read_csv(path)


def _active_live_trade_audit_path(audit_dir: str, status: dict[str, Any]) -> Path | None:
    session_id = _clean_audit_value(status.get("session_id"))
    trading_day = pd.Timestamp.now(tz="Asia/Kolkata").date().isoformat()
    base = (_REPO_ROOT / audit_dir).resolve() if not Path(audit_dir).is_absolute() else Path(audit_dir)
    day_dir = base / trading_day
    path = day_dir / f"trade_audit_{trading_day}.csv"
    if path.exists():
        return path
    latest_day = _latest_audit_day(audit_dir)
    if latest_day is None:
        return None
    candidates = sorted(latest_day.glob("trade_audit_*.csv"))
    if not candidates:
        return None
    if not session_id:
        return candidates[-1]
    for candidate in reversed(candidates):
        try:
            sample = pd.read_csv(candidate, usecols=["session_id"])
        except Exception:
            continue
        if session_id in set(sample["session_id"].dropna().astype(str)):
            return candidate
    return candidates[-1]


def _read_live_trade_markers(audit_dir: str, status: dict[str, Any], symbol: str) -> pd.DataFrame:
    path = _active_live_trade_audit_path(audit_dir, status)
    if path is None or not path.exists() or path.stat().st_size == 0:
        return pd.DataFrame()
    try:
        audit_df = pd.read_csv(path)
    except Exception as exc:
        logger.warning("Could not read live trade audit for chart markers path={} error={}", path, exc)
        return pd.DataFrame()
    return _live_trade_audit_to_chart_trades(audit_df, status, symbol)


def _first_numeric(row: pd.Series, columns: list[str]) -> Any:
    for column in columns:
        if column not in row:
            continue
        value = pd.to_numeric(pd.Series([row.get(column)]), errors="coerce").iloc[0]
        if pd.notna(value):
            return float(value)
    return pd.NA


def _first_present_value(row: pd.Series, columns: list[str]) -> Any:
    for column in columns:
        if column not in row:
            continue
        value = row.get(column)
        if value is None:
            continue
        try:
            if pd.isna(value):
                continue
        except TypeError:
            pass
        text = str(value).strip()
        if not text or text.lower() in {"nan", "nat", "none"}:
            continue
        return value
    return pd.NA


_LIVE_CHART_EXIT_EVENTS = {"TARGET_HIT", "STOP_HIT", "FORCE_EXIT", "FORCE_EXIT_SKIPPED"}


def _live_trade_audit_to_chart_trades(audit_df: pd.DataFrame, status: dict[str, Any], symbol: str) -> pd.DataFrame:
    if audit_df.empty or "symbol" not in audit_df.columns:
        return pd.DataFrame()
    session_id = _clean_audit_value(status.get("session_id"))
    filtered = audit_df[audit_df["symbol"].astype(str) == str(symbol)].copy()
    if session_id and "session_id" in filtered.columns:
        filtered = filtered[filtered["session_id"].astype(str) == session_id]
    if filtered.empty:
        return pd.DataFrame()
    filtered["_event_dt"] = pd.to_datetime(filtered.get("event_time"), errors="coerce", utc=True)
    filtered = filtered.sort_values("_event_dt", na_position="last").reset_index(drop=True)

    rows: list[dict[str, Any]] = []
    open_by_id: dict[str, int] = {}
    synthetic_index = 0
    for _, row in filtered.iterrows():
        event_type = _clean_audit_value(row.get("event_type")).upper()
        if event_type != "ENTRY_FILLED":
            continue
        trade_id = _clean_audit_value(row.get("trade_id")) or f"live-{synthetic_index}"
        synthetic_index += 1
        rows.append(
            {
                "trade_id": trade_id,
                "symbol": _clean_audit_value(row.get("symbol")),
                "entry_time": _first_present_value(row, ["candle_time", "signal_time", "event_time"]),
                "entry_price": _first_numeric(row, ["actual_entry_price", "live_buy_price", "strategy_entry"]),
                "stop_loss": _first_numeric(row, ["stop_loss", "setup_low"]),
                "target": _first_numeric(row, ["target_price"]),
                "quantity": _first_numeric(row, ["filled_quantity", "quantity"]),
                "exit_time": pd.NA,
                "exit_price": pd.NA,
                "pnl": 0.0,
            }
        )
        open_by_id[trade_id] = len(rows) - 1

    for _, row in filtered.iterrows():
        event_type = _clean_audit_value(row.get("event_type")).upper()
        if event_type not in _LIVE_CHART_EXIT_EVENTS:
            continue
        trade_id = _clean_audit_value(row.get("trade_id"))
        if not trade_id or trade_id not in open_by_id:
            continue
        row_index = open_by_id[trade_id]
        rows[row_index]["exit_time"] = _first_present_value(row, ["event_time", "candle_time"])
        rows[row_index]["exit_price"] = _first_numeric(row, ["exit_price", "ltp"])
        rows[row_index]["pnl"] = _first_numeric(row, ["pnl"])

    trades_df = pd.DataFrame(rows)
    if trades_df.empty:
        return trades_df
    trades_df["entry_time"] = pd.to_datetime(trades_df["entry_time"], errors="coerce")
    trades_df["exit_time"] = pd.to_datetime(trades_df["exit_time"], errors="coerce")
    for column in ["entry_price", "stop_loss", "target", "quantity", "exit_price", "pnl"]:
        trades_df[column] = pd.to_numeric(trades_df[column], errors="coerce")
    return trades_df.dropna(subset=["entry_time", "entry_price"]).reset_index(drop=True)


def _read_audit_tail(day_dir: Path, prefix: str, rows: int = 10):
    path, df = _read_audit_csv(day_dir, prefix)
    if path is None:
        return None, None
    return path, df.tail(rows)


def _clean_audit_value(value: Any) -> str:
    if value is None:
        return ""
    try:
        if pd.isna(value):
            return ""
    except TypeError:
        pass
    text = str(value)
    return "" if text.lower() in {"nan", "nat", "none"} else text


def _format_audit_time(value: Any) -> str:
    text = _clean_audit_value(value)
    if not text:
        return ""
    timestamp = pd.to_datetime(text, errors="coerce")
    if pd.isna(timestamp):
        return text
    if getattr(timestamp, "tzinfo", None) is not None:
        timestamp = timestamp.tz_convert("Asia/Kolkata")
    return timestamp.strftime("%d %b %H:%M:%S")


def _ensure_audit_columns(df: pd.DataFrame, columns: list[str]) -> pd.DataFrame:
    prepared = df.copy()
    for column in columns:
        if column not in prepared.columns:
            prepared[column] = ""
    return prepared


def _prepare_audit_events(df: pd.DataFrame, required_columns: list[str]) -> pd.DataFrame:
    if df is None or df.empty:
        return pd.DataFrame(columns=required_columns + ["_event_dt"])
    prepared = _ensure_audit_columns(df, required_columns)
    prepared["_event_dt"] = pd.to_datetime(prepared["event_time"], errors="coerce", utc=True)
    return prepared.sort_values("_event_dt", na_position="last").reset_index(drop=True)


def _add_trade_cycles(trade_df: pd.DataFrame) -> pd.DataFrame:
    required = [
        "event_time", "session_id", "mode", "trade_id", "event_type", "reason", "failure_reason",
        "symbol", "instrument_token", "strategy_key", "timeframe", "candle_time", "fast_ema",
        "slow_ema", "pullback_high", "setup_low", "strategy_entry", "entry_bandwidth",
        "entry_cap", "live_buy_price", "actual_entry_price", "stop_loss", "target_price",
        "ltp", "quantity", "filled_quantity", "entry_order_id", "target_order_id",
        "stop_order_id", "exit_order_id", "exit_price", "exit_reason", "pnl",
    ]
    prepared = _prepare_audit_events(trade_df, required)
    if prepared.empty:
        prepared["_cycle_no"] = []
        prepared["_audit_cycle"] = []
        return prepared
    prepared = prepared.sort_values(["session_id", "symbol", "_event_dt"], na_position="last").reset_index(drop=True)
    prepared["_cycle_no"] = 0
    for _, group in prepared.groupby(["session_id", "symbol"], dropna=False, sort=False):
        cycle_no = 0
        for index, row in group.iterrows():
            event_type = _clean_audit_value(row.get("event_type")).upper()
            if event_type in {"SIGNAL", "WARMUP_SIGNAL_SKIPPED"}:
                cycle_no += 1
            prepared.at[index, "_cycle_no"] = cycle_no
    prepared["_audit_cycle"] = (
        prepared["session_id"].astype(str) + "|" + prepared["symbol"].astype(str) + "|" + prepared["_cycle_no"].astype(str)
    )
    return prepared.sort_values("_event_dt", na_position="last").reset_index(drop=True)


def _add_order_cycles(order_df: pd.DataFrame, trade_events: pd.DataFrame) -> pd.DataFrame:
    required = [
        "event_time", "session_id", "mode", "order_role", "order_id", "status", "side",
        "symbol", "exchange", "instrument_token", "strategy_key", "timeframe", "trade_id",
        "signal_time", "candle_time", "fast_ema", "slow_ema", "pullback_high", "setup_low",
        "strategy_entry", "entry_bandwidth", "entry_cap", "live_buy_price", "actual_entry_price",
        "stop_loss", "target_price", "ltp", "entry_order_id", "target_order_id",
        "stop_order_id", "exit_order_id", "exit_reason", "pnl", "order_type", "limit_price",
        "trigger_price", "quantity", "filled_quantity", "pending_quantity", "average_price",
        "status_message", "reason", "failure_reason",
    ]
    prepared = _prepare_audit_events(order_df, required)
    if prepared.empty:
        prepared["_cycle_no"] = []
        prepared["_audit_cycle"] = []
        prepared["_order_group_key"] = []
        return prepared

    cycle_starts = pd.DataFrame()
    if not trade_events.empty:
        cycle_starts = (
            trade_events[trade_events["_cycle_no"].astype(int) > 0]
            .groupby(["session_id", "symbol", "_cycle_no", "_audit_cycle"], dropna=False, as_index=False)["_event_dt"]
            .min()
            .sort_values("_event_dt")
        )

    cycle_numbers: list[int] = []
    cycle_keys: list[str] = []
    for _, row in prepared.iterrows():
        session_id = row.get("session_id")
        symbol = row.get("symbol")
        cycle_no = 0
        cycle_key = f"{session_id}|{symbol}|0"
        candidates = cycle_starts[
            (cycle_starts["session_id"].astype(str) == str(session_id))
            & (cycle_starts["symbol"].astype(str) == str(symbol))
        ] if not cycle_starts.empty else pd.DataFrame()
        if not candidates.empty:
            before = candidates[candidates["_event_dt"] <= row["_event_dt"]]
            chosen = before.iloc[-1] if not before.empty else candidates.iloc[0]
            cycle_no = int(chosen["_cycle_no"])
            cycle_key = str(chosen["_audit_cycle"])
        cycle_numbers.append(cycle_no)
        cycle_keys.append(cycle_key)

    prepared["_cycle_no"] = cycle_numbers
    prepared["_audit_cycle"] = cycle_keys
    prepared["_order_group_key"] = prepared.apply(
        lambda row: "|".join([
            _clean_audit_value(row.get("_audit_cycle")),
            _clean_audit_value(row.get("order_role")),
            _clean_audit_value(row.get("order_id")) or f"row-{row.name}",
        ]),
        axis=1,
    )
    return prepared


def _last_audit_value(df: pd.DataFrame, columns: list[str]) -> str:
    for column in columns:
        if column not in df.columns:
            continue
        for value in reversed(df[column].tolist()):
            clean = _clean_audit_value(value)
            if clean:
                return clean
    return ""


def _first_audit_value(df: pd.DataFrame, columns: list[str]) -> str:
    for column in columns:
        if column not in df.columns:
            continue
        for value in df[column].tolist():
            clean = _clean_audit_value(value)
            if clean:
                return clean
    return ""


def _build_order_audit_summary(
    trade_df: pd.DataFrame,
    order_df: pd.DataFrame,
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    trade_events = _add_trade_cycles(trade_df)
    order_events = _add_order_cycles(order_df, trade_events)
    rows: list[dict[str, Any]] = []
    seen_cycles: set[str] = set()

    for group_key, group in order_events.groupby("_order_group_key", dropna=False, sort=False):
        group = group.sort_values("_event_dt", na_position="last")
        cycle_key = _clean_audit_value(group.iloc[-1].get("_audit_cycle"))
        cycle_trade = trade_events[trade_events["_audit_cycle"] == cycle_key] if not trade_events.empty else pd.DataFrame()
        context = pd.concat([cycle_trade, group], ignore_index=True, sort=False)
        seen_cycles.add(cycle_key)
        rows.append(
            {
                "_audit_cycle": cycle_key,
                "_order_group_key": group_key,
                "last_update": _format_audit_time(group.iloc[-1].get("event_time")),
                "first_seen": _format_audit_time(group.iloc[0].get("event_time")),
                "session_id": _last_audit_value(context, ["session_id"]),
                "mode": _last_audit_value(context, ["mode"]),
                "symbol": _last_audit_value(context, ["symbol"]),
                "order_role": _last_audit_value(group, ["order_role"]),
                "order_id": _last_audit_value(group, ["order_id"]),
                "status": _last_audit_value(group, ["status"]),
                "side": _last_audit_value(group, ["side"]),
                "order_type": _last_audit_value(group, ["order_type"]),
                "quantity": _last_audit_value(group, ["quantity"]),
                "filled_quantity": _last_audit_value(group, ["filled_quantity"]),
                "average_price": _last_audit_value(group, ["average_price", "actual_entry_price"]),
                "signal_time": _format_audit_time(_first_audit_value(context, ["signal_time", "candle_time"])),
                "candle_time": _format_audit_time(_first_audit_value(context, ["candle_time", "signal_time"])),
                "strategy_entry": _last_audit_value(context, ["strategy_entry"]),
                "entry_cap": _last_audit_value(context, ["entry_cap"]),
                "live_buy_price": _last_audit_value(context, ["live_buy_price"]),
                "actual_entry_price": _last_audit_value(context, ["actual_entry_price", "average_price"]),
                "stop_loss": _last_audit_value(context, ["stop_loss"]),
                "target_price": _last_audit_value(context, ["target_price"]),
                "exit_reason": _last_audit_value(context, ["exit_reason"]),
                "pnl": _last_audit_value(context, ["pnl"]),
                "trade_id": _last_audit_value(context, ["trade_id"]),
                "entry_order_id": _last_audit_value(context, ["entry_order_id"]),
                "target_order_id": _last_audit_value(context, ["target_order_id"]),
                "stop_order_id": _last_audit_value(context, ["stop_order_id"]),
                "exit_order_id": _last_audit_value(context, ["exit_order_id"]),
                "reason": _last_audit_value(group, ["reason"]),
                "failure_reason": _last_audit_value(group, ["failure_reason", "status_message"]),
            }
        )

    if not trade_events.empty:
        for cycle_key, group in trade_events.groupby("_audit_cycle", dropna=False, sort=False):
            if _clean_audit_value(cycle_key) in seen_cycles or int(group["_cycle_no"].max()) <= 0:
                continue
            group = group.sort_values("_event_dt", na_position="last")
            rows.append(
                {
                    "_audit_cycle": cycle_key,
                    "_order_group_key": f"{cycle_key}|NO_ORDER",
                    "last_update": _format_audit_time(group.iloc[-1].get("event_time")),
                    "first_seen": _format_audit_time(group.iloc[0].get("event_time")),
                    "session_id": _last_audit_value(group, ["session_id"]),
                    "mode": _last_audit_value(group, ["mode"]),
                    "symbol": _last_audit_value(group, ["symbol"]),
                    "order_role": "NO_ORDER",
                    "order_id": "",
                    "status": _last_audit_value(group, ["event_type"]),
                    "side": "",
                    "order_type": "",
                    "quantity": _last_audit_value(group, ["quantity"]),
                    "filled_quantity": _last_audit_value(group, ["filled_quantity"]),
                    "average_price": _last_audit_value(group, ["actual_entry_price"]),
                    "signal_time": _format_audit_time(_first_audit_value(group, ["candle_time"])),
                    "candle_time": _format_audit_time(_first_audit_value(group, ["candle_time"])),
                    "strategy_entry": _last_audit_value(group, ["strategy_entry"]),
                    "entry_cap": _last_audit_value(group, ["entry_cap"]),
                    "live_buy_price": _last_audit_value(group, ["live_buy_price"]),
                    "actual_entry_price": _last_audit_value(group, ["actual_entry_price"]),
                    "stop_loss": _last_audit_value(group, ["stop_loss"]),
                    "target_price": _last_audit_value(group, ["target_price"]),
                    "exit_reason": _last_audit_value(group, ["exit_reason"]),
                    "pnl": _last_audit_value(group, ["pnl"]),
                    "trade_id": _last_audit_value(group, ["trade_id"]),
                    "entry_order_id": _last_audit_value(group, ["entry_order_id"]),
                    "target_order_id": _last_audit_value(group, ["target_order_id"]),
                    "stop_order_id": _last_audit_value(group, ["stop_order_id"]),
                    "exit_order_id": _last_audit_value(group, ["exit_order_id"]),
                    "reason": _last_audit_value(group, ["reason"]),
                    "failure_reason": _last_audit_value(group, ["failure_reason"]),
                }
            )

    summary = pd.DataFrame(rows)
    if not summary.empty:
        summary = summary.sort_values("last_update", ascending=False).reset_index(drop=True)
    return summary, trade_events, order_events


def _prepare_failure_audit(failure_df: pd.DataFrame) -> pd.DataFrame:
    return _prepare_audit_events(
        failure_df,
        ["event_time", "session_id", "mode", "component", "severity", "reason", "exception_type", "message", "recovery_action"],
    )


def _build_selected_order_timeline(
    selected: pd.Series,
    trade_events: pd.DataFrame,
    order_events: pd.DataFrame,
    failure_events: pd.DataFrame,
) -> pd.DataFrame:
    cycle_key = _clean_audit_value(selected.get("_audit_cycle"))
    session_id = _clean_audit_value(selected.get("session_id"))
    symbol = _clean_audit_value(selected.get("symbol"))
    rows: list[dict[str, Any]] = []

    trade_scope = trade_events[trade_events["_audit_cycle"] == cycle_key] if not trade_events.empty else pd.DataFrame()
    order_scope = order_events[order_events["_audit_cycle"] == cycle_key] if not order_events.empty else pd.DataFrame()

    for _, row in trade_scope.iterrows():
        rows.append(
            {
                "_event_dt": row.get("_event_dt"),
                "time": _format_audit_time(row.get("event_time")),
                "source": "Trade",
                "symbol": _clean_audit_value(row.get("symbol")),
                "step": _clean_audit_value(row.get("event_type")),
                "status": _clean_audit_value(row.get("exit_reason")) or _clean_audit_value(row.get("event_type")),
                "order_id": _last_audit_value(pd.DataFrame([row]), ["exit_order_id", "entry_order_id", "target_order_id", "stop_order_id"]),
                "role": "",
                "price": _last_audit_value(pd.DataFrame([row]), ["actual_entry_price", "strategy_entry", "exit_price", "ltp"]),
                "ltp": _clean_audit_value(row.get("ltp")),
                "reason": _clean_audit_value(row.get("reason")),
                "failure_reason": _clean_audit_value(row.get("failure_reason")),
            }
        )

    for _, row in order_scope.iterrows():
        rows.append(
            {
                "_event_dt": row.get("_event_dt"),
                "time": _format_audit_time(row.get("event_time")),
                "source": "Order",
                "symbol": _clean_audit_value(row.get("symbol")),
                "step": _clean_audit_value(row.get("order_role")),
                "status": _clean_audit_value(row.get("status")),
                "order_id": _clean_audit_value(row.get("order_id")),
                "role": _clean_audit_value(row.get("side")),
                "price": _last_audit_value(pd.DataFrame([row]), ["average_price", "limit_price", "trigger_price"]),
                "ltp": _clean_audit_value(row.get("ltp")),
                "reason": _clean_audit_value(row.get("reason")),
                "failure_reason": _last_audit_value(pd.DataFrame([row]), ["failure_reason", "status_message"]),
            }
        )

    failure_scope = failure_events[failure_events["session_id"].astype(str) == session_id] if not failure_events.empty else pd.DataFrame()
    if rows and not failure_scope.empty:
        event_times = [row["_event_dt"] for row in rows if pd.notna(row["_event_dt"])]
        if event_times:
            start_time = min(event_times)
            end_time = max(event_times)
            failure_scope = failure_scope[(failure_scope["_event_dt"] >= start_time) & (failure_scope["_event_dt"] <= end_time)]
    for _, row in failure_scope.iterrows():
        rows.append(
            {
                "_event_dt": row.get("_event_dt"),
                "time": _format_audit_time(row.get("event_time")),
                "source": "Failure",
                "symbol": symbol,
                "step": _clean_audit_value(row.get("component")),
                "status": _clean_audit_value(row.get("severity")),
                "order_id": "",
                "role": "",
                "price": "",
                "ltp": "",
                "reason": _clean_audit_value(row.get("reason")),
                "failure_reason": _clean_audit_value(row.get("message")),
            }
        )

    timeline = pd.DataFrame(rows)
    if timeline.empty:
        return timeline
    return timeline.sort_values("_event_dt", na_position="last").drop(columns=["_event_dt"]).reset_index(drop=True)


def _render_detail_panel(title: str, fields: dict[str, Any]) -> None:
    st.markdown(f"**{title}**")
    st.dataframe(
        pd.DataFrame([{"Field": key, "Value": _clean_audit_value(value)} for key, value in fields.items()]),
        hide_index=True,
        width="stretch",
    )


def _active_candle_path(state: LiveWorkerState | None, status: dict[str, Any]) -> Path | None:
    raw_path = status.get("candle_path")
    if raw_path:
        return Path(str(raw_path))
    if state and state.status_path:
        return Path(state.status_path).with_name("candles.csv")
    return None


def _read_live_candle_snapshot(path: Path) -> pd.DataFrame:
    if not path.exists() or path.stat().st_size == 0:
        return pd.DataFrame()
    df = pd.read_csv(path)
    required = {"timestamp", "open", "high", "low", "close", "volume", "symbol"}
    if df.empty or not required.issubset(df.columns):
        return pd.DataFrame()
    df = df.copy()
    df["timestamp"] = pd.to_datetime(df["timestamp"], errors="coerce")
    for column in ["open", "high", "low", "close", "volume"]:
        df[column] = pd.to_numeric(df[column], errors="coerce")
    df = df.dropna(subset=["timestamp", "open", "high", "low", "close"])
    return df.sort_values(["symbol", "timestamp"]).reset_index(drop=True)


def _format_chart_timestamp(value: Any) -> str:
    if value in (None, ""):
        return "Waiting"
    try:
        timestamp = pd.Timestamp(value)
        if pd.isna(timestamp):
            return "Waiting"
        if timestamp.tzinfo is None:
            timestamp = timestamp.tz_localize("Asia/Kolkata")
        else:
            timestamp = timestamp.tz_convert("Asia/Kolkata")
        return timestamp.strftime("%d %b %H:%M:%S")
    except Exception:
        return str(value)


def _filter_recent_chart_candles(
    df: pd.DataFrame,
    previous_days: int,
    now: pd.Timestamp | None = None,
) -> pd.DataFrame:
    timestamps = pd.to_datetime(df["timestamp"], errors="coerce")
    if getattr(timestamps.dt, "tz", None) is None:
        ist_timestamps = timestamps.dt.tz_localize("Asia/Kolkata")
    else:
        ist_timestamps = timestamps.dt.tz_convert("Asia/Kolkata")
    current_time = now or pd.Timestamp.now(tz="Asia/Kolkata")
    if current_time.tzinfo is None:
        current_time = current_time.tz_localize("Asia/Kolkata")
    else:
        current_time = current_time.tz_convert("Asia/Kolkata")
    start_date = (current_time - pd.Timedelta(days=max(0, previous_days))).date()
    end_date = current_time.date()
    dates = ist_timestamps.dt.date
    return df.loc[(dates >= start_date) & (dates <= end_date)].copy()


def _chart_window_label(previous_days: int) -> str:
    if previous_days <= 0:
        return "today"
    day_label = "day" if previous_days == 1 else "days"
    return f"today + last {previous_days} {day_label}"


def _chart_refresh_boundary_seconds(refresh_seconds: int) -> tuple[int, ...]:
    if refresh_seconds <= 0:
        return (59,)
    boundaries = {second for second in range(refresh_seconds, 60, refresh_seconds)}
    boundaries.add(59)
    return tuple(sorted(boundaries))


def _current_chart_refresh_slot(refresh_seconds: int, now: pd.Timestamp | None = None) -> str:
    current_time = now or pd.Timestamp.now(tz="Asia/Kolkata")
    if current_time.tzinfo is None:
        current_time = current_time.tz_localize("Asia/Kolkata")
    else:
        current_time = current_time.tz_convert("Asia/Kolkata")
    second = current_time.second
    boundaries = _chart_refresh_boundary_seconds(refresh_seconds)
    slot_second = max((boundary for boundary in boundaries if second >= boundary), default=-1)
    slot_minute = current_time.floor("min")
    if slot_second < 0:
        slot_minute = slot_minute - pd.Timedelta(minutes=1)
        slot_second = boundaries[-1]
    return f"{slot_minute.strftime('%Y-%m-%dT%H:%M')}:{slot_second:02d}"


def _chart_refresh_due_slot(refresh_seconds: int, now: pd.Timestamp | None = None) -> str | None:
    current_time = now or pd.Timestamp.now(tz="Asia/Kolkata")
    if current_time.tzinfo is None:
        current_time = current_time.tz_localize("Asia/Kolkata")
    else:
        current_time = current_time.tz_convert("Asia/Kolkata")
    second = current_time.second
    boundaries = _chart_refresh_boundary_seconds(refresh_seconds)
    grace_seconds = 5
    for boundary in boundaries:
        if boundary == 59:
            continue
        if boundary <= second <= min(58, boundary + grace_seconds):
            return f"{current_time.strftime('%Y-%m-%dT%H:%M')}:{boundary:02d}"
    if 59 in boundaries and second == 59:
        return f"{current_time.strftime('%Y-%m-%dT%H:%M')}:59"
    if 59 in boundaries and second <= grace_seconds:
        return f"{current_time.strftime('%Y-%m-%dT%H:%M')}:00"
    return None


def _seconds_until_next_chart_refresh(refresh_seconds: int, now: pd.Timestamp | None = None) -> tuple[int, int]:
    current_time = now or pd.Timestamp.now(tz="Asia/Kolkata")
    if current_time.tzinfo is None:
        current_time = current_time.tz_localize("Asia/Kolkata")
    else:
        current_time = current_time.tz_convert("Asia/Kolkata")
    boundaries = _chart_refresh_boundary_seconds(refresh_seconds)
    if 59 in boundaries and current_time.second >= 59:
        return 60 - current_time.second, 0
    for boundary in boundaries:
        if current_time.second < boundary:
            return boundary - current_time.second, boundary
    return 60 - current_time.second + boundaries[0], boundaries[0]


def _load_live_chart_snapshot(values: LiveMonitorFormValues) -> dict[str, Any]:
    state = _load_effective_worker_state()
    status = _read_worker_status(state)
    chart_timeframe = str(status.get("candle_timeframe") or values.common.timeframe)
    status_reconcile_seconds = status.get("reconcile_interval_seconds") if status.get("candle_timeframe") else None
    worker_reconcile_seconds = int(
        float(status_reconcile_seconds or reconcile_interval_seconds(values.common.timeframe))
    )
    candle_path = _active_candle_path(state, status)
    df = pd.DataFrame()
    if candle_path is not None and candle_path.exists():
        df = _read_live_candle_snapshot(candle_path)
    return {
        "settings_key": (
            values.mode.value,
            values.common.symbol,
            values.common.timeframe,
            values.chart.previous_days,
            values.chart.socket_reconcile_settle_seconds,
        ),
        "state": state,
        "status": status,
        "chart_timeframe": chart_timeframe,
        "worker_reconcile_seconds": worker_reconcile_seconds,
        "view_refresh_seconds": int(values.chart.refresh_seconds),
        "candle_path": candle_path,
        "df": df,
        "loaded_at": pd.Timestamp.now(tz="Asia/Kolkata"),
    }


def _live_chart_snapshot(values: LiveMonitorFormValues, reload_snapshot: bool) -> dict[str, Any]:
    cache_key = "_live_chart_snapshot"
    cached = st.session_state.get(cache_key)
    expected_settings = (
        values.mode.value,
        values.common.symbol,
        values.common.timeframe,
        values.chart.previous_days,
        values.chart.socket_reconcile_settle_seconds,
    )
    cache_missing = not isinstance(cached, dict)
    settings_changed = not cache_missing and cached.get("settings_key") != expected_settings
    waiting_for_candles = not cache_missing and (cached.get("candle_path") is None or cached.get("df", pd.DataFrame()).empty)
    if reload_snapshot or cache_missing or settings_changed or waiting_for_candles:
        cached = _load_live_chart_snapshot(values)
        st.session_state[cache_key] = cached
    return cached


def _render_chart_status_indicator(
    status: dict[str, Any],
    timeframe: str,
    worker_reconcile_seconds: int,
    view_refresh_seconds: int,
    data_from_value: Any = None,
    data_to_value: Any = None,
) -> None:
    data_from = _format_chart_timestamp(data_from_value or status.get("first_candle_at"))
    data_to = _format_chart_timestamp(data_to_value or status.get("last_candle_at"))
    source = str(status.get("candle_source") or "Waiting")
    worker_refreshed = _format_chart_timestamp(
        status.get("last_socket_candle_at") or status.get("last_reconcile_at")
    )
    view_refreshed = pd.Timestamp.now(tz="Asia/Kolkata").strftime("%d %b %H:%M:%S")
    st.html(
        f"""
        <div style="display:flex;gap:.75rem;flex-wrap:wrap;align-items:center;margin:.35rem 0 .7rem 0;">
            <span style="border-left:3px solid #0f9d58;background:#f5fbf7;padding:.45rem .7rem;border-radius:6px;">
                <strong>View refreshed</strong> {escape(view_refreshed)}
            </span>
            <span style="border-left:3px solid #1565c0;background:#f5f8ff;padding:.45rem .7rem;border-radius:6px;">
                <strong>Data period</strong> {escape(data_from)} to {escape(data_to)}
            </span>
            <span style="border-left:3px solid #ef6c00;background:#fff8f1;padding:.45rem .7rem;border-radius:6px;">
                <strong>Worker update</strong> {escape(worker_refreshed)} | {escape(source)} | {escape(timeframe)} / {worker_reconcile_seconds}s
            </span>
            <span style="border-left:3px solid #7b1fa2;background:#fbf6ff;padding:.45rem .7rem;border-radius:6px;">
                <strong>View check</strong> {view_refresh_seconds}s
            </span>
        </div>
        """
    )


def _render_chart_refresh_indicator(
    chart_df: pd.DataFrame,
    status: dict[str, Any],
    timeframe: str,
    worker_reconcile_seconds: int,
    view_refresh_seconds: int,
) -> None:
    _render_chart_status_indicator(
        status,
        timeframe,
        worker_reconcile_seconds,
        view_refresh_seconds,
        data_from_value=chart_df["timestamp"].min(),
        data_to_value=chart_df["timestamp"].max(),
    )


def _instrument_label(values: LiveMonitorFormValues) -> str:
    common = values.common
    if common.asset_type == "Option":
        return f"{common.opt_underlying} {int(common.opt_strike)} {common.opt_type}"
    return f"{common.exchange}:{common.symbol}"


def _instrument_detail(values: LiveMonitorFormValues) -> str:
    common = values.common
    if common.asset_type == "Option":
        return f"Expiry {common.opt_expiry.strftime('%d %b %Y')} | {common.timeframe}"
    return f"{common.asset_type} | {common.timeframe}"


def _mode_detail(values: LiveMonitorFormValues, live_gate_env: bool) -> str:
    if values.mode == TradingMode.BACKTEST:
        return "Historical validation only"
    if values.mode == TradingMode.PAPER:
        return "No exchange orders"
    return "Gate open" if live_gate_env else "Env gate closed"


def _protection_label(execution: LiveExecutionFormValues) -> str:
    target = "Target ON" if execution.place_target_order else "Target OFF"
    stop = "SL-M ON" if execution.place_protective_stop and execution.use_stop_market else "Stop ON" if execution.place_protective_stop else "Stop OFF"
    return f"{target} | {stop}"


def _uses_both_option_streams(values: LiveMonitorFormValues) -> bool:
    return values.common.asset_type == "Option" and values.common.opt_type == "BOTH"


def _render_setup_summary(values: LiveMonitorFormValues, kite_connected: bool, live_gate_env: bool) -> None:
    common = values.common
    execution = values.execution
    cards = [
        ("Mode", values.mode.value, _mode_detail(values, live_gate_env), "#ff0000"),
        ("Instrument", _instrument_label(values), _instrument_detail(values), "#1565c0"),
        ("Strategy", common.strategy_key.replace("_", " ").title(), f"EMA {common.fast_ema}/{common.slow_ema} | RR {common.rr:g}", "#7b1fa2"),
        ("Quantity", f"{common.effective_qty:,}", f"Max trades {common.max_trades} | Daily loss Rs {common.max_daily_loss:,.0f}", "#0f9d58"),
        ("Entry Guard", f"+{execution.entry_bandwidth_points:g} pts", f"Wait {execution.entry_wait_timeout_seconds:g}s | Cushion {execution.tick_buffer_points:g} pts", "#ef6c00"),
        ("Connection", "Kite OK" if kite_connected else "Kite Offline", f"Audit: {execution.audit_log_dir}", "#0f9d58" if kite_connected else "#d32f2f"),
    ]
    card_html = "".join(
        f"""
        <div class="compact-metric-card" style="--accent:{accent}">
            <div class="compact-metric-label">{escape(label)}</div>
            <div class="compact-metric-value">{escape(value)}</div>
            <div class="compact-metric-help">{escape(detail)}</div>
        </div>
        """
        for label, value, detail, accent in cards
    )
    st.html(f"<div class='compact-metric-grid'>{card_html}</div>")


def _runbook_steps(values: LiveMonitorFormValues, kite_connected: bool, live_gate_env: bool) -> list[tuple[str, str, str]]:
    common = values.common
    contract_step = "Select CE, PE, or BOTH" if common.asset_type == "Option" else "Select symbol and quantity"
    stream_detail = (
        "BOTH subscribes to CE and PE; signals and orders stay side-specific."
        if _uses_both_option_streams(values)
        else f"{contract_step} is set"
    )
    if values.mode == TradingMode.BACKTEST:
        return [
            ("Set the strategy", f"{contract_step}, EMA, RR, risk, and date range", "ok"),
            ("Run Backtest page", "Review trades, drawdown, and exits", "wait"),
            ("Switch to Paper", "Use Paper after the historical result looks acceptable", "wait"),
        ]
    if values.mode == TradingMode.PAPER:
        return [
            ("Check stream", stream_detail, "ok"),
            ("Connect Kite", "Connected" if kite_connected else "Refresh Kite Auth token", "ok" if kite_connected else "warn"),
            ("Start Paper Worker", "Real ticks and closed candles; fake orders only", "wait"),
            ("Review logs", "Check trade, order, candle, and failure audit CSVs", "wait"),
        ]
    return [
        ("Check Paper first", "Review at least one clean Paper run and audit trail", "warn"),
        ("Open gates", "Kite connected and ENABLE_LIVE_TRADING=true" if kite_connected and live_gate_env else "Kite + env gate required", "ok" if kite_connected and live_gate_env else "warn"),
        ("Confirm risk", "Quantity, daily loss, stop, target, and margin", "wait"),
        ("Start Live Worker", "Separate KiteTicker worker; monitor status and audit logs", "wait"),
    ]


def _render_runbook(values: LiveMonitorFormValues, kite_connected: bool, live_gate_env: bool) -> None:
    st.markdown("##### \uf0ae Today's Run Path")
    status_styles = {
        "ok": ("\uf058", "#0f9d58"),
        "warn": ("\uf071", "#ef6c00"),
        "wait": ("\uf017", "#1565c0"),
        "blocked": ("\uf05e", "#d32f2f"),
    }
    rows = []
    for idx, (title, detail, status) in enumerate(_runbook_steps(values, kite_connected, live_gate_env), start=1):
        icon, accent = status_styles[status]
        rows.append(
            f"""
            <div class="compact-rule-item" style="--accent:{accent}">
                <i class="fa-solid">{icon}</i>
                <div><strong>{idx}. {escape(title)}</strong><br>{escape(detail)}</div>
            </div>
            """
        )
    st.html(f"<div class='compact-rule-list'>{''.join(rows)}</div>")


def _render_launch_controls(values: LiveMonitorFormValues, kite_connected: bool, live_gate_env: bool) -> None:
    st.markdown("##### \uf04b Execution Launch")
    if values.mode == TradingMode.PAPER:
        start_label = "Start Paper Worker"
    elif values.mode == TradingMode.LIVE:
        start_label = "Start Live WebSocket Worker"
    else:
        start_label = "Start WebSocket Worker"
    state = _load_effective_worker_state()
    status = _read_worker_status(state)
    worker_running = bool(state and state.status not in {"STOPPED", "ERROR"} and is_process_running(state.pid))

    live_confirmed = True
    if values.mode == TradingMode.LIVE:
        live_confirmed = st.checkbox(
            "I confirm this LIVE WebSocket worker should use today's Kite session",
            value=False,
            key="live_worker_confirm",
            help="Orders are still protected by the live execution gates; this confirmation is for starting the live market-data worker.",
        )

    disabled_reasons: list[str] = []
    if values.mode == TradingMode.BACKTEST:
        disabled_reasons.append("Backtest mode does not start a WebSocket worker")
    if values.mode in {TradingMode.PAPER, TradingMode.LIVE} and not kite_connected:
        disabled_reasons.append("Kite credentials are missing or expired")
    if values.mode == TradingMode.LIVE and not live_gate_env:
        disabled_reasons.append("ENABLE_LIVE_TRADING=true is required before LIVE worker start")
    if values.mode == TradingMode.LIVE and not live_confirmed:
        disabled_reasons.append("Confirm the LIVE WebSocket checkbox")
    if worker_running:
        disabled_reasons.append("A worker is already running")

    start_disabled = bool(disabled_reasons)
    stop_disabled = not worker_running or state is None
    help_text = "; ".join(disabled_reasons) if disabled_reasons else "Starts a separate KiteTicker worker process."

    col_start, col_stop = st.columns(2)
    if col_start.button(start_label, disabled=start_disabled, use_container_width=True, help=help_text):
        try:
            _start_worker(values)
            st.success("Worker launch requested.")
            st.rerun()
        except Exception as exc:
            st.error(f"Could not start worker: {exc}")
    if col_stop.button("Stop Worker", disabled=stop_disabled, use_container_width=True, help="Stops the tracked worker process") and state:
        _stop_worker(state)
        st.warning("Stop requested for worker.")
        st.rerun()

    if state:
        visible_status = status.get("status") or state.status
        tick_count = status.get("tick_count", 0)
        candle_count = status.get("candle_count", 0)
        last_tick = status.get("last_tick_at") or "No ticks yet"
        last_candle = status.get("last_candle_at") or "No candles yet"
        message = status.get("message") or state.message
        s1, s2, s3, s4 = st.columns(4)
        s1.metric("Worker", visible_status)
        s2.metric("PID", state.pid)
        s3.metric("Ticks", tick_count)
        s4.metric("Candles", candle_count)
        st.caption(f"Last tick: {last_tick} | Last closed candle: {last_candle}")
        if status.get("last_strategy_event"):
            st.caption(
                f"Strategy: {status.get('last_strategy_event')} | "
                f"{status.get('last_strategy_symbol', '')} | "
                f"{status.get('last_signal_reason') or status.get('last_trade_reason') or ''}"
            )
        st.caption(message)
        with st.expander("Worker session files", expanded=False):
            st.code(
                f"config: {Path(state.config_path)}\n"
                f"status: {Path(state.status_path)}\n"
                f"log:    {Path(state.log_path)}\n"
                f"cmd:    {' '.join(state.command)}",
                language="text",
            )
            if status:
                st.json(status)

    notes: list[str] = []
    if values.mode == TradingMode.PAPER:
        notes.append("Paper uses real Kite ticks/candles and fake orders only.")
    if _uses_both_option_streams(values):
        notes.append("BOTH subscribes to CE and PE; execution remains side-specific.")
    if values.mode == TradingMode.LIVE and (not kite_connected or not live_gate_env):
        notes.append("Live start stays blocked until Kite and ENABLE_LIVE_TRADING are ready.")
    if sys.platform == "darwin":
        notes.append("macOS sleep guard uses caffeinate; `make live-stop` stops the tracked worker if Streamlit is closed.")
    if notes:
        with st.expander("Worker notes", expanded=False):
            for note in notes:
                st.caption(note)


def _render_execution_controls(execution: LiveExecutionFormValues) -> None:
    st.markdown("##### \uf1de Execution Parameters")
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Entry Bandwidth", f"{execution.entry_bandwidth_points:g} pts")
    c2.metric("Entry Wait", f"{execution.entry_wait_timeout_seconds:g}s")
    c3.metric("Max Slippage", f"{execution.max_entry_slippage_risk_fraction:g}× risk")
    c4.metric("Order Poll", f"{execution.order_checks_per_second:g}/sec")

    c5, c6, c7, c8 = st.columns(4)
    c5.metric("Limit Cushion", f"{execution.tick_buffer_points:g} pts")
    c6.metric("Entry Order", f"{execution.entry_order_timeout_seconds:g}s")
    c7.metric("Exit Timeout", f"{execution.exit_timeout_seconds:g}s")
    c8.metric("Stale Quote Limit", f"{execution.max_tick_age_seconds:g}s")

    with st.expander("Sidebar parameter snapshot", expanded=False):
        st.json(execution.__dict__)


def _render_readiness(values: LiveMonitorFormValues, kite_connected: bool, live_gate_env: bool) -> None:
    readiness = [
        ("Mock runner", True, "Entry wait, target, stop, emergency exit, and audit CSVs can be tested now."),
        ("Event-driven ticks", True, "Ticks are handled immediately on every WebSocket update."),
        ("WebSocket start/stop", True, "The dashboard launches a separate KiteTicker worker with persistent session status."),
        ("Order safety gate", True, "Real orders require LIVE mode plus ENABLE_LIVE_TRADING=true."),
        ("Audit path", True, f"CSV logs write under {values.execution.audit_log_dir}."),
        ("Kite credentials", kite_connected, "Required for live positions/orders and real execution."),
        ("Live env gate", live_gate_env, "Required before real order placement."),
        ("Closed-candle strategy execution", True, "Worker warms up on existing candles, then evaluates new closed candles, validates risk, and routes signals to Paper/Live execution."),
    ]

    ready_count = sum(1 for _, ok, _ in readiness if ok)
    with st.expander(f"Technical checks ({ready_count}/{len(readiness)} ready)", expanded=False):
        rows = []
        for label, ok, detail in readiness:
            icon = "\uf058" if ok else "\uf071"
            accent = "#0f9d58" if ok else "#ef6c00"
            rows.append(
                f"""
                <div class="compact-rule-item" style="--accent:{accent}">
                    <i class="fa-solid">{icon}</i>
                    <div><strong>{escape(label)}</strong><br>{escape(detail)}</div>
                </div>
                """
            )
        st.html(f"<div class='compact-rule-list'>{''.join(rows)}</div>")


def _render_mock_runner(values: LiveMonitorFormValues) -> None:
    st.markdown("##### \uf1c0 Fake Live Runner")
    st.caption("Dry-run the live execution path with fake orders. It uses the current left-panel setup and never places real Kite orders.")

    st.markdown("##### \uf0ae What to test before market")
    st.table(
        [
            {"Scenario": "skip", "Proves": "Entry is skipped when price stays above the cap"},
            {"Scenario": "entry", "Proves": "A valid signal opens a simulated trade"},
            {"Scenario": "target", "Proves": "Target order completion closes the trade and writes PnL"},
            {"Scenario": "stop", "Proves": "Protective stop completion closes the trade safely"},
        ]
    )

    c1, c2 = st.columns([1, 2])
    scenario = c1.selectbox(
        "Scenario",
        ["skip", "entry", "target", "stop"],
        index=2,
        help="skip: entry cap discard, entry: open only, target/stop: complete exit path",
    )
    audit_dir = c2.text_input("Audit directory", value=values.execution.audit_log_dir)

    if values.common.asset_type == "Option" and values.common.opt_type == "BOTH":
        st.info("Real Paper/Live design should subscribe to both CE and PE when BOTH is selected. This fake runner is single-synthetic-contract only, so use CE and PE mock runs separately for side-specific dry runs.")

    if st.button("\uf04b Run Fake Live Scenario", type="primary", use_container_width=True):
        with st.spinner("Running fake live execution..."):
            st.session_state["_live_mock_result"] = _run_live_mock(values, scenario, audit_dir)

    result = st.session_state.get("_live_mock_result")
    if result:
        if result["ok"]:
            st.success("Fake live scenario completed.")
        else:
            st.error(f"Fake live scenario failed with exit code {result['returncode']}.")
        with st.expander("Command output", expanded=True):
            st.code(result.get("stdout") or "No stdout", language="text")
            if result.get("stderr"):
                st.code(result["stderr"], language="text")

    st.code(
        "make live-mock ARGS='--scenario target'\n"
        "make live-mock ARGS='--scenario stop'\n"
        ".venv/bin/pytest tests/test_live_execution.py -v",
        language="bash",
    )


def _render_audit_logs(values: LiveMonitorFormValues) -> None:
    st.markdown("##### \uf15c Audit Logs")
    st.caption("Order-centric audit view: select a row to see signal context, broker status, risk details, and the full timeline.")
    audit_dir = st.text_input("Audit source", value=values.execution.audit_log_dir, key="live_audit_source")
    day_dir = _latest_audit_day(audit_dir)
    if day_dir is None:
        st.info("No audit logs found yet. Run a fake scenario first.")
        return

    st.caption(f"Latest audit folder: `{day_dir.relative_to(_REPO_ROOT) if day_dir.is_relative_to(_REPO_ROOT) else day_dir}`")
    trade_path, trade_df = _read_audit_csv(day_dir, "trade_audit")
    order_path, order_df = _read_audit_csv(day_dir, "order_audit")
    failure_path, failure_df = _read_audit_csv(day_dir, "failure_audit")

    if trade_path is None and order_path is None:
        st.info("No trade/order audit CSVs found in this folder yet.")
        return

    summary_df, trade_events, order_events = _build_order_audit_summary(trade_df, order_df)
    failure_events = _prepare_failure_audit(failure_df)

    if summary_df.empty:
        st.info("Audit files exist, but no signal/order events are available yet.")
        return

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Orders", int((summary_df["order_role"] != "NO_ORDER").sum()), delta=None, delta_color="off")
    c2.metric("Symbols", int(summary_df["symbol"].replace("", pd.NA).dropna().nunique()), delta=None, delta_color="off")
    c3.metric("Failures", int(len(failure_events)), delta=None, delta_color="off")
    c4.metric("Sessions", int(summary_df["session_id"].replace("", pd.NA).dropna().nunique()), delta=None, delta_color="off")

    table_tab, timeline_tab, raw_tab = st.tabs(["\uf0cb Order Book", "\uf1da Timeline", "\uf1c0 Raw CSV"])

    with table_tab:
        symbols = ["All"] + sorted(value for value in summary_df["symbol"].dropna().astype(str).unique() if value)
        roles = ["All"] + sorted(value for value in summary_df["order_role"].dropna().astype(str).unique() if value)
        fc1, fc2, fc3 = st.columns([1.4, 1.0, 1.0])
        selected_symbol_filter = fc1.selectbox("Symbol", symbols, key="audit_symbol_filter")
        selected_role_filter = fc2.selectbox("Order role", roles, key="audit_role_filter")
        text_filter = fc3.text_input("Search", key="audit_text_filter", placeholder="order id, status, reason")

        filtered = summary_df.copy()
        if selected_symbol_filter != "All":
            filtered = filtered[filtered["symbol"].astype(str) == selected_symbol_filter]
        if selected_role_filter != "All":
            filtered = filtered[filtered["order_role"].astype(str) == selected_role_filter]
        if text_filter.strip():
            needle = text_filter.strip().lower()
            mask = filtered.apply(lambda row: needle in " ".join(_clean_audit_value(value).lower() for value in row.values), axis=1)
            filtered = filtered[mask]

        if filtered.empty:
            st.info("No audit rows match the current filters.")
            return

        display_columns = [
            "last_update", "symbol", "order_role", "order_id", "status", "side", "order_type",
            "quantity", "filled_quantity", "average_price", "signal_time", "strategy_entry",
            "entry_cap", "actual_entry_price", "stop_loss", "target_price", "exit_reason", "pnl", "reason",
        ]
        st.dataframe(filtered[display_columns], hide_index=True, width="stretch")

        options = filtered["_order_group_key"].tolist()
        labels = {
            row["_order_group_key"]: f"{row['last_update']} | {row['symbol']} | {row['order_role']} | {row['status']} | {row['order_id'] or row['reason']}"
            for _, row in filtered.iterrows()
        }
        selected_key = st.selectbox(
            "Select order for details",
            options,
            format_func=lambda key: labels.get(key, key),
            key="audit_selected_order_key",
        )
        selected = filtered[filtered["_order_group_key"] == selected_key].iloc[0]

        d1, d2, d3 = st.columns(3)
        with d1:
            _render_detail_panel(
                "Signal",
                {
                    "Session": selected.get("session_id"),
                    "Symbol": selected.get("symbol"),
                    "Signal time": selected.get("signal_time"),
                    "Candle time": selected.get("candle_time"),
                    "Strategy entry": selected.get("strategy_entry"),
                    "Entry cap": selected.get("entry_cap"),
                    "Live buy price": selected.get("live_buy_price"),
                },
            )
        with d2:
            _render_detail_panel(
                "Order",
                {
                    "Role": selected.get("order_role"),
                    "Order id": selected.get("order_id"),
                    "Status": selected.get("status"),
                    "Side": selected.get("side"),
                    "Type": selected.get("order_type"),
                    "Qty": selected.get("quantity"),
                    "Filled": selected.get("filled_quantity"),
                    "Average price": selected.get("average_price"),
                },
            )
        with d3:
            _render_detail_panel(
                "Risk / Exit",
                {
                    "Actual entry": selected.get("actual_entry_price"),
                    "Stop loss": selected.get("stop_loss"),
                    "Target": selected.get("target_price"),
                    "Exit reason": selected.get("exit_reason"),
                    "P&L": selected.get("pnl"),
                    "Trade id": selected.get("trade_id"),
                    "Failure": selected.get("failure_reason"),
                },
            )

    with timeline_tab:
        selected_key = st.session_state.get("audit_selected_order_key")
        if not selected_key or selected_key not in set(summary_df["_order_group_key"]):
            selected = summary_df.iloc[0]
        else:
            selected = summary_df[summary_df["_order_group_key"] == selected_key].iloc[0]
        timeline = _build_selected_order_timeline(selected, trade_events, order_events, failure_events)
        st.caption(f"Timeline for {selected.get('symbol')} | {selected.get('order_role')} | {selected.get('order_id') or selected.get('reason')}")
        if timeline.empty:
            st.info("No timeline events found for this selection.")
        else:
            st.dataframe(timeline, hide_index=True, width="stretch")

    with raw_tab:
        raw_trade_tab, raw_order_tab, raw_failure_tab = st.tabs(["Trade CSV", "Order CSV", "Failure CSV"])
        with raw_trade_tab:
            if trade_path is None:
                st.info("No trade audit CSV in this folder.")
            else:
                st.caption(str(trade_path.name))
                st.dataframe(trade_df.tail(100), width="stretch")
        with raw_order_tab:
            if order_path is None:
                st.info("No order audit CSV in this folder.")
            else:
                st.caption(str(order_path.name))
                st.dataframe(order_df.tail(100), width="stretch")
        with raw_failure_tab:
            if failure_path is None:
                st.info("No failure audit CSV in this folder.")
            else:
                st.caption(str(failure_path.name))
                st.dataframe(failure_df.tail(100), width="stretch")


def _render_live_candle_chart_content(values: LiveMonitorFormValues, reload_snapshot: bool = True) -> None:
    snapshot = _live_chart_snapshot(values, reload_snapshot)
    status = snapshot["status"]
    chart_timeframe = str(snapshot["chart_timeframe"])
    worker_reconcile_seconds = int(snapshot["worker_reconcile_seconds"])
    view_refresh_seconds = int(snapshot["view_refresh_seconds"])
    candle_path = snapshot["candle_path"]
    if candle_path is None:
        _render_chart_status_indicator(status, chart_timeframe, worker_reconcile_seconds, view_refresh_seconds)
        st.info("Start a Paper or Live worker to create the live candle snapshot.")
        return
    if not candle_path.exists():
        _render_chart_status_indicator(status, chart_timeframe, worker_reconcile_seconds, view_refresh_seconds)
        st.info(f"Waiting for candles: {candle_path}")
        return

    df = snapshot["df"]
    if df.empty:
        _render_chart_status_indicator(status, chart_timeframe, worker_reconcile_seconds, view_refresh_seconds)
        st.info("No closed candles are available yet. The worker writes candles after historical reconciliation.")
        return

    symbols = sorted(df["symbol"].dropna().astype(str).unique())
    if not symbols:
        _render_chart_status_indicator(status, chart_timeframe, worker_reconcile_seconds, view_refresh_seconds)
        st.info("Candle snapshot has no symbols yet.")
        return
    default_symbol = values.common.symbol if values.common.symbol in symbols else symbols[0]
    if st.session_state.get("live_chart_symbol") not in symbols:
        st.session_state["live_chart_symbol"] = default_symbol
    selected_symbol = st.selectbox(
        "Instrument",
        symbols,
        index=symbols.index(default_symbol),
        key="live_chart_symbol",
    )
    chart_df = df[df["symbol"].astype(str) == selected_symbol].copy()
    previous_days = int(values.chart.previous_days)
    chart_df = _filter_recent_chart_candles(chart_df, previous_days)
    if chart_df.empty:
        _render_chart_status_indicator(status, chart_timeframe, worker_reconcile_seconds, view_refresh_seconds)
        st.info(f"No candles are available for {_chart_window_label(previous_days)} yet.")
        return

    chart_df = add_daily_reset_emas(
        chart_df,
        fast_length=values.common.fast_ema,
        slow_length=values.common.slow_ema,
        overwrite=True,
    )

    fast_col = f"ema{values.common.fast_ema}"
    slow_col = f"ema{values.common.slow_ema}"
    title = f"{selected_symbol} - {chart_timeframe}"
    last_candle = chart_df["timestamp"].max()
    trades_df = _read_live_trade_markers(values.execution.audit_log_dir, status, selected_symbol)
    _render_chart_refresh_indicator(
        chart_df,
        status,
        chart_timeframe,
        worker_reconcile_seconds,
        view_refresh_seconds,
    )
    marker_note = f" | Trade markers: {len(trades_df)}" if not trades_df.empty else ""
    st.caption(
        f"Window: {_chart_window_label(previous_days)} | Source: `{candle_path}` | "
        f"Candles: {len(chart_df)} | Last closed: {_format_chart_timestamp(last_candle)}{marker_note}"
    )

    use_tv = st.toggle("TradingView", value=True, key="live_chart_tradingview")
    chart_key = selected_symbol.replace(" ", "_").replace(":", "_")
    if use_tv:
        render_lightweight_chart(
            chart_df,
            trades_df=trades_df if not trades_df.empty else None,
            fast_col=fast_col,
            slow_col=slow_col,
            title=title,
            height=560,
            key=f"live_lw_chart_{chart_key}",
        )
    else:
        fig = build_candlestick_chart(
            chart_df,
            trades_df=trades_df if not trades_df.empty else None,
            fast_col=fast_col,
            slow_col=slow_col,
            title=title,
        )
        st.plotly_chart(fig, width="stretch", key=f"live_plotly_chart_{chart_key}")


@st.fragment(run_every="1s")
def _render_live_candle_chart_fragment(values: LiveMonitorFormValues) -> None:
    refresh_seconds = int(values.chart.refresh_seconds)
    due_slot = _chart_refresh_due_slot(refresh_seconds)
    last_slot = st.session_state.get("_live_chart_last_refresh_slot")
    cache_missing = not isinstance(st.session_state.get("_live_chart_snapshot"), dict)
    reload_snapshot = cache_missing or (due_slot is not None and due_slot != last_slot)
    if due_slot is not None and reload_snapshot:
        st.session_state["_live_chart_last_refresh_slot"] = due_slot
    _render_live_candle_chart_content(values, reload_snapshot=reload_snapshot)
    remaining_seconds, next_boundary = _seconds_until_next_chart_refresh(refresh_seconds)
    st.caption(f"Next chart data refresh at :{next_boundary:02d} IST, in {remaining_seconds}s.")


def _render_live_candle_chart(values: LiveMonitorFormValues) -> None:
    st.markdown("##### \uf201 Live Candle Chart")
    boundaries = ", ".join(f":{second:02d}" for second in _chart_refresh_boundary_seconds(values.chart.refresh_seconds))
    st.caption(
        "Reads the latest closed-candle snapshot from the worker. "
        f"The chart data refreshes on IST clock seconds {boundaries}."
    )

    state = _load_effective_worker_state()
    worker_running = bool(state and state.status not in {"STOPPED", "ERROR"} and is_process_running(state.pid))
    auto_refresh = st.toggle(
        f"Auto-refresh chart data every {values.chart.refresh_seconds}s clock",
        value=worker_running,
        key="live_chart_auto_refresh",
        on_change=lambda: st.session_state.pop("_live_chart_last_refresh_slot", None),
        help="Only the chart section reruns. The sidebar, runbook, and rest of the page stay mounted.",
    )
    if auto_refresh:
        _render_live_candle_chart_fragment(values)
    else:
        _render_live_candle_chart_content(values)


def render() -> None:
    values = render_sidebar()
    st.title("Live / Paper Trading Monitor")
    st.caption("Select the setup on the left, validate it with mock/paper flow, then only move to live when every gate is ready.")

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
    c4.metric("Mode", values.mode.value,
              delta=None, delta_color="off")

    _render_setup_summary(values, kite_connected, live_gate_env)

    st.divider()

    # ── Mode selector ─────────────────────────────────────────────────────────
    mode_tab, chart_tab, mock_tab, audit_tab, status_tab = st.tabs([
        "\uf0ae  Runbook",
        "\uf201  Chart",
        "\uf1c0  Dry Run",
        "\uf15c  Audit Trail",
        "\uf080  Kite Status",
    ])

    with mode_tab:
        st.caption("Left panel auto-saves to SQLite as `live_form`; Backtest keeps separate `bt_form` settings.")
        _render_runbook(values, kite_connected, live_gate_env)
        st.divider()
        _render_launch_controls(values, kite_connected, live_gate_env)
        st.divider()
        _render_execution_controls(values.execution)
        _render_readiness(values, kite_connected, live_gate_env)

        if values.mode == TradingMode.LIVE:
            with st.expander("Live safety confirmation", expanded=True):
                st.warning(_LIVE_WARNING)
                if not live_gate_env:
                    st.caption("ENABLE_LIVE_TRADING is closed, so real orders remain blocked.")
                else:
                    confirm = st.checkbox(
                        "I understand the risks and confirm I want to place LIVE orders",
                        value=False,
                    )
                    if confirm:
                        st.caption("Live confirmation accepted. Use Execution Launch when ready.")

    with chart_tab:
        _render_live_candle_chart(values)

    with mock_tab:
        _render_mock_runner(values)

    with audit_tab:
        _render_audit_logs(values)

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
