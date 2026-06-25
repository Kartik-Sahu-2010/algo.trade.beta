"""
Tests for:
- src/engine/live_audit.py (was 71%)
- src/engine/live_session.py (was 54%)
"""
from __future__ import annotations

import csv
import time
from datetime import date, datetime
from pathlib import Path

import pytest
import pytz

from src.engine.live_audit import (
    AUDIT_FILES,
    CANDLE_COLUMNS,
    ORDER_COLUMNS,
    TRADE_COLUMNS,
    LiveCsvAuditLogger,
)
from src.engine.live_session import (
    LiveWorkerState,
    clear_worker_state,
    is_process_running,
    load_worker_state,
    mark_worker_stopped,
    save_worker_state,
    stale_state_as_stopped,
    status_timestamp,
)
import src.data.persistence as _pers_mod

IST = pytz.timezone("Asia/Kolkata")

# ── live_session.py ────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _isolated_db(tmp_path, monkeypatch):
    tmp_db = tmp_path / "test.db"
    monkeypatch.setattr(_pers_mod, "_DB_PATH", tmp_db)
    _pers_mod.init_db()
    yield


def _state(**overrides) -> LiveWorkerState:
    base = dict(
        session_id="sess-001", pid=12345, mode="PAPER", status="RUNNING",
        started_at="2025-06-01T09:00:00", config_path="/tmp/cfg.json",
        status_path="/tmp/status.json", log_path="/tmp/worker.log",
        command=["python", "run_live_session.py"],
    )
    base.update(overrides)
    return LiveWorkerState(**base)


def test_worker_state_save_and_load():
    state = _state()
    save_worker_state(state)
    loaded = load_worker_state()
    assert loaded is not None
    assert loaded.session_id == "sess-001"
    assert loaded.pid == 12345


def test_worker_state_clear_returns_none():
    save_worker_state(_state())
    clear_worker_state()
    loaded = load_worker_state()
    assert loaded is None


def test_load_worker_state_when_empty_returns_none():
    loaded = load_worker_state()
    assert loaded is None


def test_mark_worker_stopped():
    state = _state(status="RUNNING")
    stopped = mark_worker_stopped(state, message="test shutdown")
    assert stopped.status == "STOPPED"
    assert stopped.message == "test shutdown"
    assert stopped.stopped_at != ""


def test_stale_state_as_stopped():
    state = _state(status="RUNNING")
    stopped = stale_state_as_stopped(state)
    assert stopped.status == "STOPPED"
    assert "no longer running" in stopped.message


def test_is_process_running_negative_pid():
    assert is_process_running(-1) is False
    assert is_process_running(0) is False


def test_is_process_running_current_process():
    import os
    assert is_process_running(os.getpid()) is True


def test_is_process_running_nonexistent_pid():
    # PID 999999 is almost certainly not running
    result = is_process_running(999999)
    assert result is False


def test_status_timestamp_is_iso_format():
    ts = status_timestamp()
    datetime.fromisoformat(ts)  # should not raise


def test_worker_state_from_dict_valid():
    raw = {
        "session_id": "abc", "pid": 1234, "mode": "PAPER", "status": "RUNNING",
        "started_at": "2025-06-01T09:00:00", "config_path": "/cfg",
        "status_path": "/status", "log_path": "/log", "command": ["python"],
    }
    state = LiveWorkerState.from_dict(raw)
    assert state is not None
    assert state.session_id == "abc"


def test_worker_state_from_dict_empty_returns_none():
    assert LiveWorkerState.from_dict({}) is None


def test_worker_state_to_dict_roundtrip():
    state = _state()
    d = state.to_dict()
    state2 = LiveWorkerState.from_dict(d)
    assert state2 is not None
    assert state2.session_id == state.session_id


def test_worker_state_from_dict_malformed_returns_none():
    # pid not convertible to int should return None
    raw = {
        "session_id": "x", "pid": "not_an_int", "mode": "PAPER", "status": "RUNNING",
        "started_at": "x", "config_path": "x", "status_path": "x", "log_path": "x",
        "command": [],
    }
    result = LiveWorkerState.from_dict(raw)
    # pid="not_an_int" → int() raises → returns None
    # actually int("not_an_int") raises ValueError → exception caught → None
    # but int("0" or 0) works fine; "not_an_int" should fail
    assert result is None


