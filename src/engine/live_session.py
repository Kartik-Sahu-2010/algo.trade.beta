"""Persistent process state for the Paper/Live worker."""
from __future__ import annotations

import os
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any

from src.core.time_utils import ist_now
from src.data import persistence as _db


SETTINGS_KEY = "live_worker"


@dataclass(frozen=True)
class LiveWorkerState:
    session_id: str
    pid: int
    mode: str
    status: str
    started_at: str
    config_path: str
    status_path: str
    log_path: str
    command: list[str]
    stopped_at: str = ""
    message: str = ""

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "LiveWorkerState | None":
        if not raw:
            return None
        try:
            return cls(
                session_id=str(raw.get("session_id", "")),
                pid=int(raw.get("pid", 0) or 0),
                mode=str(raw.get("mode", "")),
                status=str(raw.get("status", "UNKNOWN")),
                started_at=str(raw.get("started_at", "")),
                config_path=str(raw.get("config_path", "")),
                status_path=str(raw.get("status_path", "")),
                log_path=str(raw.get("log_path", "")),
                command=list(raw.get("command", [])),
                stopped_at=str(raw.get("stopped_at", "")),
                message=str(raw.get("message", "")),
            )
        except Exception:
            return None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def load_worker_state() -> LiveWorkerState | None:
    _db.init_db()
    raw = _db.load_setting(SETTINGS_KEY, {}) or {}
    return LiveWorkerState.from_dict(raw)


def save_worker_state(state: LiveWorkerState) -> None:
    _db.save_setting(SETTINGS_KEY, state.to_dict())


def clear_worker_state() -> None:
    _db.save_setting(SETTINGS_KEY, {})


def mark_worker_stopped(state: LiveWorkerState, message: str = "Stopped from dashboard") -> LiveWorkerState:
    stopped = LiveWorkerState(
        **{
            **state.to_dict(),
            "status": "STOPPED",
            "stopped_at": ist_now().isoformat(),
            "message": message,
        }
    )
    save_worker_state(stopped)
    return stopped


def is_process_running(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def stale_state_as_stopped(state: LiveWorkerState) -> LiveWorkerState:
    return mark_worker_stopped(state, "Worker process is no longer running")


def status_timestamp() -> str:
    return datetime.now().astimezone().isoformat()