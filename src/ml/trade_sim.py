"""
Turn model probabilities into a realistic trade sequence and score it.

A candidate sample is only *taken* when the model's win probability clears the
decision threshold. To avoid the autocorrelation that would inflate results if
every overlapping candle were counted, trades are sequenced **non-overlapping
per contract per day**: once a trade is open on a contract, later candidates on
that same contract/day are skipped until it resolves. (Different contracts may
be held concurrently — one unit each.)

All P&L is expressed in option *points* (premium points per unit); the UI
multiplies by lot size × quantity for rupees. Sharpe / profit factor /
drawdown are scale-invariant.
"""
from __future__ import annotations

import math

import numpy as np
import pandas as pd

TRADE_COLUMNS = [
    "token", "contract", "option_type", "timestamp", "exit_time",
    "entry", "stop", "target", "exit_price", "risk",
    "pnl_per_unit", "exit_reason", "proba", "y",
]


def simulate(samples: pd.DataFrame, proba: np.ndarray, threshold: float) -> pd.DataFrame:
    """Sequential non-overlapping trades for samples whose proba ≥ threshold."""
    if samples.empty:
        return pd.DataFrame(columns=TRADE_COLUMNS)

    work = samples.copy()
    work["proba"] = proba
    work = work.sort_values(["token", "timestamp"]).reset_index(drop=True)

    taken: list[int] = []
    for _, grp in work.groupby(["token", "date"], sort=False):
        open_until: pd.Timestamp | None = None
        for idx, row in grp.iterrows():
            if open_until is not None and row["timestamp"] < open_until:
                continue  # still in a trade on this contract
            if row["proba"] >= threshold:
                taken.append(idx)
                open_until = row["exit_time"]

    trades = work.loc[taken].sort_values("timestamp").reset_index(drop=True)
    return trades[TRADE_COLUMNS]


def trade_metrics(trades: pd.DataFrame) -> dict[str, float]:
    """Trading metrics in option points (P&L, win rate, Sharpe, drawdown, PF)."""
    n = len(trades)
    if n == 0:
        return {
            "n_trades": 0, "win_rate": 0.0, "total_points": 0.0, "avg_points": 0.0,
            "profit_factor": 0.0, "sharpe": 0.0, "max_drawdown_points": 0.0,
            "expectancy": 0.0, "avg_win": 0.0, "avg_loss": 0.0,
        }

    pnl = trades["pnl_per_unit"].to_numpy(float)
    wins = pnl[pnl > 0]
    losses = pnl[pnl <= 0]
    gross_profit = float(wins.sum())
    gross_loss = float(-losses.sum())

    equity = np.cumsum(pnl)
    peak = np.maximum.accumulate(equity)
    max_dd = float((peak - equity).max()) if n else 0.0

    std = pnl.std()
    sharpe = float(pnl.mean() / std * math.sqrt(252)) if std > 0 else 0.0

    win_rate = float((pnl > 0).mean())
    avg_win = float(wins.mean()) if wins.size else 0.0
    avg_loss = float(-losses.mean()) if losses.size else 0.0

    return {
        "n_trades": int(n),
        "win_rate": win_rate,
        "total_points": float(pnl.sum()),
        "avg_points": float(pnl.mean()),
        "profit_factor": (gross_profit / gross_loss) if gross_loss > 0 else float("inf"),
        "sharpe": sharpe,
        "max_drawdown_points": max_dd,
        "expectancy": win_rate * avg_win - (1 - win_rate) * avg_loss,
        "avg_win": avg_win,
        "avg_loss": avg_loss,
    }


def tune_threshold(
    val: pd.DataFrame,
    proba: np.ndarray,
    *,
    min_trades: int = 20,
    grid: int = 25,
) -> float:
    """
    Pick the decision threshold that maximises validation **expectancy** (mean
    points per trade), subject to a minimum trade count so the choice is not a
    one-trade fluke. Optimising per-trade quality (rather than total points)
    favours a higher, more selective threshold that transfers better out of
    sample than chasing raw trade volume. Tuned on validation only — the test
    split never informs the threshold.
    """
    if val.empty or len(proba) == 0:
        return 0.5

    lo, hi = float(np.quantile(proba, 0.30)), float(np.quantile(proba, 0.95))
    if not math.isfinite(lo) or not math.isfinite(hi) or hi <= lo:
        return 0.5

    candidates = np.linspace(lo, hi, grid)
    best_thr, best_score = 0.5, -math.inf
    for thr in candidates:
        trades = simulate(val, proba, float(thr))
        if len(trades) < min_trades:
            continue
        score = float(trades["pnl_per_unit"].mean())
        if score > best_score:
            best_score, best_thr = score, float(thr)

    return best_thr
