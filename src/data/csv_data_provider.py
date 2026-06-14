"""
CSV / Parquet data provider — no broker dependency.
Use for backtesting with locally downloaded data.

Expected CSV columns (case-insensitive):
  date/timestamp, open, high, low, close, volume
  Optional: oi
"""
from __future__ import annotations

from src.core.logger import get_logger
from datetime import date
from pathlib import Path
from typing import Optional

import pandas as pd
import pytz

from src.data.base import MarketDataProvider
from src.core.exceptions import DataError

logger = get_logger(__name__)

IST = pytz.timezone("Asia/Kolkata")

_COL_ALIASES = {
    "date": "timestamp",
    "datetime": "timestamp",
    "vol": "volume",
}


def _normalise_columns(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    df.columns = [c.lower().strip() for c in df.columns]
    df.rename(columns=_COL_ALIASES, inplace=True)
    return df


def _parse_timestamp(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    ts = pd.to_datetime(df["timestamp"], infer_datetime_format=True)
    if ts.dt.tz is None:
        ts = ts.dt.tz_localize(IST)
    else:
        ts = ts.dt.tz_convert(IST)
    df["timestamp"] = ts
    return df.sort_values("timestamp").reset_index(drop=True)


class CsvDataProvider(MarketDataProvider):
    """
    Loads OHLCV data from a CSV or Parquet file.

    Usage:
        provider = CsvDataProvider("data/NIFTY_5min.csv")
        df = provider.get_historical_candles(256265, date(2025,1,1), date(2025,6,1))
    """

    def __init__(self, file_path: str) -> None:
        self.file_path = Path(file_path)
        if not self.file_path.exists():
            raise DataError(f"Data file not found: {file_path}")
        self._df: Optional[pd.DataFrame] = None

    def _load(self) -> pd.DataFrame:
        if self._df is not None:
            return self._df

        suffix = self.file_path.suffix.lower()
        logger.info("Loading data from {}", self.file_path)

        if suffix == ".parquet":
            raw = pd.read_parquet(self.file_path)
        else:
            raw = pd.read_csv(self.file_path)

        df = _normalise_columns(raw)

        required = {"timestamp", "open", "high", "low", "close", "volume"}
        missing = required - set(df.columns)
        if missing:
            raise DataError(f"Missing columns in {self.file_path.name}: {missing}")

        df = _parse_timestamp(df)
        for col in ["open", "high", "low", "close", "volume"]:
            df[col] = pd.to_numeric(df[col], errors="coerce")

        self._df = df
        logger.info("Loaded {} rows from {}", len(df), self.file_path.name)
        return self._df

    def get_historical_candles(
        self,
        instrument_token: int,
        from_date: date,
        to_date: date,
        interval: str = "5minute",
    ) -> pd.DataFrame:
        df = self._load()
        mask = (df["timestamp"].dt.date >= from_date) & (
            df["timestamp"].dt.date <= to_date
        )
        result = df[mask].copy().reset_index(drop=True)
        logger.info(
            "Filtered {} rows [{} → {}]", len(result), from_date, to_date
        )
        return result

    def get_instrument_token(self, symbol: str, exchange: str = "NSE") -> Optional[int]:
        # CSV provider doesn't resolve tokens — caller must supply one.
        logger.warning(
            "CsvDataProvider.get_instrument_token() always returns None. "
            "Pass instrument_token directly."
        )
        return None
