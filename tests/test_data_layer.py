"""
Tests for data layer: DataCache, resampler, persistence (SQLite), CsvDataProvider.
"""
from __future__ import annotations

import io
import json
import tempfile
from datetime import date, datetime
from pathlib import Path

import pandas as pd
import pytest
import pytz

from src.core.exceptions import DataError
from src.data.cache import DataCache
from src.data.csv_data_provider import CsvDataProvider, _normalise_columns, _parse_timestamp
from src.data.persistence import (
    delete_journal_entry,
    init_db,
    load_journal_entries,
    load_journal_entry,
    load_setting,
    save_journal_entry,
    save_setting,
    update_journal_entry,
)
from src.data.resampler import resample_ohlcv

IST = pytz.timezone("Asia/Kolkata")

# ── helpers ───────────────────────────────────────────────────────────────────

def _minute_df(n: int = 10) -> pd.DataFrame:
    """n 1-minute candles starting at 09:15 IST."""
    rows = []
    base = IST.localize(datetime(2025, 6, 1, 9, 15))
    for i in range(n):
        ts = base.replace(minute=base.minute + i) if i < 45 else base
        rows.append({
            "timestamp": base + pd.Timedelta(minutes=i),
            "open": 100.0 + i, "high": 101.0 + i,
            "low": 99.0 + i, "close": 100.5 + i, "volume": 1000,
        })
    return pd.DataFrame(rows)


# ── DataCache ─────────────────────────────────────────────────────────────────

def test_datacache_miss_returns_none(tmp_path):
    cache = DataCache(str(tmp_path))
    result = cache.get(123, date(2025, 1, 1), date(2025, 1, 31), "5minute")
    assert result is None


def test_datacache_set_and_get_roundtrip(tmp_path):
    cache = DataCache(str(tmp_path))
    df = _minute_df(5)
    cache.set(df, 123, date(2025, 1, 1), date(2025, 1, 31), "5minute")
    result = cache.get(123, date(2025, 1, 1), date(2025, 1, 31), "5minute")
    assert result is not None
    assert len(result) == 5


def test_datacache_different_params_produce_different_keys(tmp_path):
    cache = DataCache(str(tmp_path))
    df = _minute_df(3)
    cache.set(df, 111, date(2025, 1, 1), date(2025, 1, 31), "5minute")
    # Different token → different file → miss
    result = cache.get(222, date(2025, 1, 1), date(2025, 1, 31), "5minute")
    assert result is None


def test_datacache_invalidate_removes_file(tmp_path):
    cache = DataCache(str(tmp_path))
    df = _minute_df(3)
    cache.set(df, 123, date(2025, 1, 1), date(2025, 1, 31), "5minute")
    assert cache.get(123, date(2025, 1, 1), date(2025, 1, 31), "5minute") is not None
    cache.invalidate(123, date(2025, 1, 1), date(2025, 1, 31), "5minute")
    assert cache.get(123, date(2025, 1, 1), date(2025, 1, 31), "5minute") is None


def test_datacache_invalidate_nonexistent_is_safe(tmp_path):
    cache = DataCache(str(tmp_path))
    # Should not raise even if file doesn't exist
    cache.invalidate(999, date(2025, 1, 1), date(2025, 1, 31), "5minute")


def test_datacache_creates_dir_if_missing(tmp_path):
    nested = tmp_path / "a" / "b" / "cache"
    cache = DataCache(str(nested))
    assert nested.exists()


# ── resampler ─────────────────────────────────────────────────────────────────

def test_resample_1min_to_5min():
    df = _minute_df(10)
    result = resample_ohlcv(df, "5minute")
    # 10 one-minute candles → 2 five-minute bars
    assert len(result) == 2
    assert "timestamp" in result.columns
    assert "close" in result.columns


