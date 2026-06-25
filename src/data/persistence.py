"""
SQLite persistence layer.

Two purposes:
    1. Backtest and Live Monitor form state — so sidebar values survive page navigation.
  2. Trade journal entries — structured trading notes with analysis fields.

Database is stored at data/algo_trade.db relative to the project root.
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Generator

_DB_PATH = Path("data/algo_trade.db")


@contextmanager
def _conn() -> Generator[sqlite3.Connection, None, None]:
    _DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(_DB_PATH), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    """Create tables if they don't exist. Safe to call on every startup."""
    with _conn() as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS settings (
                key        TEXT PRIMARY KEY,
                value      TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS journal_entries (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                trade_date   TEXT,
                symbol       TEXT,
                trade_type   TEXT  DEFAULT 'LONG',
                entry_price  REAL,
                exit_price   REAL,
                qty          INTEGER,
                pnl          REAL,
                exit_reason  TEXT,
                setup        TEXT,
                pre_analysis TEXT,
                emotions     TEXT,
                execution    TEXT,
                mistakes     TEXT,
                lessons      TEXT,
                rating       INTEGER DEFAULT 3,
                tags         TEXT,
                notes        TEXT,
                created_at   TEXT NOT NULL,
                updated_at   TEXT NOT NULL
            );
        """)


# ── Generic settings ──────────────────────────────────────────────────────────

def save_setting(key: str, value: Any) -> None:
    with _conn() as db:
        db.execute(
            "INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES (?,?,?)",
            (key, json.dumps(value, default=str), datetime.now().isoformat()),
        )


def load_setting(key: str, default: Any = None) -> Any:
    with _conn() as db:
        row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return json.loads(row["value"]) if row else default


# ── Journal entries ───────────────────────────────────────────────────────────

def save_journal_entry(entry: dict) -> int:
    now = datetime.now().isoformat()
    row = {k: v for k, v in entry.items() if v not in (None, "", [])}
    row["created_at"] = now
    row["updated_at"] = now
    cols = ", ".join(row.keys())
    placeholders = ", ".join("?" * len(row))
    with _conn() as db:
        cur = db.execute(
            f"INSERT INTO journal_entries ({cols}) VALUES ({placeholders})",
            list(row.values()),
        )
        return cur.lastrowid


def update_journal_entry(entry_id: int, entry: dict) -> None:
    updates = {k: v for k, v in entry.items() if k not in ("id", "created_at")}
    updates["updated_at"] = datetime.now().isoformat()
    sets = ", ".join(f"{k}=?" for k in updates)
    with _conn() as db:
        db.execute(
            f"UPDATE journal_entries SET {sets} WHERE id=?",
            [*updates.values(), entry_id],
        )


def delete_journal_entry(entry_id: int) -> None:
    with _conn() as db:
        db.execute("DELETE FROM journal_entries WHERE id=?", (entry_id,))


def load_journal_entries() -> list[dict]:
    with _conn() as db:
        rows = db.execute(
            "SELECT * FROM journal_entries ORDER BY trade_date DESC, id DESC"
        ).fetchall()
        return [dict(r) for r in rows]


def load_journal_entry(entry_id: int) -> dict | None:
    with _conn() as db:
        row = db.execute(
            "SELECT * FROM journal_entries WHERE id=?", (entry_id,)
        ).fetchone()
        return dict(row) if row else None
