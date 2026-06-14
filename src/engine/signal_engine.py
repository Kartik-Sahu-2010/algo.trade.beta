"""
Signal engine — wraps a strategy and pre-computed DataFrame.
Used for live/paper trading where candles arrive one at a time via WebSocket.
"""
from __future__ import annotations

from src.core.logger import get_logger
from typing import Optional

import pandas as pd

from src.strategies.base import BaseStrategy
from src.core.models import Signal

logger = get_logger(__name__)


class SignalEngine:
    """
    Maintains a rolling window of candles and calls strategy.on_candle()
    each time a new candle arrives.
    """

    def __init__(self, strategy: BaseStrategy, candles_with_indicators: pd.DataFrame) -> None:
        self.strategy = strategy
        self._df = candles_with_indicators.copy()
        self._position_size = 0

    def set_position_size(self, size: int) -> None:
        self._position_size = size

    def on_new_candle(self, new_candle: pd.Series) -> Optional[Signal]:
        """
        Append new_candle to the rolling DataFrame and call strategy.on_candle().
        new_candle must have all indicator columns pre-computed.
        """
        new_row = pd.DataFrame([new_candle])
        self._df = pd.concat([self._df, new_row], ignore_index=True)
        return self.strategy.on_candle(self._df, len(self._df) - 1, self._position_size)

    def get_dataframe(self) -> pd.DataFrame:
        return self._df.copy()