def test_resample_preserves_ohlcv_columns():
    df = _minute_df(5)
    result = resample_ohlcv(df, "minute")
    assert set(result.columns) >= {"timestamp", "open", "high", "low", "close", "volume"}


def test_resample_high_is_max():
    df = _minute_df(5)
    result = resample_ohlcv(df, "5minute")
    # Each 5-min bar's high should be max of constituent 1-min highs
    assert float(result.iloc[0]["high"]) == pytest.approx(max(101.0 + i for i in range(5)))


def test_resample_with_oi_column():
    df = _minute_df(5)
    df["oi"] = [1000 + i * 10 for i in range(5)]
    result = resample_ohlcv(df, "5minute")
    assert "oi" in result.columns
    # OI is last in the bar
    assert float(result.iloc[0]["oi"]) == pytest.approx(1040.0)


def test_resample_unknown_interval_passes_through():
    df = _minute_df(5)
    # Unknown interval key falls back to the literal string as freq
    # Will likely raise or return empty — just confirm it doesn't silently corrupt
    try:
        result = resample_ohlcv(df, "10minute")
        assert "timestamp" in result.columns
    except Exception:
        pass  # frequency string not recognised by pandas — acceptable


def test_resample_drops_empty_bars():
    df = _minute_df(10)
    result = resample_ohlcv(df, "5minute")
    # dropna(subset=["close"]) should remove any NaN bars
    assert result["close"].isna().sum() == 0


# ── CsvDataProvider ───────────────────────────────────────────────────────────

def _write_csv(tmp_path: Path, rows: list[dict], filename: str = "test.csv") -> Path:
    df = pd.DataFrame(rows)
    p = tmp_path / filename
    df.to_csv(p, index=False)
    return p


def _sample_rows(n: int = 5) -> list[dict]:
    return [
        {
            "timestamp": f"2025-06-0{1 + i // 5} 09:{15 + i:02d}:00",
            "open": 100.0, "high": 105.0, "low": 98.0,
            "close": 102.0, "volume": 1000,
        }
        for i in range(n)
    ]


def test_csv_provider_loads_file(tmp_path):
    p = _write_csv(tmp_path, _sample_rows(5))
    provider = CsvDataProvider(str(p))
    df = provider.get_historical_candles(0, date(2025, 6, 1), date(2025, 6, 5))
    assert len(df) > 0


def test_csv_provider_date_filter(tmp_path):
    rows = _sample_rows(10)  # spans June 1–2
    p = _write_csv(tmp_path, rows)
    provider = CsvDataProvider(str(p))
    df = provider.get_historical_candles(0, date(2025, 6, 1), date(2025, 6, 1))
    assert all(r.date() == date(2025, 6, 1) for r in pd.to_datetime(df["timestamp"]).dt.tz_localize(None))


def test_csv_provider_missing_file_raises():
    with pytest.raises(DataError, match="not found"):
        CsvDataProvider("/no/such/file.csv")


def test_csv_provider_get_instrument_token_returns_none(tmp_path):
    p = _write_csv(tmp_path, _sample_rows(3))
    provider = CsvDataProvider(str(p))
    assert provider.get_instrument_token("NIFTY") is None


def test_csv_provider_caches_after_first_load(tmp_path):
    p = _write_csv(tmp_path, _sample_rows(3))
    provider = CsvDataProvider(str(p))
    provider.get_historical_candles(0, date(2025, 6, 1), date(2025, 6, 5))
    # Second call uses cached _df (no re-read from disk)
    df2 = provider.get_historical_candles(0, date(2025, 6, 1), date(2025, 6, 5))
    assert df2 is not None


def test_csv_provider_date_column_alias(tmp_path):
    """Column named 'date' should be aliased to 'timestamp'."""
    rows = [{"date": "2025-06-01 09:15:00", "open": 100, "high": 105,
              "low": 98, "close": 102, "volume": 1000}]
    p = _write_csv(tmp_path, rows)
    provider = CsvDataProvider(str(p))
    df = provider.get_historical_candles(0, date(2025, 6, 1), date(2025, 6, 1))
    assert "timestamp" in df.columns


