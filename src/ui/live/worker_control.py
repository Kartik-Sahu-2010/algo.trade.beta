"""Live worker process control and frozen config snapshots."""
from __future__ import annotations

import json
import os
import signal
import shutil
import subprocess
import sys
from datetime import date
from pathlib import Path
from typing import Any
from uuid import uuid4

from src.core.logger import get_logger
from src.engine.live_session import (
    LiveWorkerState,
    is_process_running,
    load_worker_state,
    mark_worker_stopped,
    save_worker_state,
    stale_state_as_stopped,
)
from src.ui.live.models import LiveMonitorFormValues

logger = get_logger(__name__)
_REPO_ROOT = Path(__file__).resolve().parents[3]


def worker_root(session_id: str) -> Path:
    return _REPO_ROOT / "data" / "live_sessions" / date.today().isoformat() / session_id


def worker_config_snapshot(values: LiveMonitorFormValues) -> dict[str, Any]:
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
            "max_stop_loss_points": common.max_stop_loss_points,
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
            "dual_target": getattr(common, "dual_target", False),
            "dual_target_t1_r": getattr(common, "dual_target_t1_r", 0.0),
            "dual_target_breakeven": getattr(common, "dual_target_breakeven", False),
            "breakeven_buffer_r": getattr(common, "breakeven_buffer_r", 0.0),
            "time_breakeven_enabled": getattr(common, "time_breakeven_enabled", False),
            "time_breakeven_minutes": getattr(common, "time_breakeven_minutes", 15.0),
            "dual_target_risk_cap_enabled": getattr(common, "dual_target_risk_cap_enabled", False),
            "dual_target_max_risk_points": getattr(common, "dual_target_max_risk_points", 0.0),
            "data_source": common.data_source,
            "csv_path": common.csv_path,
        },
        "execution": {
            "entry_bandwidth_points": execution.entry_bandwidth_points,
            "max_entry_slippage_points": execution.max_entry_slippage_points,
            "max_entry_slippage_risk_fraction": execution.max_entry_slippage_risk_fraction,
            "entry_wait_timeout_seconds": execution.entry_wait_timeout_seconds,
            "price_check_interval_ms": execution.price_check_interval_ms,
            "order_checks_per_second": execution.order_checks_per_second,
            "entry_order_timeout_seconds": execution.entry_order_timeout_seconds,
            "exit_timeout_seconds": execution.exit_timeout_seconds,
            "exit_retry_delay_seconds": execution.exit_retry_delay_seconds,
            "stop_limit_retries_before_market": execution.stop_limit_retries_before_market,
            "tick_buffer_points": execution.tick_buffer_points,
            "software_stop_buffer_points": execution.software_stop_buffer_points,
            "max_tick_age_seconds": execution.max_tick_age_seconds,
            "socket_reconcile_settle_seconds": chart.socket_reconcile_settle_seconds,
            "execute_instant": chart.execute_instant,
            "candle_lookback_days": chart.previous_days,
            "audit_log_dir": execution.audit_log_dir,
            "software_exit_only": execution.software_exit_only,
            "place_gtt_stop_backup": execution.place_gtt_stop_backup,
            "place_target_order": execution.place_target_order,
            "place_protective_stop": False if execution.software_exit_only else execution.place_protective_stop,
            "use_stop_market": execution.use_stop_market,
        },
    }


def load_effective_worker_state() -> LiveWorkerState | None:
    state = load_worker_state()
    if state is None or state.status in {"STOPPED", "ERROR"}:
        return state
    if not is_process_running(state.pid):
        return stale_state_as_stopped(state)
    return state


def read_worker_status(state: LiveWorkerState | None) -> dict[str, Any]:
    if state is None or not state.status_path:
        return {}
    path = Path(state.status_path)
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text())
    except Exception:
        return {}


def start_worker(values: LiveMonitorFormValues) -> LiveWorkerState:
    existing = load_effective_worker_state()
    if existing and existing.status not in {"STOPPED", "ERROR"} and is_process_running(existing.pid):
        logger.info(
            "Worker start requested but existing worker is active session_id={} pid={} status={}",
            existing.session_id,
            existing.pid,
            existing.status,
        )
        return existing

    session_id = uuid4().hex[:12]
    root = worker_root(session_id)
    root.mkdir(parents=True, exist_ok=True)
    config_path = root / "config.json"
    status_path = root / "status.json"
    log_path = root / "worker.log"
    tick_log_path = root / "ticks.csv"
    config_path.write_text(json.dumps(worker_config_snapshot(values), indent=2, default=_json_default))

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


def stop_worker(state: LiveWorkerState) -> LiveWorkerState:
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


def _with_sleep_prevention(command: list[str]) -> list[str]:
    caffeinate_path = shutil.which("caffeinate") if sys.platform == "darwin" else None
    if not caffeinate_path:
        return command
    return [caffeinate_path, "-dimsu", *command]


def _json_default(value: Any) -> str:
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if hasattr(value, "value"):
        return str(value.value)
    return str(value)