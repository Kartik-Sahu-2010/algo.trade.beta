"""Dated CSV audit logging for paper/live verification."""
from __future__ import annotations

import csv
import json
from datetime import date, datetime
from enum import Enum
from pathlib import Path
from queue import Full, Queue
from threading import Thread
from typing import Any, Mapping, Optional

from src.core.logger import get_logger
from src.core.time_utils import ist_now

logger = get_logger(__name__)


TRADE_COLUMNS = [
    "event_time", "session_id", "mode", "trade_id", "event_type", "reason", "failure_reason",
    "symbol", "instrument_token", "strategy_key", "timeframe", "candle_time",
    "open", "high", "low", "close", "fast_ema", "slow_ema", "pullback_high",
    "setup_low", "strategy_entry", "entry_bandwidth", "entry_cap", "live_buy_price",
    "actual_entry_price", "stop_loss", "target_price", "risk", "ltp", "quantity",
    "position_size", "strategy_state",
    "filled_quantity", "entry_order_id", "target_order_id", "stop_order_id",
    "exit_order_id", "exit_price", "exit_reason", "pnl", "price_check_interval_ms",
    "order_checks_per_second", "historical_reconcile_ts",
]

ORDER_COLUMNS = [
    "event_time", "session_id", "mode", "order_role", "order_id", "status", "side",
    "symbol", "exchange", "instrument_token", "strategy_key", "timeframe", "trade_id",
    "signal_time", "candle_time", "fast_ema", "slow_ema", "pullback_high", "setup_low",
    "strategy_entry", "entry_bandwidth", "entry_cap", "live_buy_price", "actual_entry_price",
    "stop_loss", "target_price", "ltp",
    "entry_order_id", "target_order_id", "stop_order_id", "exit_order_id", "exit_reason", "pnl",
    "order_type", "limit_price", "trigger_price", "market_protection", "quantity", "filled_quantity",
    "pending_quantity", "average_price", "status_message", "reason", "failure_reason",
]

CANDLE_COLUMNS = [
    "event_time", "session_id", "mode", "candle_time", "source", "symbol",
    "instrument_token", "strategy_key", "timeframe", "open", "high", "low",
    "close", "volume", "fast_ema", "slow_ema", "drift_open", "drift_high",
    "drift_low", "drift_close", "historical_reconcile_ts",
]

FAILURE_COLUMNS = [
    "event_time", "session_id", "mode", "component", "severity", "reason",
    "exception_type", "message", "recovery_action",
]

BROKER_COLUMNS = [
    "event_time", "session_id", "mode", "component", "event_type", "severity", "reason",
    "symbol", "exchange", "instrument_token", "strategy_key", "timeframe", "trade_id",
    "order_role", "order_id", "status", "side", "order_type", "limit_price",
    "trigger_price", "market_protection", "quantity", "filled_quantity", "pending_quantity",
    "average_price", "status_message", "best_bid", "best_ask", "ltp", "position_quantity",
    "open_positions_count", "orders_count_today", "open_orders_count", "complete_orders_count",
    "rejected_orders_count", "cancelled_orders_count", "latest_order_id", "latest_order_status",
    "latest_order_status_message", "orders_json", "positions_json", "context_json", "recovery_action",
]

AUDIT_FILES = {
    "trade": ("trade_audit", TRADE_COLUMNS),
    "order": ("order_audit", ORDER_COLUMNS),
    "candle": ("candle_audit", CANDLE_COLUMNS),
    "failure": ("failure_audit", FAILURE_COLUMNS),
    "broker": ("broker_audit", BROKER_COLUMNS),
}