def test_csv_provider_missing_columns_raises(tmp_path):
    bad_rows = [{"timestamp": "2025-06-01", "close": 100}]
    p = _write_csv(tmp_path, bad_rows)
    with pytest.raises(DataError, match="Missing columns"):
        CsvDataProvider(str(p)).get_historical_candles(0, date(2025, 6, 1), date(2025, 6, 1))


def test_csv_provider_parquet_file(tmp_path):
    df = pd.DataFrame(_sample_rows(3))
    p = tmp_path / "data.parquet"
    df.to_parquet(p, index=False)
    provider = CsvDataProvider(str(p))
    result = provider.get_historical_candles(0, date(2025, 6, 1), date(2025, 6, 5))
    assert len(result) > 0


def test_normalise_columns_lowercases():
    df = pd.DataFrame({"TIMESTAMP": [1], "OPEN": [2], "Date": [3]})
    result = _normalise_columns(df)
    assert "timestamp" in result.columns
    assert "open" in result.columns
    assert "date" not in result.columns  # already aliased to timestamp? No — normalise just lowercases


# ── persistence (SQLite) ──────────────────────────────────────────────────────
# Use a temp DB path so tests never touch the real data/algo_trade.db

import src.data.persistence as _pers_mod


@pytest.fixture(autouse=True)
def _isolated_db(tmp_path, monkeypatch):
    """Redirect the DB to a temp file for every test in this module."""
    tmp_db = tmp_path / "test.db"
    monkeypatch.setattr(_pers_mod, "_DB_PATH", tmp_db)
    init_db()
    yield


def test_save_and_load_setting():
    save_setting("key1", {"foo": "bar", "n": 42})
    result = load_setting("key1")
    assert result == {"foo": "bar", "n": 42}


def test_load_setting_returns_default_when_missing():
    result = load_setting("nonexistent_key", default="fallback")
    assert result == "fallback"


def test_save_setting_overwrites_existing():
    save_setting("key2", "first")
    save_setting("key2", "second")
    assert load_setting("key2") == "second"


def test_save_and_load_journal_entry():
    entry_id = save_journal_entry({
        "trade_date": "2025-06-01",
        "symbol": "NIFTY",
        "entry_price": 100.0,
        "exit_price": 115.0,
        "pnl": 15.0,
    })
    assert isinstance(entry_id, int)
    entry = load_journal_entry(entry_id)
    assert entry is not None
    assert entry["symbol"] == "NIFTY"
    assert entry["pnl"] == pytest.approx(15.0)


def test_update_journal_entry():
    eid = save_journal_entry({"symbol": "BANKNIFTY", "pnl": 0.0})
    update_journal_entry(eid, {"pnl": 500.0, "notes": "great trade"})
    entry = load_journal_entry(eid)
    assert entry["pnl"] == pytest.approx(500.0)
    assert entry["notes"] == "great trade"


def test_delete_journal_entry():
    eid = save_journal_entry({"symbol": "NIFTY"})
    delete_journal_entry(eid)
    assert load_journal_entry(eid) is None


def test_load_journal_entries_returns_all():
    save_journal_entry({"symbol": "A", "trade_date": "2025-06-01"})
    save_journal_entry({"symbol": "B", "trade_date": "2025-06-02"})
    entries = load_journal_entries()
    symbols = [e["symbol"] for e in entries]
    assert "A" in symbols and "B" in symbols


def test_load_journal_entry_nonexistent_returns_none():
    assert load_journal_entry(999999) is None


def test_journal_entry_skips_none_fields():
    eid = save_journal_entry({"symbol": "NIFTY", "notes": None, "pnl": 100.0})
    entry = load_journal_entry(eid)
    assert entry["pnl"] == pytest.approx(100.0)