# ── live_audit.py ─────────────────────────────────────────────────────────────

def _make_logger(tmp_path: Path, async_write: bool = False) -> LiveCsvAuditLogger:
    return LiveCsvAuditLogger(
        base_dir=tmp_path / "audit",
        trading_day=date(2025, 6, 1),
        async_write=async_write,
    )


def test_audit_logger_sync_log_trade_writes_csv(tmp_path):
    logger = _make_logger(tmp_path, async_write=False)
    logger.log_trade({"symbol": "NIFTY", "pnl": 500.0, "event_type": "ENTRY"})
    files = list((tmp_path / "audit" / "2025-06-01").glob("trade_audit*.csv"))
    assert len(files) == 1
    with open(files[0]) as f:
        content = f.read()
    assert "NIFTY" in content


def test_audit_logger_sync_log_order(tmp_path):
    logger = _make_logger(tmp_path, async_write=False)
    logger.log_order({"symbol": "NIFTY", "order_type": "LIMIT"})
    files = list((tmp_path / "audit" / "2025-06-01").glob("order_audit*.csv"))
    assert len(files) == 1


def test_audit_logger_sync_log_candle(tmp_path):
    logger = _make_logger(tmp_path, async_write=False)
    logger.log_candle({"close": 100.0, "source": "socket"})
    files = list((tmp_path / "audit" / "2025-06-01").glob("candle_audit*.csv"))
    assert len(files) == 1


def test_audit_logger_sync_log_failure(tmp_path):
    logger = _make_logger(tmp_path, async_write=False)
    logger.log_failure({"reason": "test error", "severity": "ERROR"})
    files = list((tmp_path / "audit" / "2025-06-01").glob("failure_audit*.csv"))
    assert len(files) == 1


def test_audit_logger_sync_log_broker(tmp_path):
    logger = _make_logger(tmp_path, async_write=False)
    logger.log_broker({"order_id": "123", "status": "COMPLETE"})
    files = list((tmp_path / "audit" / "2025-06-01").glob("broker_audit*.csv"))
    assert len(files) == 1


def test_audit_logger_multiple_rows_append(tmp_path):
    logger = _make_logger(tmp_path, async_write=False)
    logger.log_trade({"symbol": "NIFTY", "pnl": 100.0})
    logger.log_trade({"symbol": "NIFTY", "pnl": 200.0})
    files = list((tmp_path / "audit" / "2025-06-01").glob("trade_audit*.csv"))
    with open(files[0]) as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 2


def test_audit_logger_closed_drops_row(tmp_path):
    logger = _make_logger(tmp_path, async_write=False)
    logger._closed = True
    logger.log_trade({"symbol": "NIFTY"})  # should not raise, just log warning
    files = list((tmp_path / "audit" / "2025-06-01").glob("trade_audit*.csv"))
    assert len(files) == 0  # no file created because it was closed


def test_audit_logger_day_dir_property(tmp_path):
    logger = _make_logger(tmp_path, async_write=False)
    assert logger.day_dir == tmp_path / "audit" / "2025-06-01"


def test_audit_logger_async_start_and_close(tmp_path):
    logger = LiveCsvAuditLogger(
        base_dir=tmp_path / "audit",
        trading_day=date(2025, 6, 1),
        async_write=True,
    )
    logger.start()
    assert logger._thread is not None
    logger.log_trade({"symbol": "NIFTY", "pnl": 300.0})
    logger.flush()
    logger.close()
    files = list((tmp_path / "audit" / "2025-06-01").glob("trade_audit*.csv"))
    assert len(files) == 1


def test_audit_logger_close_idempotent(tmp_path):
    logger = _make_logger(tmp_path, async_write=False)
    logger.close()
    logger.close()  # should not raise


def test_audit_logger_async_start_idempotent(tmp_path):
    logger = _make_logger(tmp_path, async_write=True)
    logger.start()
    thread1 = logger._thread
    logger.start()  # second start should not create a new thread
    assert logger._thread is thread1
    logger.close()
