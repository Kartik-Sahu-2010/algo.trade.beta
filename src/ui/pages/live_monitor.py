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

from src.core.enums import TradingMode
from src.engine.live_session import (
    LiveWorkerState,
    is_process_running,
    load_worker_state,
    mark_worker_stopped,
    save_worker_state,
    stale_state_as_stopped,
)
from src.ui.backtest.data import resolve_nfo_token, resolve_nfo_tradingsymbol
from src.ui.live.models import LiveExecutionFormValues, LiveMonitorFormValues
from src.ui.live.sidebar import render_sidebar

_REPO_ROOT = Path(__file__).resolve().parents[3]

_LIVE_WARNING = """
**You are about to enable live order placement.**
This will send real orders to your Kite Connect account and may result in **real financial losses**.

Before proceeding, confirm all of the following:
- Strategy thoroughly tested in BACKTEST and PAPER modes
- Position sizes and stop losses are configured correctly
- Kite API credentials are valid with sufficient margin
- You understand and accept the risk of algorithmic trading

*This software is provided for research and educational purposes. The authors accept no liability for trading losses.*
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
        str(execution.tick_watchdog_interval_ms),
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
            "entry_wait_timeout_seconds": execution.entry_wait_timeout_seconds,
            "price_check_interval_ms": execution.tick_watchdog_interval_ms,
            "order_checks_per_second": execution.order_checks_per_second,
            "entry_order_timeout_seconds": execution.entry_order_timeout_seconds,
            "exit_timeout_seconds": execution.exit_timeout_seconds,
            "exit_retry_delay_seconds": execution.exit_retry_delay_seconds,
            "tick_buffer_points": execution.tick_buffer_points,
            "max_tick_age_seconds": execution.max_tick_age_seconds,
            "historical_reconcile_interval_seconds": 180,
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
    return state


def _stop_worker(state: LiveWorkerState) -> LiveWorkerState:
    if not is_process_running(state.pid):
        return mark_worker_stopped(state, "Worker was already stopped")
    try:
        os.killpg(state.pid, signal.SIGTERM)
    except Exception:
        try:
            os.kill(state.pid, signal.SIGTERM)
        except ProcessLookupError:
            return mark_worker_stopped(state, "Worker was already stopped")
    return mark_worker_stopped(state, "Stop requested from dashboard")


def _read_audit_tail(day_dir: Path, prefix: str, rows: int = 10):
    import pandas as pd

    files = sorted(day_dir.glob(f"{prefix}_*.csv"))
    if not files:
        return None, None
    path = files[-1]
    df = pd.read_csv(path)
    return path, df.tail(rows)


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
    contract_step = "Select CE, PE, or BOTH option streams" if common.asset_type == "Option" else "Select the symbol and quantity"
    stream_detail = (
        "BOTH means subscribe to both CE and PE WebSocket ticks; each signal/order is still tied to the side that triggers."
        if _uses_both_option_streams(values)
        else f"{contract_step} is set."
    )
    if values.mode == TradingMode.BACKTEST:
        return [
            ("Configure the left panel", f"{contract_step}, strategy, date range, risk, and data source are saved to live_form.", "ok"),
            ("Run historical validation", "Use the Backtest page for the full historical report. This Live page only keeps the same setup visible.", "warn"),
            ("Move to Paper only after review", "Switch this page to PAPER after the Backtest page shows acceptable trades, drawdown, and exits.", "wait"),
        ]
    if values.mode == TradingMode.PAPER:
        return [
            ("Resolve live streams", stream_detail, "ok"),
            ("Confirm Kite connection", "Kite is connected." if kite_connected else "Open Kite Auth and refresh the daily access token before paper/live checks.", "ok" if kite_connected else "warn"),
            ("Run fake scenario", "Use Mock Runner with target and stop scenarios to verify entry wait, target, stop, and audit CSVs.", "ok"),
            ("Start Paper WebSocket", "Execution Launch starts a separate KiteTicker worker and writes heartbeat/tick files under data/live_sessions.", "wait"),
            ("Watch broker state", "Open Positions & Orders to compare Kite positions, orders, cash, and your expected paper state.", "wait"),
            ("Review audit logs", "Check trade_audit and order_audit before considering LIVE mode.", "wait"),
        ]
    return [
        ("Resolve live streams", stream_detail, "ok"),
        ("Prove the setup in Paper", "Run at least one target and one stop fake scenario before enabling live order placement.", "warn"),
        ("Open the live env gate", "ENABLE_LIVE_TRADING=true is set." if live_gate_env else "Set ENABLE_LIVE_TRADING=true in .env and restart Streamlit; orders remain blocked until then.", "ok" if live_gate_env else "warn"),
        ("Confirm Kite and risk", "Kite is connected; verify quantity, daily loss, stop, and target." if kite_connected else "Kite is offline; refresh Kite Auth before any live attempt.", "ok" if kite_connected else "warn"),
        ("Start live WebSocket", "Execution Launch starts the separate KiteTicker worker after Kite, env gate, and dashboard confirmation pass.", "wait"),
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

    if _uses_both_option_streams(values):
        st.info("BOTH subscribes to CE and PE ticks in the WebSocket worker. Orders remain side-specific when strategy execution is armed.")
    if values.mode == TradingMode.LIVE and (not kite_connected or not live_gate_env):
        st.warning("Live start remains blocked until Kite is connected and ENABLE_LIVE_TRADING=true is active.")
    elif values.mode == TradingMode.PAPER:
        st.info("Paper worker uses real Kite WebSocket ticks and writes session status/tick logs. It does not send exchange orders.")
    if sys.platform == "darwin":
        st.caption("macOS sleep prevention: dashboard-launched workers run through `caffeinate -dimsu`. If Streamlit crashes, run `make live-stop` from the project terminal to stop the worker and caffeine wrapper.")


def _render_execution_controls(execution: LiveExecutionFormValues) -> None:
    st.markdown("##### \uf1de Execution Parameters")
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Entry Bandwidth", f"{execution.entry_bandwidth_points:g} pts")
    c2.metric("Entry Wait", f"{execution.entry_wait_timeout_seconds:g}s")
    c3.metric("Tick Watchdog", f"{execution.tick_watchdog_interval_ms} ms")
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
        ("Event-driven ticks", True, f"Ticks are handled immediately; {values.execution.tick_watchdog_interval_ms} ms is only the stale-tick watchdog."),
        ("WebSocket start/stop", True, "The dashboard launches a separate KiteTicker worker with persistent session status."),
        ("Order safety gate", True, "Real orders require LIVE mode plus ENABLE_LIVE_TRADING=true."),
        ("Audit path", True, f"CSV logs write under {values.execution.audit_log_dir}."),
        ("Kite credentials", kite_connected, "Required for live positions/orders and real execution."),
        ("Live env gate", live_gate_env, "Required before real order placement."),
        ("Closed-candle strategy execution", True, "Worker warms up on existing candles, then evaluates new closed candles, validates risk, and routes signals to Paper/Live execution."),
    ]

    st.markdown("##### \uf0ad System Checks")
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
    st.caption("Use this after every mock or paper/live session to confirm the exact entry, order status, exit reason, and PnL trail.")
    audit_dir = st.text_input("Audit source", value=values.execution.audit_log_dir, key="live_audit_source")
    day_dir = _latest_audit_day(audit_dir)
    if day_dir is None:
        st.info("No audit logs found yet. Run a fake scenario first.")
        return

    st.caption(f"Latest audit folder: `{day_dir.relative_to(_REPO_ROOT) if day_dir.is_relative_to(_REPO_ROOT) else day_dir}`")
    trade_tab, order_tab = st.tabs(["\uf0d6 Trade Audit", "\uf0cb Order Audit"])

    with trade_tab:
        path, df = _read_audit_tail(day_dir, "trade_audit")
        if df is None:
            st.info("No trade audit CSV in this folder.")
        else:
            st.caption(str(path.name))
            preferred = [
                "event_time", "event_type", "reason", "symbol", "strategy_entry",
                "entry_cap", "live_buy_price", "stop_loss", "target_price",
                "exit_reason", "pnl",
            ]
            st.dataframe(df[[col for col in preferred if col in df.columns]], width="stretch")

    with order_tab:
        path, df = _read_audit_tail(day_dir, "order_audit")
        if df is None:
            st.info("No order audit CSV in this folder.")
        else:
            st.caption(str(path.name))
            preferred = [
                "event_time", "order_role", "order_id", "status", "side",
                "symbol", "order_type", "limit_price", "trigger_price", "reason",
            ]
            st.dataframe(df[[col for col in preferred if col in df.columns]], width="stretch")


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
    mode_tab, mock_tab, audit_tab, status_tab = st.tabs([
        "\uf0ae  Runbook",
        "\uf1c0  Dry Run",
        "\uf15c  Audit Trail",
        "\uf080  Kite Status",
    ])

    with mode_tab:
        st.info("Left panel values auto-save to SQLite under `live_form`. Backtest keeps its own separate `bt_form` settings.")
        _render_runbook(values, kite_connected, live_gate_env)
        st.divider()
        _render_launch_controls(values, kite_connected, live_gate_env)
        st.divider()
        _render_execution_controls(values.execution)
        st.divider()
        _render_readiness(values, kite_connected, live_gate_env)

        if values.mode == TradingMode.LIVE:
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
                            "Live gate is open. Use Execution Launch to start the "
                            "separate WebSocket worker only after checking the runbook.",
                        )
                    else:
                        st.warning("Check the box above to enable live order placement.")

        elif values.mode == TradingMode.PAPER:
            st.info(
                "**Paper trading mode** — orders are simulated at real market prices "
                "but nothing is sent to the exchange. Safe for strategy validation.",
            )

        else:
            st.info(
                "Backtest mode selected. Go to **Backtest** to run a historical simulation.",
            )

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
