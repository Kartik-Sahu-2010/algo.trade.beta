"""
Resample candles from a lower to higher timeframe.
E.g., 1-minute candles → 5-minute candles.
"""
from __future__ import annotations

import pandas as pd

_TIMEFRAME_MAP = {
    "minute": "1min",
    "3minute": "3min",
    "5minute": "5min",
    "15minute": "15min",
    "30minute": "30min",
    "60minute": "60min",
    "day": "1D",
}


def resample_ohlcv(df: pd.DataFrame, target_interval: str) -> pd.DataFrame:
    """
    Resample a minute-level OHLCV DataFrame to a coarser interval.

    Parameters
    ----------
    df              : DataFrame with columns [timestamp, open, high, low, close, volume].
    target_interval : Kite-style interval string e.g. '5minute'.

    Returns
    -------
    Resampled DataFrame sorted by timestamp with NaN rows dropped.
    """
    freq = _TIMEFRAME_MAP.get(target_interval, target_interval)
    df = df.copy()
    df = df.set_index("timestamp")

    agg = {
        "open": "first",
        "high": "max",
        "low": "min",
        "close": "last",
        "volume": "sum",
    }
    if "oi" in df.columns:
        agg["oi"] = "last"

    resampled = df.resample(freq, label="left", closed="left").agg(agg)
    resampled = resampled.dropna(subset=["close"])
    resampled = resampled.reset_index()
    return resampled
