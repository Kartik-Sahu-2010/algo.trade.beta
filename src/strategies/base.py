"""
Abstract base class for all trading strategies.
The backtest engine only depends on this interface (Dependency Inversion principle).
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Optional

import pandas as pd

from src.core.models import Signal


class BaseStrategy(ABC):
    """
    Every strategy must implement on_candle() and can optionally implement
    on_new_day() for daily resets.

    The engine passes a *slice* of the DataFrame ending at the current candle —
    the strategy must never look beyond index -1 of its input slice.
    """

    @abstractmethod
    def on_candle(
        self,
        candles: pd.DataFrame,
        current_idx: int,
        position_size: int = 0,
    ) -> Optional[Signal]:
        """
        Process one candle and optionally return a Signal.

        Parameters
        ----------
        candles      : Full DataFrame with indicators pre-computed up to current_idx.
        current_idx  : The index of the current (latest) candle. Do not access
                       indices > current_idx (lookahead bias).
        position_size: Current open position size (0 = flat).

        Returns
        -------
        Signal if action is needed, else None.
        """

    def reset(self) -> None:
        """Called by the engine at the start of each backtest run."""

    @property
    def name(self) -> str:
        return self.__class__.__name__
