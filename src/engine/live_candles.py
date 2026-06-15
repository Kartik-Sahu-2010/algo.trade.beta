"""Closed-candle reconciliation for Paper/Live workers."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol

from src.core.logger import get_logger
from src.core.time_utils import ist_now, session_start, to_ist
from src.engine.live_models import MarketTick

logger = get_logger(__name__)


DEFAULT_RECONCILE_INTERVAL_SECONDS = 180
DEFAULT_CANDLE_LOOKBACK_DAYS = 3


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
    tick_size: float = 0.05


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

    @property
    def first_candle_at(self) -> str:
        return min((str(row["timestamp"]) for row in self.rows), default="")


@dataclass(slots=True)
class _MutableSocketCandle:
    instrument: LiveInstrument
    start_time: datetime
    open: float
    high: float
    low: float
    close: float
    first_volume: float
    last_volume: float

    @classmethod
    def from_tick(cls, instrument: LiveInstrument, start_time: datetime, tick: MarketTick) -> "_MutableSocketCandle":
        price = float(tick.last_price)
        volume = float(tick.volume or 0.0)
        return cls(
            instrument=instrument,
            start_time=start_time,
            open=price,
            high=price,
            low=price,
            close=price,
            first_volume=volume,
            last_volume=volume,
        )

    def update(self, tick: MarketTick) -> None:
        price = float(tick.last_price)
        self.high = max(self.high, price)
        self.low = min(self.low, price)
        self.close = price
        self.last_volume = float(tick.volume or self.last_volume)

    def to_row(self, close_event_time: datetime) -> dict[str, Any]:
        volume = max(0.0, self.last_volume - self.first_volume)
        return {
            "reconcile_time": to_ist(close_event_time).isoformat(),
            "source": "WEBSOCKET_TICKS",
            "instrument_token": self.instrument.instrument_token,
            "symbol": self.instrument.tradingsymbol,
            "timestamp": self.start_time.isoformat(),
            "open": self.open,
            "high": self.high,
            "low": self.low,
            "close": self.close,
            "volume": volume,
            "oi": 0.0,
        }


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


def reconcile_interval_seconds(interval: str) -> int:
    return max(30, interval_minutes(interval) * 60)


def session_start_for_today(now: datetime) -> datetime:
    ist_time = to_ist(now)
    return session_start(ist_time.date())


def session_start_for_lookback(now: datetime, lookback_days: int = DEFAULT_CANDLE_LOOKBACK_DAYS) -> datetime:
    ist_time = to_ist(now)
    start_date = (ist_time - timedelta(days=max(0, lookback_days))).date()
    return session_start(start_date)


def candle_start_for_time(timestamp: datetime, interval: str) -> datetime:
    ist_time = to_ist(timestamp)
    start = session_start(ist_time.date())
    elapsed_minutes = max(0, int((ist_time - start).total_seconds() // 60))
    bucket_minutes = (elapsed_minutes // interval_minutes(interval)) * interval_minutes(interval)
    return start + timedelta(minutes=bucket_minutes)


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
                "source": "KITE_HISTORICAL_RECONCILE",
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
        lookback_days: int = DEFAULT_CANDLE_LOOKBACK_DAYS,
    ) -> CandleReconcileResult:
        current_time = reconcile_time or ist_now()
        from_dt = session_start_for_lookback(current_time, lookback_days)
        rows: list[dict[str, Any]] = []
        logger.debug(
            "Historical candle reconcile started instruments={} interval={} from={} to={} lookback_days={}",
            len(instruments),
            interval,
            from_dt.isoformat(),
            current_time.isoformat(),
            lookback_days,
        )

        for instrument in instruments:
            raw_candles = self._client.historical_data(
                instrument_token=instrument.instrument_token,
                from_date=from_dt,
                to_date=current_time,
                interval=interval,
                oi=True,
            )
            instrument_rows = build_candle_rows(raw_candles, instrument, interval, current_time)
            rows.extend(instrument_rows)
            logger.debug(
                "Historical candle reconcile instrument={} token={} raw_rows={} closed_rows={} last_closed={}",
                instrument.tradingsymbol,
                instrument.instrument_token,
                len(raw_candles),
                len(instrument_rows),
                max((str(row["timestamp"]) for row in instrument_rows), default=""),
            )

        rows.sort(key=lambda row: (str(row["symbol"]), str(row["timestamp"])))
        logger.info(
            "Historical candle reconcile completed rows={} first={} last={}",
            len(rows),
            min((str(row["timestamp"]) for row in rows), default=""),
            max((str(row["timestamp"]) for row in rows), default=""),
        )
        return CandleReconcileResult(rows=rows, reconcile_time=current_time)


class WebSocketCandleBuilder:
    """Builds closed OHLC candles from KiteTicker ticks without doing file I/O."""

    def __init__(self, instruments: list[LiveInstrument], interval: str) -> None:
        self._instruments = {instrument.instrument_token: instrument for instrument in instruments}
        self._interval = interval
        self._active: dict[int, _MutableSocketCandle] = {}
        logger.info(
            "WebSocket candle builder initialised interval={} instruments={}",
            interval,
            [instrument.tradingsymbol for instrument in instruments],
        )

    def update(self, tick: MarketTick) -> list[dict[str, Any]]:
        instrument = self._instruments.get(tick.instrument_token)
        if instrument is None or tick.last_price <= 0:
            logger.debug(
                "Socket candle tick ignored token={} symbol={} price={} known_instrument={}",
                tick.instrument_token,
                tick.symbol,
                tick.last_price,
                instrument is not None,
            )
            return []

        tick_time = to_ist(tick.timestamp)
        candle_start = candle_start_for_time(tick_time, self._interval)
        active = self._active.get(tick.instrument_token)

        if active is None:
            self._active[tick.instrument_token] = _MutableSocketCandle.from_tick(instrument, candle_start, tick)
            logger.debug(
                "Socket candle opened symbol={} token={} start={} price={}",
                instrument.tradingsymbol,
                instrument.instrument_token,
                candle_start.isoformat(),
                tick.last_price,
            )
            return []

        if candle_start < active.start_time:
            logger.debug(
                "Socket candle old tick ignored symbol={} tick_time={} active_start={}",
                tick.symbol,
                tick_time.isoformat(),
                active.start_time.isoformat(),
            )
            return []

        if candle_start == active.start_time:
            active.update(tick)
            return []

        closed_row = active.to_row(tick_time)
        self._active[tick.instrument_token] = _MutableSocketCandle.from_tick(instrument, candle_start, tick)
        logger.info(
            "Socket candle closed symbol={} token={} candle_time={} open={} high={} low={} close={} volume={} next_start={}",
            instrument.tradingsymbol,
            instrument.instrument_token,
            closed_row["timestamp"],
            closed_row["open"],
            closed_row["high"],
            closed_row["low"],
            closed_row["close"],
            closed_row["volume"],
            candle_start.isoformat(),
        )
        return [closed_row]