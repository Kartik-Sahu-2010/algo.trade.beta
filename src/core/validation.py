"""
Input validation helpers — used at system boundaries (UI, data ingestion).
Do NOT call these inside the hot backtest loop; validate once at the entry point.
"""
from __future__ import annotations

from datetime import datetime
from typing import Optional

import pandas as pd

from src.core.exceptions import ConfigurationError, InsufficientDataError


REQUIRED_OHLCV_COLS = {"timestamp", "open", "high", "low", "close", "volume"}


def validate_ohlcv_dataframe(df: pd.DataFrame, min_rows: int = 2) -> None:
    """Raise if the dataframe is missing columns or has too few rows."""
    missing = REQUIRED_OHLCV_COLS - set(df.columns)
    if missing:
        raise ConfigurationError(f"DataFrame missing required columns: {missing}")
    if len(df) < min_rows:
        raise InsufficientDataError(
            f"Need at least {min_rows} candles, got {len(df)}"
        )
    if df["close"].isna().any():
        raise ConfigurationError("DataFrame has NaN values in 'close' column")


def validate_price(price: float, label: str = "price") -> None:
    if price is None or price != price:  # NaN check
        raise ConfigurationError(f"{label} is NaN")
    if price <= 0:
        raise ConfigurationError(f"{label} must be > 0, got {price}")


def validate_stop_loss_and_target(
    entry: float, stop_loss: float, target: float, side: str = "BUY"
) -> None:
    if side == "BUY":
        if stop_loss >= entry:
            raise ConfigurationError(
                f"Stop loss ({stop_loss}) must be below entry ({entry}) for BUY"
            )
        if target <= entry:
            raise ConfigurationError(
                f"Target ({target}) must be above entry ({entry}) for BUY"
            )
    else:
        if stop_loss <= entry:
            raise ConfigurationError(
                f"Stop loss ({stop_loss}) must be above entry ({entry}) for SELL"
            )
        if target >= entry:
            raise ConfigurationError(
                f"Target ({target}) must be below entry ({entry}) for SELL"
            )
