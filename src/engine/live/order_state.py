"""Persistent idempotency state for live order orchestration."""
from __future__ import annotations

import json
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any, Mapping

from src.core.logger import get_logger

logger = get_logger(__name__)


class LiveOrderStateStore:
    """Tiny JSON store for idempotent live order orchestration."""

    def __init__(self, path: str | Path | None) -> None:
        self.path = Path(path) if path else None
        self._memory: dict[str, Any] = {"signals": {}}

    def read(self) -> dict[str, Any]:
        if self.path is None:
            return self._memory
        if not self.path.exists():
            return {"signals": {}}
        try:
            with self.path.open() as handle:
                data = json.load(handle)
        except Exception:
            logger.exception("Live order state read failed path={}", self.path)
            return {"signals": {}}
        if not isinstance(data, dict):
            return {"signals": {}}
        data.setdefault("signals", {})
        return data

    def record(self, key: str, updates: Mapping[str, Any]) -> dict[str, Any]:
        data = self.read()
        signals = data.setdefault("signals", {})
        record = signals.setdefault(key, {})
        record.update({name: self._json_value(value) for name, value in updates.items()})
        self.write(data)
        return dict(record)

    def update_by_order_id(self, order_id: str, updates: Mapping[str, Any]) -> None:
        """Patch any persisted signal record matching ``order_id`` (e.g. mark a
        resting order CANCELLED/COMPLETE after the fact). Order records are written
        once at placement, so without this the local state file keeps the stale
        placement status even after the order reaches a terminal state."""
        if not order_id:
            return
        data = self.read()
        signals = data.get("signals", {})
        changed = False
        for record in signals.values():
            if str(record.get("order_id")) == str(order_id):
                record.update({name: self._json_value(value) for name, value in updates.items()})
                changed = True
        if changed:
            self.write(data)

    def get(self, key: str) -> dict[str, Any]:
        return dict(self.read().get("signals", {}).get(key, {}))

    def write(self, data: Mapping[str, Any]) -> None:
        if self.path is None:
            self._memory = dict(data)
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_suffix(".tmp")
        tmp_path.write_text(json.dumps(data, indent=2, sort_keys=True, default=str))
        tmp_path.replace(self.path)

    @staticmethod
    def _json_value(value: Any) -> Any:
        if isinstance(value, datetime):
            return value.isoformat()
        if isinstance(value, Enum):
            return value.value
        return value