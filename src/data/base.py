"""
Abstract base for all data providers.
Strategy and engine depend on this interface, not on Kite or CSV specifics.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import date
from typing import Optional

import pandas as pd


class MarketDataProvider(ABC):
    """
    Interface every data provider must implement.
    All returned DataFrames must have columns:
      timestamp (datetime, tz-aware IST), open, high, low, close, volume
    """

    @abstractmethod
    def get_historical_candles(
        self,
        instrument_token: int,
        from_date: date,
        to_date: date,
        interval: str = "5minute",
    ) -> pd.DataFrame:
        """Return OHLCV candles for the given period."""

    @abstractmethod
    def get_instrument_token(self, symbol: str, exchange: str = "NSE") -> Optional[int]:
        """Resolve a symbol to its instrument token."""

    def get_live_tick(self, instrument_token: int) -> Optional[dict]:
        """
        Return the latest tick for a live instrument.
        Not required for offline providers; raises NotImplementedError by default.
        """
        raise NotImplementedError(f"{self.__class__.__name__} does not support live ticks")
