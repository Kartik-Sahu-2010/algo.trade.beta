"""
Standard (continuous) EMA — for reference and unit testing.
The strategy uses daily_reset_ema.py, not this module.
"""
from __future__ import annotations

import pandas as pd


def calculate_ema(series: pd.Series, length: int) -> pd.Series:
    """Standard Wilder/EMA: alpha = 2/(length+1), no resets."""
    if len(series) < length:
        return pd.Series([float("nan")] * len(series), index=series.index)
    return series.ewm(span=length, adjust=False).mean()
