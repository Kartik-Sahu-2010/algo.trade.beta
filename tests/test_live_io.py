from __future__ import annotations

import csv
import json

from src.engine.live_io import QueuedCsvAppendWriter, QueuedCsvSnapshotWriter, QueuedJsonSnapshotWriter


def test_queued_json_snapshot_writer_flushes_latest_payload_on_close(tmp_path):
    path = tmp_path / "status.json"
    writer = QueuedJsonSnapshotWriter(path)

    writer.write({"status": "RUNNING", "tick_count": 2})
    writer.close()

    assert json.loads(path.read_text()) == {"status": "RUNNING", "tick_count": 2}


def test_queued_csv_append_writer_writes_header_and_rows_on_close(tmp_path):
    path = tmp_path / "ticks.csv"
    writer = QueuedCsvAppendWriter(path, ["event_time", "symbol", "last_price"])

    writer.write({"event_time": "2026-06-15T09:15:00+05:30", "symbol": "NIFTY", "last_price": 100})
    writer.write({"event_time": "2026-06-15T09:15:01+05:30", "symbol": "NIFTY", "last_price": 101})
    writer.close()

    with path.open() as handle:
        rows = list(csv.DictReader(handle))

    assert [row["last_price"] for row in rows] == ["100", "101"]


def test_queued_csv_snapshot_writer_replaces_snapshot_on_close(tmp_path):
    path = tmp_path / "candles.csv"
    writer = QueuedCsvSnapshotWriter(path, ["timestamp", "symbol", "close"])

    writer.write_snapshot([{"timestamp": "09:15", "symbol": "CE", "close": 100}])
    writer.write_snapshot([{"timestamp": "09:18", "symbol": "CE", "close": 105}])
    writer.close()

    with path.open() as handle:
        rows = list(csv.DictReader(handle))

    assert rows == [{"timestamp": "09:18", "symbol": "CE", "close": "105"}]
