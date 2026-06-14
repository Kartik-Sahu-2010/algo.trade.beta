"""
Daily-reset EMA — exactly matching Pine Script's behaviour.

Pine Script resets the EMA at the start of each trading day so that
bar 0 of each day's EMA equals that bar's close price.

Formula:
    alpha = 2 / (length + 1)
    first candle of day:  ema = close
    subsequent candles:   ema = alpha * close + (1 - alpha) * prev_ema

This is different from pandas ewm() which never resets.
"""
from __future__ import annotations

import pandas as pd
import pytz


def calculate_daily_reset_ema(
    df: pd.DataFrame,
    length: int,
    price_col: str = "close",
    date_col: str = "timestamp",
    timezone: str = "Asia/Kolkata",
) -> pd.Series:
    """
    Calculate a daily-reset EMA series aligned to df's index.

    Parameters
    ----------
    df        : DataFrame with at least `date_col` and `price_col` columns.
    length    : EMA period.
    price_col : Column to apply EMA on (default 'close').
    date_col  : Timestamp column (datetime, tz-aware or naive).
    timezone  : Timezone used to determine trading day boundaries.

    Returns
    -------
    pd.Series  with same index as df, dtype float.
    """
    alpha = 2.0 / (length + 1)
    tz = pytz.timezone(timezone)

    # Resolve the trading date for each row
    ts: pd.Series = df[date_col]
    if hasattr(ts, "dt"):
        if ts.dt.tz is None:
            ts_local = ts.dt.tz_localize(tz)
        else:
            ts_local = ts.dt.tz_convert(tz)
        dates = ts_local.dt.date
    else:
        # scalar fallback (shouldn't happen in normal usage)
        dates = ts.map(lambda x: x.astimezone(tz).date() if x.tzinfo else tz.localize(x).date())

    result = pd.Series(index=df.index, dtype=float, name=f"ema{length}")

    prices = df[price_col].values
    date_values = dates.values

    prev_ema: float = float("nan")
    prev_date = None

    for i in range(len(df)):
        close = float(prices[i])
        current_date = date_values[i]

        if current_date != prev_date:
            # First candle of a new trading day — EMA starts at close
            ema = close
            prev_date = current_date
        else:
            if prev_ema != prev_ema:  # NaN guard
                ema = close
            else:
                ema = alpha * close + (1.0 - alpha) * prev_ema

        result.iat[i] = ema
        prev_ema = ema

    return result


def add_daily_reset_emas(
    df: pd.DataFrame,
    fast_length: int = 20,
    slow_length: int = 50,
    price_col: str = "close",
    date_col: str = "timestamp",
    timezone: str = "Asia/Kolkata",
    overwrite: bool = False,
) -> pd.DataFrame:
    """
    Convenience wrapper: adds ema{fast} and ema{slow} columns to df.
    If overwrite=False (default), skips columns that already exist.
    This lets tests inject specific EMA values while real CSV data gets computed.
    """
    df = df.copy()
    fast_col = f"ema{fast_length}"
    slow_col = f"ema{slow_length}"

    if overwrite or fast_col not in df.columns:
        df[fast_col] = calculate_daily_reset_ema(
            df, fast_length, price_col, date_col, timezone
        )
    if overwrite or slow_col not in df.columns:
        df[slow_col] = calculate_daily_reset_ema(
            df, slow_length, price_col, date_col, timezone
        )
    return df
