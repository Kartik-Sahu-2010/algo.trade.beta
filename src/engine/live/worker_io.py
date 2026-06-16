"""I/O helpers for the live worker process."""
from __future__ import annotations

import os
import time
from pathlib import Path
from queue import Empty, Queue
from threading import Lock
from typing import Any

from src.core.enums import TradingMode
from src.core.time_utils import ist_now
from src.engine.live_io import QueuedCsvAppendWriter, QueuedCsvSnapshotWriter, QueuedJsonSnapshotWriter


class StatusWriter:
    def __init__(self, status_path: Path, session_id: str, mode: TradingMode) -> None:
        self.status_path = status_path
        self.session_id = session_id
        self.mode = mode
        self._lock = Lock()
        self._writer = QueuedJsonSnapshotWriter(status_path, name="live-status-writer")
        self._last_tick_status_write_at = 0.0
        self._state: dict[str, Any] = {
            "session_id": session_id,
            "mode": mode.value,
            "status": "STARTING",
            "started_at": ist_now().isoformat(),
            "updated_at": ist_now().isoformat(),
            "pid": os.getpid(),
            "subscribed_tokens": [],
            "symbols": [],
            "tick_count": 0,
            "last_tick_at": "",
            "candle_count": 0,
            "last_candle_at": "",
            "last_reconcile_at": "",
            "message": "Starting live worker",
        }

    def update(self, **updates: Any) -> None:
        with self._lock:
            if self._state.get("status") == "ERROR" and updates.get("status") == "RUNNING":
                updates = dict(updates)
                updates.pop("status", None)
            self._state.update(updates)
            self._state["updated_at"] = ist_now().isoformat()
            snapshot = dict(self._state)
        self._writer.write(snapshot)

    def current_status(self) -> str:
        with self._lock:
            return str(self._state.get("status", ""))

    def increment_tick(self, tick_time: str) -> None:
        with self._lock:
            tick_count = int(self._state.get("tick_count", 0)) + 1
            updates = {
                "tick_count": tick_count,
                "last_tick_at": tick_time,
                "updated_at": ist_now().isoformat(),
            }
            if self._state.get("status") != "ERROR":
                updates["status"] = "RUNNING"
            self._state.update(updates)
            current_time = time.monotonic()
            if current_time - self._last_tick_status_write_at < 1.0:
                return
            self._last_tick_status_write_at = current_time
            snapshot = dict(self._state)
        self._writer.write(snapshot)

    def close(self) -> None:
        self._writer.close()


class TickCsvWriter:
    columns = ["event_time", "instrument_token", "symbol", "last_price", "best_bid", "best_ask", "volume"]

    def __init__(self, path: Path) -> None:
        self.path = path
        self._writer = QueuedCsvAppendWriter(path, self.columns, name="live-tick-csv-writer")

    def write(self, row: dict[str, Any]) -> None:
        self._writer.write(row)

    def close(self) -> None:
        self._writer.close()


class CandleSnapshotWriter:
    columns = [
        "reconcile_time",
        "source",
        "instrument_token",
        "symbol",
        "timestamp",
        "open",
        "high",
        "low",
        "close",
        "volume",
        "oi",
    ]

    def __init__(self, path: Path) -> None:
        self.path = path
        self._writer = QueuedCsvSnapshotWriter(path, self.columns, name="live-candle-snapshot-writer")

    def write_snapshot(self, rows: list[dict[str, Any]]) -> None:
        self._writer.write_snapshot(rows)

    def close(self) -> None:
        self._writer.close()


def merge_candle_rows(
    rows_by_key: dict[tuple[int, str], dict[str, Any]],
    rows: list[dict[str, Any]],
    *,
    replace_historical: bool,
) -> None:
    for row in rows:
        key = _candle_key(row)
        if key[0] <= 0 or not key[1]:
            continue
        existing = rows_by_key.get(key)
        if not replace_historical and existing and existing.get("source") == "KITE_HISTORICAL_RECONCILE":
            continue
        rows_by_key[key] = dict(row)


def sorted_candle_rows(rows_by_key: dict[tuple[int, str], dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(rows_by_key.values(), key=lambda row: (str(row.get("symbol", "")), str(row.get("timestamp", ""))))


def candle_period(rows: list[dict[str, Any]]) -> tuple[str, str]:
    timestamps = [str(row.get("timestamp", "")) for row in rows if row.get("timestamp")]
    if not timestamps:
        return "", ""
    return min(timestamps), max(timestamps)


def drain_socket_candle_queue(queue: Queue[dict[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    while True:
        try:
            rows.append(queue.get_nowait())
        except Empty:
            return rows


def _candle_key(row: dict[str, Any]) -> tuple[int, str]:
    return int(row.get("instrument_token") or 0), str(row.get("timestamp") or "")