class LiveCsvAuditLogger:
    """Append-only date-partitioned CSV audit logger."""

    def __init__(
        self,
        base_dir: str | Path = "logs/live",
        trading_day: Optional[date] = None,
        async_write: bool = True,
        max_queue_size: int = 10000,
    ) -> None:
        self.base_dir = Path(base_dir)
        self.trading_day = trading_day or ist_now().date()
        self.async_write = async_write
        self._queue: Queue[tuple[str, Mapping[str, Any]] | None] = Queue(maxsize=max_queue_size)
        self._thread: Optional[Thread] = None
        self._closed = False

    @property
    def day_dir(self) -> Path:
        return self.base_dir / self.trading_day.isoformat()

    def start(self) -> None:
        if not self.async_write or self._thread is not None:
            return
        self.day_dir.mkdir(parents=True, exist_ok=True)
        self._thread = Thread(target=self._run, name="live-csv-audit-writer", daemon=True)
        self._thread.start()
        logger.info("Live audit writer started dir={} async={}", self.day_dir, self.async_write)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self.async_write and self._thread is not None:
            logger.debug("Live audit writer close requested pending_items={}", self._queue.qsize())
            self._queue.put(None, timeout=1)
            self._queue.join()
            self._thread.join(timeout=2)
            logger.info("Live audit writer closed dir={}", self.day_dir)

    def flush(self) -> None:
        if self.async_write and self._thread is not None:
            self._queue.join()

    def log_trade(self, row: Mapping[str, Any]) -> None:
        self._log("trade", row)

    def log_order(self, row: Mapping[str, Any]) -> None:
        self._log("order", row)

    def log_candle(self, row: Mapping[str, Any]) -> None:
        self._log("candle", row)

    def log_failure(self, row: Mapping[str, Any]) -> None:
        self._log("failure", row)

    def log_broker(self, row: Mapping[str, Any]) -> None:
        self._log("broker", row)

    def _log(self, audit_type: str, row: Mapping[str, Any]) -> None:
        if self._closed:
            logger.warning("Audit logger already closed; dropping {} row", audit_type)
            return
        if not self.async_write:
            self._write_row(audit_type, row)
            return
        self.start()
        try:
            self._queue.put_nowait((audit_type, dict(row)))
        except Full:
            logger.error("Audit queue full; dropping {} row", audit_type)

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            try:
                if item is None:
                    return
                audit_type, row = item
                self._write_row(audit_type, row)
            except Exception as exc:
                logger.exception("Audit write failed: {}", exc)
            finally:
                self._queue.task_done()

    def _write_row(self, audit_type: str, row: Mapping[str, Any]) -> None:
        if audit_type not in AUDIT_FILES:
            raise ValueError(f"Unknown audit type: {audit_type}")
        prefix, columns = AUDIT_FILES[audit_type]
        self.day_dir.mkdir(parents=True, exist_ok=True)
        path = self.day_dir / f"{prefix}_{self.trading_day.isoformat()}.csv"
        if path.exists() and path.stat().st_size > 0:
            self._ensure_schema(path, columns)
        write_header = not path.exists() or path.stat().st_size == 0
        normalized = self._normalize_row(row, columns)
        with path.open("a", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=columns, extrasaction="ignore")
            if write_header:
                writer.writeheader()
                logger.info("Live audit file created type={} path={}", audit_type, path)
            writer.writerow(normalized)

    @staticmethod
    def _ensure_schema(path: Path, columns: list[str]) -> None:
        with path.open(newline="") as handle:
            reader = csv.DictReader(handle)
            existing_columns = reader.fieldnames or []
            if existing_columns == columns:
                return
            rows = list(reader)

        backup_path = path.with_suffix(f".schema-{datetime.now().strftime('%H%M%S')}.bak")
        path.replace(backup_path)
        with path.open("w", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=columns, extrasaction="ignore")
            writer.writeheader()
            for row in rows:
                writer.writerow({column: row.get(column, "") for column in columns})
        logger.info("Live audit schema upgraded path={} backup={}", path, backup_path)

    @staticmethod
    def _normalize_row(row: Mapping[str, Any], columns: list[str]) -> dict[str, Any]:
        normalized = {column: "" for column in columns}
        normalized.update({key: LiveCsvAuditLogger._normalize_value(value) for key, value in row.items()})
        normalized.setdefault("event_time", ist_now().isoformat())
        if not normalized.get("event_time"):
            normalized["event_time"] = ist_now().isoformat()
        return normalized

    @staticmethod
    def _normalize_value(value: Any) -> Any:
        if isinstance(value, datetime):
            return value.isoformat()
        if isinstance(value, date):
            return value.isoformat()
        if isinstance(value, Enum):
            return value.value
        if value is None:
            return ""
        if isinstance(value, Mapping) or isinstance(value, (list, tuple)):
            return json.dumps(value, default=str, sort_keys=True, separators=(",", ":"))
        return value

    def __enter__(self) -> "LiveCsvAuditLogger":
        self.start()
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close()