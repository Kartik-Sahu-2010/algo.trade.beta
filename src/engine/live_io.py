"""Queued file writers for live worker I/O."""
from __future__ import annotations

import csv
import json
from pathlib import Path
from queue import Full, Queue
from threading import Lock, Thread
from typing import Any, Mapping, Optional

from src.core.logger import get_logger

logger = get_logger(__name__)


class _QueuedWriter:
    """Base class for non-blocking producer threads with a single I/O consumer."""

    def __init__(self, name: str, max_queue_size: int = 10000) -> None:
        self._queue: Queue[Any] = Queue(maxsize=max_queue_size)
        self._thread: Optional[Thread] = None
        self._lock = Lock()
        self._closed = False
        self._name = name

    def start(self) -> None:
        with self._lock:
            if self._thread is not None:
                return
            self._thread = Thread(target=self._run, name=self._name, daemon=True)
            self._thread.start()
            logger.debug("{} started background writer thread", self._name)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            thread = self._thread
        if thread is None:
            return
        try:
            logger.debug("{} close requested pending_items={}", self._name, self._queue.qsize())
            self._queue.put(None, timeout=2)
            self._queue.join()
            thread.join(timeout=2)
            logger.info("{} closed cleanly", self._name)
        except Full:
            logger.error("{} queue full during close; writer may drop trailing rows", self._name)

    def flush(self) -> None:
        if self._thread is not None:
            self._queue.join()

    def _enqueue(self, item: Any, description: str) -> None:
        if self._closed:
            logger.warning("{} already closed; dropping {}", self._name, description)
            return
        self.start()
        try:
            self._queue.put_nowait(item)
        except Full:
            logger.error("{} queue full; dropping {}", self._name, description)

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            try:
                if item is None:
                    return
                self._write(item)
            except Exception as exc:
                logger.exception("{} write failed: {}", self._name, exc)
            finally:
                self._queue.task_done()

    def _write(self, item: Any) -> None:
        raise NotImplementedError


class QueuedJsonSnapshotWriter(_QueuedWriter):
    """Writes the latest JSON status snapshots from a background thread."""

    def __init__(self, path: str | Path, name: str = "live-json-writer", max_queue_size: int = 1000) -> None:
        super().__init__(name=name, max_queue_size=max_queue_size)
        self.path = Path(path)

    def write(self, payload: Mapping[str, Any]) -> None:
        self._enqueue(dict(payload), "json snapshot")

    def _write(self, item: Mapping[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_suffix(".tmp")
        tmp_path.write_text(json.dumps(item, indent=2, default=str))
        tmp_path.replace(self.path)
        logger.debug("{} wrote json snapshot path={}", self._name, self.path)


class QueuedCsvAppendWriter(_QueuedWriter):
    """Appends CSV rows from a background thread."""

    def __init__(
        self,
        path: str | Path,
        columns: list[str],
        name: str = "live-csv-append-writer",
        max_queue_size: int = 10000,
    ) -> None:
        super().__init__(name=name, max_queue_size=max_queue_size)
        self.path = Path(path)
        self.columns = columns

    def write(self, row: Mapping[str, Any]) -> None:
        self._enqueue(dict(row), "csv row")

    def _write(self, item: Mapping[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_header = not self.path.exists() or self.path.stat().st_size == 0
        with self.path.open("a", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=self.columns, extrasaction="ignore")
            if write_header:
                writer.writeheader()
                logger.info("{} created csv path={} columns={}", self._name, self.path, self.columns)
            writer.writerow({column: item.get(column, "") for column in self.columns})


class QueuedCsvSnapshotWriter(_QueuedWriter):
    """Replaces a CSV snapshot file from a background thread."""

    def __init__(
        self,
        path: str | Path,
        columns: list[str],
        name: str = "live-csv-snapshot-writer",
        max_queue_size: int = 100,
    ) -> None:
        super().__init__(name=name, max_queue_size=max_queue_size)
        self.path = Path(path)
        self.columns = columns

    def write_snapshot(self, rows: list[Mapping[str, Any]]) -> None:
        self._enqueue([dict(row) for row in rows], "csv snapshot")

    def _write(self, item: list[Mapping[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_suffix(".tmp")
        with tmp_path.open("w", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=self.columns, extrasaction="ignore")
            writer.writeheader()
            for row in item:
                writer.writerow({column: row.get(column, "") for column in self.columns})
        tmp_path.replace(self.path)
        logger.debug("{} wrote csv snapshot path={} rows={}", self._name, self.path, len(item))
