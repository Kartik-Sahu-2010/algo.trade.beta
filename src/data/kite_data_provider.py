"""
Kite Connect data provider.
Reads credentials exclusively from environment variables (never hardcoded).
Caches downloaded data locally to parquet to avoid repeated API calls.
"""
from __future__ import annotations

from src.core.logger import get_logger
import time
from datetime import date, datetime, timedelta
from typing import Optional

import pandas as pd
import pytz

from src.data.base import MarketDataProvider
from src.data.cache import DataCache
from src.core.exceptions import DataError
from src.core.time_utils import ist_now

logger = get_logger(__name__)

IST = pytz.timezone("Asia/Kolkata")

# Kite max candles per request per interval
_MAX_DAYS_PER_REQUEST = {
    "minute": 60,
    "3minute": 100,
    "5minute": 100,
    "15minute": 200,
    "30minute": 200,
    "60minute": 400,
    "day": 2000,
}


class KiteDataProvider(MarketDataProvider):
    """
    Downloads historical candles from Kite Connect.
    Credentials must be set as environment variables:
        KITE_API_KEY, KITE_ACCESS_TOKEN
    """

    def __init__(
        self,
        api_key: str,
        access_token: str,
        cache: Optional[DataCache] = None,
    ) -> None:
        if not api_key or not access_token:
            raise DataError(
                "KITE_API_KEY and KITE_ACCESS_TOKEN must be set. "
                "Copy .env.example → .env and fill in your credentials."
            )
        try:
            from kiteconnect import KiteConnect  # type: ignore
        except ImportError as exc:
            raise DataError(
                "kiteconnect is not installed. Run: pip install kiteconnect"
            ) from exc

        self._kite = KiteConnect(api_key=api_key)
        self._kite.set_access_token(access_token)
        self._cache = cache or DataCache()
        self._instruments_df: Optional[pd.DataFrame] = None

    def _fetch_chunk(
        self,
        instrument_token: int,
        from_dt: datetime,
        to_dt: datetime,
        interval: str,
    ) -> pd.DataFrame:
        """Fetch one date-chunk from Kite and convert to standard format."""
        logger.debug(
            "Fetching {} {} [{} → {}]",
            instrument_token,
            interval,
            from_dt.date(),
            to_dt.date(),
        )
        try:
            raw = self._kite.historical_data(
                instrument_token=instrument_token,
                from_date=from_dt,
                to_date=to_dt,
                interval=interval,
                oi=True,
            )
        except Exception as exc:
            raise DataError(f"Kite API error: {exc}") from exc

        if not raw:
            return pd.DataFrame()

        df = pd.DataFrame(raw)
        df.rename(
            columns={
                "date": "timestamp",
                "open": "open",
                "high": "high",
                "low": "low",
                "close": "close",
                "volume": "volume",
                "oi": "oi",
            },
            inplace=True,
        )

        ts = pd.to_datetime(df["timestamp"])
        if ts.dt.tz is None:
            ts = ts.dt.tz_localize(IST)
        else:
            ts = ts.dt.tz_convert(IST)
        df["timestamp"] = ts

        return df

    def get_historical_candles(
        self,
        instrument_token: int,
        from_date: date,
        to_date: date,
        interval: str = "5minute",
    ) -> pd.DataFrame:
        active_range = to_date >= ist_now().date()
        if active_range:
            self._cache.invalidate(instrument_token, from_date, to_date, interval)
            logger.info(
                "Bypassing historical cache for active range token {} [{} → {}]",
                instrument_token,
                from_date,
                to_date,
            )
        else:
            cached = self._cache.get(instrument_token, from_date, to_date, interval)
            if cached is not None:
                return cached

        # Chunked download to stay within Kite's per-request limits
        max_days = _MAX_DAYS_PER_REQUEST.get(interval, 60)
        chunks: list[pd.DataFrame] = []
        current_from = datetime.combine(from_date, datetime.min.time())
        end_dt = datetime.combine(to_date, datetime.max.time().replace(microsecond=0))

        while current_from <= end_dt:
            current_to = min(current_from + timedelta(days=max_days - 1), end_dt)
            chunk = self._fetch_chunk(
                instrument_token,
                current_from,
                current_to,
                interval,
            )
            if not chunk.empty:
                chunks.append(chunk)
            current_from = current_to + timedelta(days=1)
            time.sleep(0.35)  # Kite rate-limit courtesy delay

        if not chunks:
            logger.warning("No data returned for token {}", instrument_token)
            return pd.DataFrame()

        df = pd.concat(chunks, ignore_index=True)
        df.sort_values("timestamp", inplace=True)
        df.drop_duplicates(subset=["timestamp"], inplace=True)
        df.reset_index(drop=True, inplace=True)

        if active_range:
            logger.info(
                "Skipped cache write for active range token {} [{} → {}]",
                instrument_token,
                from_date,
                to_date,
            )
        else:
            self._cache.set(df, instrument_token, from_date, to_date, interval)
        logger.info(
            "Downloaded {} rows for token {} [{} → {}]",
            len(df),
            instrument_token,
            from_date,
            to_date,
        )
        return df

    def _load_instruments(self) -> pd.DataFrame:
        if self._instruments_df is None:
            logger.info("Fetching Kite instruments list…")
            self._instruments_df = pd.DataFrame(self._kite.instruments("NSE"))
        return self._instruments_df

    def get_instrument_token(self, symbol: str, exchange: str = "NSE") -> Optional[int]:
        instruments = self._load_instruments()
        mask = (instruments["tradingsymbol"] == symbol.upper()) & (
            instruments["exchange"] == exchange.upper()
        )
        matches = instruments[mask]
        if matches.empty:
            logger.warning("Symbol {} not found on {}", symbol, exchange)
            return None
        token = int(matches.iloc[0]["instrument_token"])
        logger.info("Resolved {}/{} → token {}", symbol, exchange, token)
        return token
