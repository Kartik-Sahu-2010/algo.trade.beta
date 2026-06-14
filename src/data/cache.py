"""
Parquet-based local cache for historical candle data.
Avoids repeated API calls during backtesting iterations.
"""
from __future__ import annotations

import hashlib
from src.core.logger import get_logger
from datetime import date
from pathlib import Path
from typing import Optional

import pandas as pd

logger = get_logger(__name__)


class DataCache:
    def __init__(self, cache_dir: str = "data/cache") -> None:
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    def _key(
        self,
        instrument_token: int,
        from_date: date,
        to_date: date,
        interval: str,
    ) -> Path:
        raw = f"{instrument_token}_{from_date}_{to_date}_{interval}"
        h = hashlib.md5(raw.encode()).hexdigest()[:10]
        return self.cache_dir / f"{instrument_token}_{interval}_{h}.parquet"

    def get(
        self,
        instrument_token: int,
        from_date: date,
        to_date: date,
        interval: str,
    ) -> Optional[pd.DataFrame]:
        path = self._key(instrument_token, from_date, to_date, interval)
        if path.exists():
            logger.info("Cache hit: {}", path.name)
            return pd.read_parquet(path)
        return None

    def set(
        self,
        df: pd.DataFrame,
        instrument_token: int,
        from_date: date,
        to_date: date,
        interval: str,
    ) -> None:
        path = self._key(instrument_token, from_date, to_date, interval)
        df.to_parquet(path, index=False)
        logger.info("Cached {} rows → {}", len(df), path.name)

    def invalidate(
        self,
        instrument_token: int,
        from_date: date,
        to_date: date,
        interval: str,
    ) -> None:
        path = self._key(instrument_token, from_date, to_date, interval)
        if path.exists():
            path.unlink()
            logger.info("Cache invalidated: {}", path.name)
