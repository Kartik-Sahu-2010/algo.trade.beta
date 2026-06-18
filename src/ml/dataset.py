"""
Feature engineering and triple-barrier labelling for the ML Lab.

From-scratch directional setup (long the option premium):
    entry  = close of the candidate candle
    stop   = lowest low of the last ``swing_window`` candles (incl. entry)
    risk   = entry - stop                       (must be > 0)
    target = entry + risk * rr                  (rr defaults to 3.0 → 1:3)

The label is resolved by walking *forward* from the candidate candle using
completed candles only, until a barrier is hit or the intraday force-exit time
is reached:
    1 (win)  → target touched before stop
    0 (loss) → stop touched first, or force-exit below entry

Same-candle stop/target conflicts follow the backtest fill policy
(CONSERVATIVE → stop wins). No feature for row i uses any data after row i, and
no label peeks past the candle that actually resolves it: this mirrors the
engine's lookahead-bias rules.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Optional

import numpy as np
import pandas as pd

from src.core.logger import get_logger
from src.data.resampler import resample_ohlcv
from src.ml.contracts import OptionContract, load_contract_frame

logger = get_logger(__name__)

SESSION_OPEN_MINUTES = 9 * 60 + 15  # 09:15 IST
SESSION_MINUTES = 375               # 09:15 → 15:30

FEATURE_COLUMNS: list[str] = [
    "ret_1", "ret_3", "ret_5", "ret_10",
    "ema_fast_dist", "ema_slow_dist", "ema_spread",
    "rsi_14", "atr_pct", "vol_14",
    "body", "upper_wick", "lower_wick",
    "tod", "dist_day_high", "dist_day_low",
    "mom_20", "consec_up",
]

_META_COLUMNS = [
    "token", "contract", "option_type", "strike", "timeframe",
    "timestamp", "date", "entry", "stop", "target", "risk",
    "exit_price", "exit_time", "bars_held", "pnl_per_unit", "exit_reason", "y",
]


@dataclass
class LabelParams:
    timeframe: str = "minute"          # "minute" or "3minute"
    fast_ema: int = 9
    slow_ema: int = 21
    swing_window: int = 5
    rr: float = 3.0
    force_exit_hour: int = 15
    force_exit_minute: int = 15
    fill_policy: str = "conservative"  # "conservative" | "optimistic"
    min_rows_per_contract: int = 120
    entry_filter: str = "breakout"     # "breakout" | "momentum" | "all"
    breakout_lookback: int = 10


# ──────────────────────────────────────────────────────────────────────────────
# Indicators (all causal)
# ──────────────────────────────────────────────────────────────────────────────
def _rsi(close: pd.Series, length: int = 14) -> pd.Series:
    delta = close.diff()
    gain = delta.clip(lower=0.0)
    loss = -delta.clip(upper=0.0)
    avg_gain = gain.ewm(alpha=1.0 / length, min_periods=length).mean()
    avg_loss = loss.ewm(alpha=1.0 / length, min_periods=length).mean()
    rs = avg_gain / avg_loss
    rsi = 100.0 - 100.0 / (1.0 + rs)
    # Standard convention for one-sided streaks (keeps warmup rows NaN):
    rsi = rsi.mask(avg_loss == 0.0, 100.0)   # no losses → 100
    rsi = rsi.mask(avg_gain == 0.0, 0.0)     # no gains  → 0
    return rsi


def _atr(df: pd.DataFrame, length: int = 14) -> pd.Series:
    prev_close = df["close"].shift(1)
    tr = pd.concat(
        [
            df["high"] - df["low"],
            (df["high"] - prev_close).abs(),
            (df["low"] - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    return tr.ewm(alpha=1.0 / length, min_periods=length).mean()


def add_features(df: pd.DataFrame, params: LabelParams) -> pd.DataFrame:
    """Append causal feature columns. ``df`` must be sorted by timestamp."""
    out = df.copy()
    close = out["close"]
    rng = (out["high"] - out["low"]).replace(0.0, np.nan)

    out["ret_1"] = close.pct_change(1)
    out["ret_3"] = close.pct_change(3)
    out["ret_5"] = close.pct_change(5)
    out["ret_10"] = close.pct_change(10)

    ema_fast = close.ewm(span=params.fast_ema, adjust=False, min_periods=params.fast_ema).mean()
    ema_slow = close.ewm(span=params.slow_ema, adjust=False, min_periods=params.slow_ema).mean()
    out["ema_fast_dist"] = (close - ema_fast) / close
    out["ema_slow_dist"] = (close - ema_slow) / close
    out["ema_spread"] = (ema_fast - ema_slow) / close

    out["rsi_14"] = _rsi(close, 14)
    out["atr_pct"] = _atr(out, 14) / close
    out["vol_14"] = out["ret_1"].rolling(14).std()

    out["body"] = (out["close"] - out["open"]) / rng
    out["upper_wick"] = (out["high"] - out[["open", "close"]].max(axis=1)) / rng
    out["lower_wick"] = (out[["open", "close"]].min(axis=1) - out["low"]) / rng

    local = out["timestamp"].dt.tz_convert("Asia/Kolkata")
    minutes = local.dt.hour * 60 + local.dt.minute - SESSION_OPEN_MINUTES
    out["tod"] = minutes / SESSION_MINUTES

    day = local.dt.date
    out["dist_day_high"] = (close - close.groupby(day).cummax()) / close
    out["dist_day_low"] = (close - close.groupby(day).cummin()) / close

    out["mom_20"] = close / close.rolling(20).mean() - 1.0

    up = (out["close"] > out["open"]).astype(int)
    grp = (up != up.shift()).cumsum()
    out["consec_up"] = up.groupby(grp).cumsum() * up

    return out


def _entry_eligibility(feat: pd.DataFrame, params: LabelParams) -> pd.Series:
    """
    Causal mask of candidate entry candles (from-scratch long setups).

    "breakout" — close makes a new high vs the prior ``breakout_lookback`` bars
                 (premium-expansion entries, where 1:3 longs can work).
    "momentum" — bullish candle trading above the fast EMA.
    "all"      — every candle (noisy; included for comparison).
    """
    mode = params.entry_filter.lower()
    if mode == "all":
        return pd.Series(True, index=feat.index)
    if mode == "momentum":
        return (feat["close"] > feat["open"]) & (feat["ema_fast_dist"] > 0)
    prior_high = feat["high"].rolling(params.breakout_lookback).max().shift(1)
    return feat["close"] > prior_high


# ──────────────────────────────────────────────────────────────────────────────
# Triple-barrier labelling
# ──────────────────────────────────────────────────────────────────────────────
def _label_day(
    o: np.ndarray, h: np.ndarray, low: np.ndarray, c: np.ndarray,
    eligible: np.ndarray,
    force_idx: int, swing: int, rr: float, conservative: bool,
):
    n = len(c)
    entry = np.full(n, np.nan)
    stop = np.full(n, np.nan)
    target = np.full(n, np.nan)
    exit_price = np.full(n, np.nan)
    exit_idx = np.full(n, -1, dtype=int)
    pnl = np.full(n, np.nan)
    reason = np.array(["" for _ in range(n)], dtype=object)
    y = np.full(n, np.nan)

    for i in range(n):
        if i >= force_idx:  # no forward candle to resolve the trade
            continue
        if not eligible[i]:
            continue
        e = c[i]
        s = low[max(0, i - swing + 1): i + 1].min()
        risk = e - s
        if risk <= 0:
            continue
        t = e + risk * rr

        resolved = False
        for j in range(i + 1, force_idx + 1):
            hit_stop = low[j] <= s
            hit_tgt = h[j] >= t
            if (hit_stop and hit_tgt and conservative) or (hit_stop and not hit_tgt):
                exit_price[i], reason[i], y[i], exit_idx[i] = s, "STOP", 0.0, j
                resolved = True
                break
            if hit_tgt:
                exit_price[i], reason[i], y[i], exit_idx[i] = t, "TARGET", 1.0, j
                resolved = True
                break
        if not resolved:
            fe = c[force_idx]
            exit_price[i], exit_idx[i] = fe, force_idx
            reason[i] = "FORCE_EXIT"
            y[i] = 1.0 if fe > e else 0.0

        entry[i], stop[i], target[i] = e, s, t
        pnl[i] = exit_price[i] - e

    return entry, stop, target, exit_price, exit_idx, pnl, reason, y


def build_contract_dataset(
    df: pd.DataFrame,
    contract: OptionContract,
    params: LabelParams,
) -> pd.DataFrame:
    """Features + labels for one contract at the requested timeframe."""
    if params.timeframe != "minute":
        df = resample_ohlcv(df, params.timeframe)
    df = df.sort_values("timestamp").reset_index(drop=True)
    if len(df) < params.min_rows_per_contract:
        return pd.DataFrame(columns=FEATURE_COLUMNS + _META_COLUMNS)

    feat = add_features(df, params)
    local = feat["timestamp"].dt.tz_convert("Asia/Kolkata")
    feat["date"] = local.dt.date
    feat["_eligible"] = _entry_eligibility(feat, params)
    force_cutoff = params.force_exit_hour * 60 + params.force_exit_minute
    conservative = params.fill_policy.lower() != "optimistic"

    parts: list[pd.DataFrame] = []
    for day, day_df in feat.groupby("date", sort=True):
        day_df = day_df.reset_index(drop=True)
        day_local = day_df["timestamp"].dt.tz_convert("Asia/Kolkata")
        day_minutes = day_local.dt.hour * 60 + day_local.dt.minute
        tradable = day_minutes < force_cutoff
        if not tradable.any():
            continue
        force_idx = int(np.where(tradable.values)[0].max())

        entry, stop, target, exit_price, exit_idx, pnl, reason, y = _label_day(
            day_df["open"].to_numpy(float),
            day_df["high"].to_numpy(float),
            day_df["low"].to_numpy(float),
            day_df["close"].to_numpy(float),
            day_df["_eligible"].to_numpy(bool),
            force_idx,
            params.swing_window,
            params.rr,
            conservative,
        )
        ts_values = day_df["timestamp"].to_numpy()
        exit_time = np.where(exit_idx >= 0, ts_values[exit_idx.clip(min=0)], np.datetime64("NaT"))
        block = day_df.copy()
        block["entry"] = entry
        block["stop"] = stop
        block["target"] = target
        block["exit_price"] = exit_price
        block["exit_time"] = pd.to_datetime(exit_time, utc=True).tz_convert("Asia/Kolkata")
        block["bars_held"] = np.where(exit_idx >= 0, exit_idx - np.arange(len(day_df)), np.nan)
        block["pnl_per_unit"] = pnl
        block["exit_reason"] = reason
        block["y"] = y
        block["risk"] = block["entry"] - block["stop"]
        parts.append(block)

    if not parts:
        return pd.DataFrame(columns=FEATURE_COLUMNS + _META_COLUMNS)

    full = pd.concat(parts, ignore_index=True)
    full["token"] = contract.token
    full["contract"] = contract.label
    full["option_type"] = contract.option_type
    full["strike"] = contract.strike
    full["timeframe"] = params.timeframe

    full = full.dropna(subset=FEATURE_COLUMNS + ["y"]).reset_index(drop=True)
    full["y"] = full["y"].astype(int)
    return full[FEATURE_COLUMNS + _META_COLUMNS]


def build_dataset(
    contracts: list[OptionContract],
    params: LabelParams,
    progress_cb: Optional[Callable[[int, int], None]] = None,
) -> pd.DataFrame:
    """Build the pooled labelled dataset across all contracts."""
    frames: list[pd.DataFrame] = []
    total = len(contracts)
    for idx, contract in enumerate(contracts):
        try:
            raw = load_contract_frame(contract)
            ds = build_contract_dataset(raw, contract, params)
            if not ds.empty:
                frames.append(ds)
        except Exception as exc:  # pragma: no cover - bad cache file
            logger.warning("Skipping contract {}: {}", contract.token, exc)
        if progress_cb:
            progress_cb(idx + 1, total)

    if not frames:
        return pd.DataFrame(columns=FEATURE_COLUMNS + _META_COLUMNS)

    pooled = pd.concat(frames, ignore_index=True)
    pooled = pooled.sort_values("timestamp").reset_index(drop=True)
    logger.info(
        "Built dataset: {} samples, {} contracts, win-rate {:.1%}",
        len(pooled), pooled["token"].nunique(), pooled["y"].mean(),
    )
    return pooled
