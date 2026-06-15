"""Closed-candle reconciliation for Paper/Live workers."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol

from src.core.time_utils import ist_now, to_ist


DEFAULT_RECONCILE_INTERVAL_SECONDS = 180


INTERVAL_MINUTES = {
    "minute": 1,
    "3minute": 3,
    "5minute": 5,
    "15minute": 15,
    "30minute": 30,
    "60minute": 60,
}


@dataclass(frozen=True, slots=True)
class LiveInstrument:
    instrument_token: int
    tradingsymbol: str
    exchange: str
    option_type: str = ""


@dataclass(frozen=True, slots=True)
class CandleReconcileResult:
    rows: list[dict[str, Any]]
    reconcile_time: datetime

    @property
    def candle_count(self) -> int:
        return len(self.rows)

    @property
    def last_candle_at(self) -> str:
        return max((str(row["timestamp"]) for row in self.rows), default="")


class HistoricalCandleClient(Protocol):
    def historical_data(
        self,
        instrument_token: int,
        from_date: datetime,
        to_date: datetime,
        interval: str,
        oi: bool = True,
    ) -> list[dict[str, Any]]:
        """Return Kite-compatible historical candle rows."""


def interval_minutes(interval: str) -> int:
    return INTERVAL_MINUTES.get(interval, 1)


def session_start_for_today(now: datetime) -> datetime:
    ist_time = to_ist(now)
    return ist_time.replace(hour=9, minute=15, second=0, microsecond=0)


def is_closed_candle(candle_time: datetime, interval: str, now: datetime) -> bool:
    return candle_time + timedelta(minutes=interval_minutes(interval)) <= to_ist(now)


def build_candle_rows(
    raw_candles: list[dict[str, Any]],
    instrument: LiveInstrument,
    interval: str,
    reconcile_time: datetime,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for raw in raw_candles:
        candle_time = raw.get("date")
        if not isinstance(candle_time, datetime):
            continue
        ts = to_ist(candle_time)
        if not is_closed_candle(ts, interval, reconcile_time):
            continue
        rows.append(
            {
                "reconcile_time": reconcile_time.isoformat(),
                "instrument_token": instrument.instrument_token,
                "symbol": instrument.tradingsymbol,
                "timestamp": ts.isoformat(),
                "open": float(raw.get("open") or 0.0),
                "high": float(raw.get("high") or 0.0),
                "low": float(raw.get("low") or 0.0),
                "close": float(raw.get("close") or 0.0),
                "volume": float(raw.get("volume") or 0.0),
                "oi": float(raw.get("oi") or 0.0),
            }
        )
    return rows


class HistoricalCandleReconciler:
    """Fetches and filters closed candles without knowing about KiteTicker or orders."""

    def __init__(self, candle_client: HistoricalCandleClient) -> None:
        self._client = candle_client

    def reconcile(
        self,
        instruments: list[LiveInstrument],
        interval: str,
        reconcile_time: datetime | None = None,
    ) -> CandleReconcileResult:
        current_time = reconcile_time or ist_now()
        from_dt = session_start_for_today(current_time)
        rows: list[dict[str, Any]] = []

        for instrument in instruments:
            raw_candles = self._client.historical_data(
                instrument_token=instrument.instrument_token,
                from_date=from_dt,
                to_date=current_time,
                interval=interval,
                oi=True,
            )
            rows.extend(build_candle_rows(raw_candles, instrument, interval, current_time))

        rows.sort(key=lambda row: (str(row["symbol"]), str(row["timestamp"])))
        return CandleReconcileResult(rows=rows, reconcile_time=current_time)