from __future__ import annotations

import csv
from datetime import date

from src.engine.live_audit import LiveCsvAuditLogger, ORDER_COLUMNS


def test_live_audit_upgrades_existing_order_csv_schema(tmp_path):
    day_dir = tmp_path / "2026-06-15"
    day_dir.mkdir()
    path = day_dir / "order_audit_2026-06-15.csv"
    with path.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=["event_time", "session_id", "mode", "order_role", "order_id"])
        writer.writeheader()
        writer.writerow(
            {
                "event_time": "2026-06-15T09:15:00+05:30",
                "session_id": "OLDSESSION",
                "mode": "PAPER",
                "order_role": "ENTRY",
                "order_id": "OLD-1",
            }
        )

    audit = LiveCsvAuditLogger(tmp_path, trading_day=date(2026, 6, 15), async_write=False)
    audit.log_order(
        {
            "session_id": "NEWSESSION",
            "mode": "PAPER",
            "order_role": "ENTRY",
            "order_id": "NEW-1",
            "symbol": "NIFTY26JUN25000CE",
            "strategy_entry": 155.0,
            "entry_cap": 156.5,
            "stop_loss": 145.0,
            "target_price": 185.0,
        }
    )

    with path.open() as handle:
        rows = list(csv.DictReader(handle))

    assert rows[0]["order_id"] == "OLD-1"
    assert rows[0]["strategy_entry"] == ""
    assert rows[1]["order_id"] == "NEW-1"
    assert rows[1]["strategy_entry"] == "155.0"
    assert list(rows[1].keys()) == ORDER_COLUMNS
    assert list(day_dir.glob("order_audit_2026-06-15.schema-*.bak"))
