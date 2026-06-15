from __future__ import annotations

from datetime import date, datetime

import pandas as pd

import src.data.kite_data_provider as kite_data_provider
from src.data.kite_data_provider import KiteDataProvider
from src.core.time_utils import IST


class FakeCache:
    def __init__(self, cached: pd.DataFrame | None = None) -> None:
        self.cached = cached
        self.get_calls: list[tuple[int, date, date, str]] = []
        self.set_calls: list[tuple[int, date, date, str, int]] = []
        self.invalidate_calls: list[tuple[int, date, date, str]] = []

    def get(self, instrument_token: int, from_date: date, to_date: date, interval: str) -> pd.DataFrame | None:
        self.get_calls.append((instrument_token, from_date, to_date, interval))
        return self.cached

    def set(self, df: pd.DataFrame, instrument_token: int, from_date: date, to_date: date, interval: str) -> None:
        self.set_calls.append((instrument_token, from_date, to_date, interval, len(df)))

    def invalidate(self, instrument_token: int, from_date: date, to_date: date, interval: str) -> None:
        self.invalidate_calls.append((instrument_token, from_date, to_date, interval))


class FakeKiteHistoricalClient:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def historical_data(self, instrument_token, from_date, to_date, interval, oi=True):
        self.calls.append(
            {
                "instrument_token": instrument_token,
                "from_date": from_date,
                "to_date": to_date,
                "interval": interval,
                "oi": oi,
            }
        )
        return [
            {"date": IST.localize(datetime(2026, 6, 15, 9, 15)), "open": 100, "high": 105, "low": 99, "close": 104, "volume": 10, "oi": 1},
            {"date": IST.localize(datetime(2026, 6, 15, 9, 16)), "open": 104, "high": 106, "low": 103, "close": 105, "volume": 11, "oi": 2},
        ]


def _provider(cache: FakeCache, kite: FakeKiteHistoricalClient) -> KiteDataProvider:
    provider = object.__new__(KiteDataProvider)
    provider._cache = cache
    provider._kite = kite
    provider._instruments_df = None
    return provider


def test_historical_candles_bypass_cache_for_active_or_future_ist_date(monkeypatch):
    monkeypatch.setattr(kite_data_provider, "ist_now", lambda: IST.localize(datetime(2026, 6, 15, 12, 0)))

    for active_to_date in (date(2026, 6, 15), date(2026, 6, 16)):
        stale = pd.DataFrame(
            {
                "timestamp": [IST.localize(datetime(2026, 6, 15, 9, 15))],
                "open": [1],
                "high": [1],
                "low": [1],
                "close": [1],
                "volume": [1],
            }
        )
        cache = FakeCache(stale)
        kite = FakeKiteHistoricalClient()

        df = _provider(cache, kite).get_historical_candles(123, date(2026, 6, 15), active_to_date, "minute")

        assert cache.get_calls == []
        assert cache.invalidate_calls == [(123, date(2026, 6, 15), active_to_date, "minute")]
        assert cache.set_calls == []
        assert len(kite.calls) == 1
        assert len(df) == 2
        assert df["timestamp"].max() == IST.localize(datetime(2026, 6, 15, 9, 16))


def test_historical_candles_uses_cache_for_completed_date_range(monkeypatch):
    cached = pd.DataFrame(
        {
            "timestamp": [IST.localize(datetime(2026, 6, 14, 15, 29))],
            "open": [100],
            "high": [101],
            "low": [99],
            "close": [100],
            "volume": [10],
        }
    )
    cache = FakeCache(cached)
    kite = FakeKiteHistoricalClient()
    monkeypatch.setattr(kite_data_provider, "ist_now", lambda: IST.localize(datetime(2026, 6, 15, 12, 0)))

    df = _provider(cache, kite).get_historical_candles(123, date(2026, 6, 14), date(2026, 6, 14), "minute")

    assert cache.get_calls == [(123, date(2026, 6, 14), date(2026, 6, 14), "minute")]
    assert cache.invalidate_calls == []
    assert cache.set_calls == []
    assert kite.calls == []
    assert df.equals(cached)