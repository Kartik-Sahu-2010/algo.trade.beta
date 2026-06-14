"""
Performance metrics calculation — mirrors Pine Script's strategy summary panel.
Input: list of closed Trade objects or a trades DataFrame.
"""
from __future__ import annotations

import math
from typing import Any, Dict, List

import numpy as np
import pandas as pd

from src.core.models import Trade
from src.core.enums import ExitReason, TradeStatus


def calculate_metrics(trades: List[Trade]) -> Dict[str, Any]:
    """
    Compute full performance metrics from a list of closed trades.
    Returns a dict matching the Streamlit metrics cards.
    """
    closed = [t for t in trades if t.status in (TradeStatus.CLOSED, TradeStatus.AMBIGUOUS)]

    if not closed:
        return _empty_metrics()

    pnls = [t.pnl for t in closed]
    wins = [t for t in closed if t.pnl > 0]
    losses = [t for t in closed if t.pnl <= 0]

    total_pnl = sum(pnls)
    win_pnls = [t.pnl for t in wins]
    loss_pnls = [abs(t.pnl) for t in losses]

    gross_profit = sum(win_pnls) if win_pnls else 0.0
    gross_loss = sum(loss_pnls) if loss_pnls else 0.0
    profit_factor = (gross_profit / gross_loss) if gross_loss > 0 else float("inf")

    win_rate = len(wins) / len(closed) * 100
    avg_win = gross_profit / len(wins) if wins else 0.0
    avg_loss = gross_loss / len(losses) if losses else 0.0
    expectancy = (win_rate / 100 * avg_win) - ((1 - win_rate / 100) * avg_loss)

    # Move sizes (for Pine script summary)
    win_moves = [abs(t.exit_price - t.entry_price) for t in wins]
    loss_moves = [abs(t.exit_price - t.entry_price) for t in losses]
    avg_win_move = sum(win_moves) / len(win_moves) if win_moves else 0.0
    avg_loss_move = sum(loss_moves) / len(loss_moves) if loss_moves else 0.0

    # Streak calculation
    max_win_streak, max_loss_streak = _streak(pnls)

    # Equity curve
    equity = _equity_curve(closed)
    max_dd, max_dd_pct = _max_drawdown(equity)

    # Sharpe (daily pnl if possible)
    sharpe = _sharpe(closed)

    # Exit reasons
    exit_counts = {}
    for t in closed:
        key = t.exit_reason.value if t.exit_reason else "UNKNOWN"
        exit_counts[key] = exit_counts.get(key, 0) + 1

    return {
        "total_trades": len(closed),
        "winning_trades": len(wins),
        "losing_trades": len(losses),
        "win_rate": round(win_rate, 2),
        "total_pnl": round(total_pnl, 2),
        "gross_profit": round(gross_profit, 2),
        "gross_loss": round(gross_loss, 2),
        "avg_pnl": round(total_pnl / len(closed), 2),
        "avg_win": round(avg_win, 2),
        "avg_loss": round(avg_loss, 2),
        "profit_factor": round(profit_factor, 2),
        "expectancy": round(expectancy, 2),
        "max_drawdown": round(max_dd, 2),
        "max_drawdown_pct": round(max_dd_pct, 2),
        "avg_win_move": round(avg_win_move, 4),
        "avg_loss_move": round(avg_loss_move, 4),
        "total_win_move": round(sum(win_moves), 4),
        "total_loss_move": round(sum(loss_moves), 4),
        "longest_win_streak": max_win_streak,
        "longest_loss_streak": max_loss_streak,
        "sharpe_ratio": round(sharpe, 2) if sharpe is not None else None,
        "exit_reasons": exit_counts,
        "risk_reward_used": round(
            (avg_win / avg_loss) if avg_loss > 0 else 0.0, 2
        ),
    }


def _empty_metrics() -> Dict[str, Any]:
    return {
        "total_trades": 0,
        "winning_trades": 0,
        "losing_trades": 0,
        "win_rate": 0.0,
        "total_pnl": 0.0,
        "gross_profit": 0.0,
        "gross_loss": 0.0,
        "avg_pnl": 0.0,
        "avg_win": 0.0,
        "avg_loss": 0.0,
        "profit_factor": 0.0,
        "expectancy": 0.0,
        "max_drawdown": 0.0,
        "max_drawdown_pct": 0.0,
        "avg_win_move": 0.0,
        "avg_loss_move": 0.0,
        "total_win_move": 0.0,
        "total_loss_move": 0.0,
        "longest_win_streak": 0,
        "longest_loss_streak": 0,
        "sharpe_ratio": None,
        "exit_reasons": {},
        "risk_reward_used": 0.0,
    }


def _streak(pnls: List[float]):
    max_win = max_loss = cur_win = cur_loss = 0
    for p in pnls:
        if p > 0:
            cur_win += 1
            cur_loss = 0
            max_win = max(max_win, cur_win)
        else:
            cur_loss += 1
            cur_win = 0
            max_loss = max(max_loss, cur_loss)
    return max_win, max_loss


def _equity_curve(closed: List[Trade]) -> List[float]:
    curve = [0.0]
    for t in sorted(closed, key=lambda x: x.exit_time or x.entry_time):
        curve.append(curve[-1] + t.pnl)
    return curve


def _max_drawdown(equity: List[float]):
    peak = equity[0]
    max_dd = 0.0
    for val in equity:
        if val > peak:
            peak = val
        dd = peak - val
        if dd > max_dd:
            max_dd = dd
    max_dd_pct = (max_dd / peak * 100) if peak > 0 else 0.0
    return max_dd, max_dd_pct


def _sharpe(closed: List[Trade]) -> float | None:
    if len(closed) < 2:
        return None
    pnls = np.array([t.pnl for t in closed])
    std = pnls.std()
    if std == 0:
        return None
    return float(pnls.mean() / std * math.sqrt(252))


def build_equity_curve_df(trades: List[Trade]) -> pd.DataFrame:
    closed = sorted(
        [t for t in trades if t.status in (TradeStatus.CLOSED, TradeStatus.AMBIGUOUS)],
        key=lambda x: x.exit_time or x.entry_time,
    )
    rows = []
    cumulative = 0.0
    for t in closed:
        cumulative += t.pnl
        rows.append({"timestamp": t.exit_time, "equity": cumulative, "pnl": t.pnl})
    return pd.DataFrame(rows)


def build_daily_pnl_df(trades: List[Trade]) -> pd.DataFrame:
    closed = [t for t in trades if t.status in (TradeStatus.CLOSED, TradeStatus.AMBIGUOUS)]
    if not closed:
        return pd.DataFrame(columns=["date", "pnl"])
    rows = []
    for t in closed:
        d = (t.exit_time or t.entry_time).date()
        rows.append({"date": d, "pnl": t.pnl})
    df = pd.DataFrame(rows)
    return df.groupby("date", as_index=False)["pnl"].sum()


def build_monthly_pnl_df(trades: List[Trade]) -> pd.DataFrame:
    closed = [t for t in trades if t.status in (TradeStatus.CLOSED, TradeStatus.AMBIGUOUS)]
    if not closed:
        return pd.DataFrame(columns=["month", "pnl"])
    rows = []
    for t in closed:
        d = t.exit_time or t.entry_time
        month_label = d.strftime("%Y-%m")
        rows.append({"month": month_label, "pnl": t.pnl})
    df = pd.DataFrame(rows)
    return df.groupby("month", as_index=False)["pnl"].sum()
