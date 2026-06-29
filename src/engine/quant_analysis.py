"""Advanced quantitative durability analysis for a backtest's closed trades.

Pure computation only — no Streamlit, no plotting. Given the per-trade results of
a backtest, this produces a battery of robustness statistics (Monte Carlo, risk-
adjusted ratios, tail risk, drawdown, statistical significance, stability) each
tagged with a 4-tier rating (excellent / good / bad / very_bad) and a plain-English
explanation so a non-quant can read the verdict at a glance.

The UI layer renders the returned :class:`QuantReport`; it owns no thresholds.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Optional

import numpy as np
import pandas as pd

try:  # scipy is a hard dependency, but degrade gracefully if missing at runtime
    from scipy import stats as _scipy_stats
except Exception:  # pragma: no cover - exercised only without scipy
    _scipy_stats = None


# Rating vocabulary shared with the UI. Order matters (worst -> best).
RATING_VERY_BAD = "very_bad"
RATING_BAD = "bad"
RATING_GOOD = "good"
RATING_EXCELLENT = "excellent"
RATING_NEUTRAL = "neutral"

_RATING_SCORE = {
    RATING_VERY_BAD: 10.0,
    RATING_BAD: 40.0,
    RATING_GOOD: 75.0,
    RATING_EXCELLENT: 100.0,
}

# Annualisation factor used for per-trade Sharpe/Sortino, matching the rest of the app.
_TRADING_DAYS = 252
# Monte Carlo sizing — capped so memory stays bounded for very long backtests.
_MC_DEFAULT_SIMS = 100_000
_MC_MAX_CELLS = 20_000_000


@dataclass
class QuantMetric:
    """One durability statistic with its rating and a layman explanation."""

    key: str
    label: str
    value: Optional[float]
    display: str
    rating: str
    category: str
    explanation: str
    detail: str = ""


@dataclass
class QuantReport:
    """Full durability report for one backtest."""

    metrics: list[QuantMetric]
    monte_carlo: dict = field(default_factory=dict)
    overall_score: float = 0.0
    overall_rating: str = RATING_NEUTRAL
    trade_count: int = 0
    note: str = ""

    def by_category(self) -> dict[str, list[QuantMetric]]:
        grouped: dict[str, list[QuantMetric]] = {}
        for metric in self.metrics:
            grouped.setdefault(metric.category, []).append(metric)
        return grouped


# ---------------------------------------------------------------------------
# Rating helpers
# ---------------------------------------------------------------------------
def _rate_higher(value: float, bad: float, good: float, excellent: float) -> str:
    """Higher is better. Boundaries are ascending."""
    if value < bad:
        return RATING_VERY_BAD
    if value < good:
        return RATING_BAD
    if value < excellent:
        return RATING_GOOD
    return RATING_EXCELLENT


def _rate_lower(value: float, excellent: float, good: float, bad: float) -> str:
    """Lower is better. Boundaries are ascending (excellent <= good <= bad)."""
    if value <= excellent:
        return RATING_EXCELLENT
    if value <= good:
        return RATING_GOOD
    if value <= bad:
        return RATING_BAD
    return RATING_VERY_BAD


# ---------------------------------------------------------------------------
# Trade extraction
# ---------------------------------------------------------------------------
def extract_trade_pnls(trades_df: pd.DataFrame) -> np.ndarray:
    """Closed-trade PnL series in chronological (exit) order."""
    if trades_df is None or trades_df.empty or "pnl" not in trades_df.columns:
        return np.array([], dtype=float)
    closed = trades_df.copy()
    if "status" in closed.columns:
        closed = closed[closed["status"].isin(["CLOSED", "AMBIGUOUS"])]
    closed = closed.dropna(subset=["pnl"])
    if closed.empty:
        return np.array([], dtype=float)
    if "exit_time" in closed.columns:
        closed = closed.sort_values("exit_time", na_position="last")
    return closed["pnl"].astype(float).to_numpy()


def _trade_risk_amounts(trades_df: pd.DataFrame) -> np.ndarray:
    """Per-trade risk (₹) = |entry - stop| * quantity, where available."""
    needed = {"entry_price", "stop_loss", "quantity"}
    if trades_df is None or trades_df.empty or not needed.issubset(trades_df.columns):
        return np.array([], dtype=float)
    closed = trades_df.copy()
    if "status" in closed.columns:
        closed = closed[closed["status"].isin(["CLOSED", "AMBIGUOUS"])]
    closed = closed.dropna(subset=["pnl"])
    if closed.empty:
        return np.array([], dtype=float)
    if "exit_time" in closed.columns:
        closed = closed.sort_values("exit_time", na_position="last")
    risk = (closed["entry_price"].astype(float) - closed["stop_loss"].astype(float)).abs() * closed["quantity"].astype(float)
    return risk.to_numpy()


def _max_drawdown(equity: np.ndarray) -> float:
    if equity.size == 0:
        return 0.0
    running_peak = np.maximum.accumulate(equity)
    return float(np.max(running_peak - equity))


def _monthly_pnl(trades_df: pd.DataFrame) -> np.ndarray:
    if trades_df is None or trades_df.empty or "exit_time" not in trades_df.columns:
        return np.array([], dtype=float)
    closed = trades_df.dropna(subset=["exit_time", "pnl"]).copy()
    if closed.empty:
        return np.array([], dtype=float)
    closed["month"] = pd.to_datetime(closed["exit_time"]).dt.strftime("%Y-%m")
    return closed.groupby("month")["pnl"].sum().astype(float).to_numpy()


# ---------------------------------------------------------------------------
# Monte Carlo
# ---------------------------------------------------------------------------
def monte_carlo_bootstrap(pnls: np.ndarray, sims: int = _MC_DEFAULT_SIMS, seed: int = 7) -> dict:
    """Bootstrap-resample the trade sequence to map the range of plausible outcomes.

    Each simulation draws ``len(pnls)`` trades with replacement, then measures the
    final equity and the worst peak-to-trough drawdown along that random path. The
    spread tells you how much of the backtest result is edge vs. luck.
    """
    n = pnls.size
    if n < 2:
        return {}
    sims = max(1000, min(sims, max(1000, _MC_MAX_CELLS // max(1, n))))
    rng = np.random.default_rng(seed)
    sampled = pnls[rng.integers(0, n, size=(sims, n))]
    equity = np.cumsum(sampled, axis=1)
    final_pnls = equity[:, -1]
    running_peak = np.maximum.accumulate(equity, axis=1)
    max_drawdowns = np.max(running_peak - equity, axis=1)

    actual_final = float(np.sum(pnls))
    return {
        "sims": int(sims),
        "final_pnls": final_pnls,
        "max_drawdowns": max_drawdowns,
        "prob_profit": float(np.mean(final_pnls > 0) * 100.0),
        "final_p5": float(np.percentile(final_pnls, 5)),
        "final_p25": float(np.percentile(final_pnls, 25)),
        "final_median": float(np.percentile(final_pnls, 50)),
        "final_p75": float(np.percentile(final_pnls, 75)),
        "final_p95": float(np.percentile(final_pnls, 95)),
        "dd_median": float(np.percentile(max_drawdowns, 50)),
        "dd_p95": float(np.percentile(max_drawdowns, 95)),
        "actual_final": actual_final,
    }


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------
def run_quant_analysis(trades_df: pd.DataFrame, sims: int = _MC_DEFAULT_SIMS) -> QuantReport:
    pnls = extract_trade_pnls(trades_df)
    n = pnls.size
    if n == 0:
        return QuantReport(metrics=[], trade_count=0, note="No closed trades to analyse.")

    metrics: list[QuantMetric] = []
    add = metrics.append

    wins = pnls[pnls > 0]
    losses = pnls[pnls <= 0]
    total_pnl = float(pnls.sum())
    mean_pnl = float(pnls.mean())
    std_pnl = float(pnls.std(ddof=1)) if n > 1 else 0.0
    gross_profit = float(wins.sum()) if wins.size else 0.0
    gross_loss = float(np.abs(losses.sum())) if losses.size else 0.0
    win_rate = wins.size / n * 100.0
    avg_win = float(wins.mean()) if wins.size else 0.0
    avg_loss = float(np.abs(losses.mean())) if losses.size else 0.0

    equity = np.cumsum(pnls)
    max_dd = _max_drawdown(equity)

    # ---- Sample size / significance ----
    add(QuantMetric(
        key="trade_count", label="Sample Size", value=float(n), display=f"{n} trades",
        rating=_rate_higher(n, 30, 100, 200), category="Robustness & Significance",
        explanation="How many trades the stats are based on. Few trades = the result could easily be luck. "
                    "Rough guide: under 30 is unreliable, 100+ is decent, 200+ is solid.",
    ))

    if _scipy_stats is not None and n > 1 and std_pnl > 0:
        t_stat, p_two = _scipy_stats.ttest_1samp(pnls, 0.0)
        p_one = p_two / 2.0 if mean_pnl > 0 else 1.0 - p_two / 2.0
        add(QuantMetric(
            key="p_value", label="Statistical Significance (p)", value=float(p_one),
            display=f"{p_one:.4f}", rating=_rate_lower(p_one, 0.01, 0.05, 0.10),
            category="Robustness & Significance",
            explanation="The chance the strategy's average profit is just random noise. "
                        "Lower is better: below 0.05 means we're ~95% confident the edge is real; above 0.10 is weak.",
            detail=f"t = {float(t_stat):.2f}",
        ))

    # ---- Profitability & edge ----
    profit_factor = gross_profit / gross_loss if gross_loss > 0 else math.inf
    add(QuantMetric(
        key="profit_factor", label="Profit Factor", value=profit_factor,
        display="∞" if math.isinf(profit_factor) else f"{profit_factor:.2f}",
        rating=RATING_EXCELLENT if math.isinf(profit_factor) else _rate_higher(profit_factor, 1.0, 1.3, 1.75),
        category="Profitability & Edge",
        explanation="Rupees won for every rupee lost. Below 1.0 loses money; 1.3–1.75 is good; above 1.75 is excellent.",
    ))

    expectancy = mean_pnl
    add(QuantMetric(
        key="expectancy", label="Expectancy / Trade", value=expectancy,
        display=f"₹{expectancy:,.0f}", rating=_rate_higher(expectancy, 0.0, max(1.0, avg_loss * 0.15), max(1.0, avg_loss * 0.4)),
        category="Profitability & Edge",
        explanation="Average rupees you make (or lose) per trade over the long run. Must be positive; the bigger relative to your "
                    "average loss, the stronger the edge.",
    ))

    payoff = avg_win / avg_loss if avg_loss > 0 else math.inf
    add(QuantMetric(
        key="payoff_ratio", label="Win/Loss Payoff", value=payoff,
        display="∞" if math.isinf(payoff) else f"{payoff:.2f}x",
        rating=RATING_EXCELLENT if math.isinf(payoff) else _rate_higher(payoff, 1.0, 1.5, 2.5),
        category="Profitability & Edge",
        explanation="How big the average winner is versus the average loser. Above 1.5x means winners comfortably outweigh losers.",
        detail=f"Win rate {win_rate:.1f}%",
    ))

    # Expectancy in R (risk-multiples) when stop data is available
    risk_amounts = _trade_risk_amounts(trades_df)
    if risk_amounts.size == n and np.all(risk_amounts > 0):
        r_multiples = pnls / risk_amounts
        exp_r = float(r_multiples.mean())
        add(QuantMetric(
            key="expectancy_r", label="Expectancy (R)", value=exp_r, display=f"{exp_r:.2f}R",
            rating=_rate_higher(exp_r, 0.0, 0.2, 0.5), category="Profitability & Edge",
            explanation="Average profit per trade measured in units of risk (1R = the amount you risked). "
                        "0.2R+ is good, 0.5R+ is excellent — and it's comparable across instruments.",
        ))

    # ---- Risk-adjusted ratios ----
    sharpe = mean_pnl / std_pnl * math.sqrt(_TRADING_DAYS) if std_pnl > 0 else None
    if sharpe is not None:
        add(QuantMetric(
            key="sharpe", label="Sharpe Ratio", value=sharpe, display=f"{sharpe:.2f}",
            rating=_rate_higher(sharpe, 0.0, 1.0, 2.0), category="Risk-Adjusted Returns",
            explanation="Return earned per unit of overall volatility. Higher means smoother, more reliable gains. "
                        "Below 1 is weak, 1–2 is good, above 2 is excellent.",
        ))

    downside = pnls[pnls < 0]
    downside_dev = float(np.sqrt(np.mean(np.square(downside)))) if downside.size else 0.0
    sortino = mean_pnl / downside_dev * math.sqrt(_TRADING_DAYS) if downside_dev > 0 else None
    if sortino is not None:
        add(QuantMetric(
            key="sortino", label="Sortino Ratio", value=sortino, display=f"{sortino:.2f}",
            rating=_rate_higher(sortino, 0.0, 1.5, 2.5), category="Risk-Adjusted Returns",
            explanation="Like Sharpe but only penalises downside swings (it ignores good volatility). "
                        "Above 1.5 is good, above 2.5 excellent.",
        ))

    calmar = total_pnl / max_dd if max_dd > 0 else math.inf
    add(QuantMetric(
        key="calmar", label="Calmar / Recovery", value=calmar,
        display="∞" if math.isinf(calmar) else f"{calmar:.2f}",
        rating=RATING_EXCELLENT if math.isinf(calmar) else _rate_higher(calmar, 1.0, 3.0, 5.0),
        category="Risk-Adjusted Returns",
        explanation="Total profit divided by the worst losing streak (max drawdown). "
                    "Shows how much you earn for the pain endured. Above 3 is good, above 5 excellent.",
    ))

    sqn = math.sqrt(n) * mean_pnl / std_pnl if std_pnl > 0 else None
    if sqn is not None:
        add(QuantMetric(
            key="sqn", label="System Quality (SQN)", value=sqn, display=f"{sqn:.2f}",
            rating=_rate_higher(sqn, 1.6, 2.5, 3.0), category="Risk-Adjusted Returns",
            explanation="Van Tharp's overall grade combining edge, consistency and sample size. "
                        "Under 1.6 is poor, 2.5–3 is good, above 3 is excellent.",
        ))

    # ---- Tail & drawdown risk ----
    add(QuantMetric(
        key="max_drawdown", label="Max Drawdown", value=max_dd, display=f"₹{max_dd:,.0f}",
        rating=_rate_lower(max_dd / total_pnl if total_pnl > 0 else math.inf, 0.25, 0.5, 1.0),
        category="Tail & Drawdown Risk",
        explanation="The largest peak-to-valley drop in your running profit — the worst stretch you'd have lived through. "
                    "Smaller relative to total profit is better.",
        detail=f"{(max_dd / total_pnl * 100):.0f}% of total profit" if total_pnl > 0 else "",
    ))

    var95 = float(np.percentile(pnls, 5))
    add(QuantMetric(
        key="var95", label="Value at Risk (95%)", value=var95, display=f"₹{var95:,.0f}",
        rating=RATING_NEUTRAL, category="Tail & Drawdown Risk",
        explanation="On a bad day (worst 5% of trades), expect a single-trade loss around this size or worse. "
                    "Informational — use it to size positions.",
    ))

    tail = pnls[pnls <= var95]
    cvar95 = float(tail.mean()) if tail.size else var95
    add(QuantMetric(
        key="cvar95", label="Expected Shortfall (95%)", value=cvar95, display=f"₹{cvar95:,.0f}",
        rating=RATING_NEUTRAL, category="Tail & Drawdown Risk",
        explanation="The average loss when things go really wrong (the worst 5% of trades). "
                    "It's the 'how bad is bad' number behind Value at Risk.",
    ))

    p95 = float(np.percentile(pnls, 95))
    tail_ratio = abs(p95) / abs(var95) if var95 != 0 else math.inf
    add(QuantMetric(
        key="tail_ratio", label="Tail Ratio", value=tail_ratio,
        display="∞" if math.isinf(tail_ratio) else f"{tail_ratio:.2f}",
        rating=RATING_EXCELLENT if math.isinf(tail_ratio) else _rate_higher(tail_ratio, 0.8, 1.0, 1.5),
        category="Tail & Drawdown Risk",
        explanation="Compares your biggest wins to your biggest losses. Above 1 means the upside tail beats the downside tail.",
    ))

    if _scipy_stats is not None and n > 2 and std_pnl > 0:
        skew = float(_scipy_stats.skew(pnls))
        add(QuantMetric(
            key="skew", label="Return Skew", value=skew, display=f"{skew:+.2f}",
            rating=_rate_higher(skew, -0.5, 0.0, 0.5), category="Tail & Drawdown Risk",
            explanation="Whether surprises tend to be pleasant or nasty. Positive = occasional big wins (good); "
                        "negative = occasional big losses (dangerous).",
        ))
        kurt = float(_scipy_stats.kurtosis(pnls))
        add(QuantMetric(
            key="kurtosis", label="Fat-Tail Risk (Kurtosis)", value=kurt, display=f"{kurt:+.2f}",
            rating=_rate_lower(kurt, 1.0, 3.0, 6.0), category="Tail & Drawdown Risk",
            explanation="How prone the strategy is to rare, extreme outcomes. Higher means fatter tails — more shock trades than a "
                        "normal bell curve would predict.",
        ))

    ulcer = _ulcer_index(equity)
    add(QuantMetric(
        key="ulcer", label="Ulcer Index", value=ulcer, display=f"₹{ulcer:,.0f}",
        rating=_rate_lower(ulcer / total_pnl if total_pnl > 0 else math.inf, 0.05, 0.15, 0.3),
        category="Tail & Drawdown Risk",
        explanation="A 'stress meter' that grows with both the depth and the length of drawdowns. "
                    "Lower means fewer, shallower, shorter painful periods.",
    ))

    # ---- Stability & consistency ----
    r_squared = _equity_r_squared(equity)
    add(QuantMetric(
        key="equity_r2", label="Equity Curve Stability (R²)", value=r_squared, display=f"{r_squared:.2f}",
        rating=_rate_higher(r_squared, 0.5, 0.8, 0.95), category="Stability & Consistency",
        explanation="How straight and steady the profit growth is (1.00 = a perfect upward line). "
                    "Higher means more consistent, less lumpy gains.",
    ))

    monthly = _monthly_pnl(trades_df)
    if monthly.size >= 2:
        pct_pos_months = float(np.mean(monthly > 0) * 100.0)
        add(QuantMetric(
            key="pct_profitable_months", label="Profitable Months", value=pct_pos_months,
            display=f"{pct_pos_months:.0f}%", rating=_rate_higher(pct_pos_months, 50, 60, 70),
            category="Stability & Consistency",
            explanation="Share of months that ended in profit. Above 60% means the edge shows up regularly, not just in one lucky run.",
            detail=f"{monthly.size} months",
        ))

    loss_streak = _longest_streak(pnls, winning=False)
    win_streak = _longest_streak(pnls, winning=True)
    add(QuantMetric(
        key="loss_streak", label="Worst Losing Streak", value=float(loss_streak), display=f"{loss_streak} in a row",
        rating=RATING_NEUTRAL, category="Stability & Consistency",
        explanation="The longest run of consecutive losers in the backtest. Make sure you could stay disciplined through it.",
        detail=f"Best win streak {win_streak}",
    ))

    # ---- Position sizing edge ----
    kelly = _kelly_fraction(win_rate / 100.0, avg_win, avg_loss)
    if kelly is not None:
        add(QuantMetric(
            key="kelly", label="Kelly Fraction", value=kelly * 100.0, display=f"{kelly * 100:.1f}%",
            rating=_rate_higher(kelly, 0.0, 0.1, 0.25), category="Stability & Consistency",
            explanation="The mathematically optimal share of capital to risk per trade for fastest growth. "
                        "Negative means no edge. Most traders use a quarter to a half of this for safety.",
        ))

    # ---- Monte Carlo ----
    mc = monte_carlo_bootstrap(pnls, sims=sims)
    if mc:
        add(QuantMetric(
            key="mc_prob_profit", label="MC Probability of Profit", value=mc["prob_profit"],
            display=f"{mc['prob_profit']:.1f}%", rating=_rate_higher(mc["prob_profit"], 50, 75, 90),
            category="Monte Carlo Stress Test",
            explanation="Out of thousands of reshuffled versions of this trade history, the share that still ended profitable. "
                        "Above 90% means the result barely depends on trade order/luck.",
        ))
        add(QuantMetric(
            key="mc_final_p5", label="MC Worst-Case Outcome (5%)", value=mc["final_p5"],
            display=f"₹{mc['final_p5']:,.0f}", rating=_rate_higher(mc["final_p5"], 0.0, total_pnl * 0.25, total_pnl * 0.5),
            category="Monte Carlo Stress Test",
            explanation="A pessimistic but plausible result: 95% of reshuffled runs did better than this. "
                        "If this is deeply negative, a bad run could really hurt.",
        ))
        add(QuantMetric(
            key="mc_median_final", label="MC Median Outcome", value=mc["final_median"],
            display=f"₹{mc['final_median']:,.0f}", rating=_rate_higher(mc["final_median"], 0.0, 1.0, total_pnl * 0.8),
            category="Monte Carlo Stress Test",
            explanation="The typical (middle) result across all reshuffled runs — a more honest expectation than the single backtest number.",
        ))
        add(QuantMetric(
            key="mc_dd_p95", label="MC Worst-Case Drawdown (95%)", value=mc["dd_p95"],
            display=f"₹{mc['dd_p95']:,.0f}", rating=_rate_lower(mc["dd_p95"] / total_pnl if total_pnl > 0 else math.inf, 0.5, 1.0, 2.0),
            category="Monte Carlo Stress Test",
            explanation="A near-worst-case drawdown to be prepared for: only 5% of reshuffled runs were more painful than this. "
                        "Make sure your capital and nerves can survive it.",
        ))

    overall_score, overall_rating = _overall(metrics)
    return QuantReport(
        metrics=metrics,
        monte_carlo=mc,
        overall_score=overall_score,
        overall_rating=overall_rating,
        trade_count=n,
        note="",
    )


# ---------------------------------------------------------------------------
# Lower-level statistics
# ---------------------------------------------------------------------------
def _ulcer_index(equity: np.ndarray) -> float:
    if equity.size == 0:
        return 0.0
    running_peak = np.maximum.accumulate(equity)
    drawdown = running_peak - equity
    return float(np.sqrt(np.mean(np.square(drawdown))))


def _equity_r_squared(equity: np.ndarray) -> float:
    n = equity.size
    if n < 3:
        return 0.0
    x = np.arange(n, dtype=float)
    if np.std(equity) == 0:
        return 0.0
    corr = np.corrcoef(x, equity)[0, 1]
    if np.isnan(corr):
        return 0.0
    return float(corr ** 2)


def _longest_streak(pnls: np.ndarray, winning: bool) -> int:
    longest = current = 0
    for pnl in pnls:
        matched = pnl > 0 if winning else pnl <= 0
        if matched:
            current += 1
            longest = max(longest, current)
        else:
            current = 0
    return int(longest)


def _kelly_fraction(win_prob: float, avg_win: float, avg_loss: float) -> Optional[float]:
    if avg_loss <= 0 or avg_win <= 0:
        return None
    b = avg_win / avg_loss
    kelly = win_prob - (1.0 - win_prob) / b
    return float(kelly)


@dataclass
class VariantResult:
    """Durability snapshot of one strike/option-type backtest variant."""

    label: str
    strike: float
    opt_type: str
    trades: int
    total_pnl: float
    profit_factor: Optional[float]
    expectancy: float
    sqn: Optional[float]
    mc_prob: float
    profitable: bool


@dataclass
class DurabilityVerdict:
    """Cross-strike confidence summary — does the edge hold across the chain?"""

    confidence_level: str
    confidence_rating: str
    metrics: list[QuantMetric]
    variants: list[VariantResult]
    pooled_monte_carlo: dict = field(default_factory=dict)
    variants_total: int = 0
    variants_traded: int = 0
    note: str = ""


def _profit_factor(pnls: np.ndarray) -> Optional[float]:
    gains = float(pnls[pnls > 0].sum())
    losses = float(np.abs(pnls[pnls <= 0].sum()))
    if losses == 0:
        return math.inf if gains > 0 else None
    return gains / losses


def _sqn(pnls: np.ndarray) -> Optional[float]:
    if pnls.size < 2:
        return None
    std = float(pnls.std(ddof=1))
    if std == 0:
        return None
    return math.sqrt(pnls.size) * float(pnls.mean()) / std


def _variant_result(label: str, strike: float, opt_type: str, pnls: np.ndarray) -> VariantResult:
    n = int(pnls.size)
    total = float(pnls.sum()) if n else 0.0
    if n >= 2:
        mc = monte_carlo_bootstrap(pnls, sims=_MC_DEFAULT_SIMS)
        mc_prob = mc.get("prob_profit", 100.0 if total > 0 else 0.0)
    else:
        mc_prob = 100.0 if total > 0 else 0.0
    return VariantResult(
        label=label,
        strike=strike,
        opt_type=opt_type,
        trades=n,
        total_pnl=total,
        profit_factor=_profit_factor(pnls) if n else None,
        expectancy=float(pnls.mean()) if n else 0.0,
        sqn=_sqn(pnls),
        mc_prob=float(mc_prob),
        profitable=total > 0,
    )


def aggregate_durability(variants_input: list[dict]) -> DurabilityVerdict:
    """Combine many strike/type backtests into a single confidence verdict.

    Each item in ``variants_input`` is ``{"label", "strike", "opt_type", "pnls"}``
    where ``pnls`` is a 1-D array of that variant's closed-trade PnLs. The emphasis
    is durability: an edge that survives across the whole option chain (many strikes,
    both CE and PE) is trustworthy; one that only appears on a single strike is not.
    """
    variants = [
        _variant_result(v["label"], float(v.get("strike", 0.0)), str(v.get("opt_type", "")), np.asarray(v["pnls"], dtype=float))
        for v in variants_input
    ]
    total = len(variants)
    traded = [v for v in variants if v.trades > 0]
    if not traded:
        return DurabilityVerdict(
            confidence_level="NO DATA",
            confidence_rating=RATING_NEUTRAL,
            metrics=[],
            variants=variants,
            variants_total=total,
            variants_traded=0,
            note="None of the tested strikes produced any trades in this period.",
        )

    profitable = [v for v in traded if v.profitable]
    pct_profitable = len(profitable) / len(traded) * 100.0
    positive_exp = [v for v in traded if v.expectancy > 0]
    pct_positive_exp = len(positive_exp) / len(traded) * 100.0
    sqns = [v.sqn for v in traded if v.sqn is not None]
    median_sqn = float(np.median(sqns)) if sqns else 0.0
    robust_variants = [v for v in traded if v.profitable and v.mc_prob >= 65.0]
    consistency = len(robust_variants) / len(traded) * 100.0
    median_mc = float(np.median([v.mc_prob for v in traded]))

    pooled = np.concatenate([np.asarray(v["pnls"], dtype=float) for v in variants_input if len(v["pnls"]) > 0])
    pooled_mc = monte_carlo_bootstrap(pooled, sims=_MC_DEFAULT_SIMS) if pooled.size >= 2 else {}
    pooled_mc_prob = pooled_mc.get("prob_profit", 100.0 if float(pooled.sum()) > 0 else 0.0)

    level, rating = _confidence_level(pct_profitable, pooled_mc_prob, median_sqn, consistency)

    metrics: list[QuantMetric] = [
        QuantMetric(
            key="profitable_strikes", label="Profitable Variants", value=pct_profitable,
            display=f"{len(profitable)}/{len(traded)} ({pct_profitable:.0f}%)",
            rating=_rate_higher(pct_profitable, 50, 65, 80), category="Cross-Strike Confidence",
            explanation="How many of the tested strike/option variants made money. A durable strategy works across most of "
                        "the chain — if only a few strikes are profitable, the backtest was likely luck on a cherry-picked strike.",
        ),
        QuantMetric(
            key="positive_expectancy_strikes", label="Positive-Edge Variants", value=pct_positive_exp,
            display=f"{len(positive_exp)}/{len(traded)} ({pct_positive_exp:.0f}%)",
            rating=_rate_higher(pct_positive_exp, 50, 65, 80), category="Cross-Strike Confidence",
            explanation="Share of variants whose average trade is profitable (a real edge), regardless of total size. "
                        "High = the edge is broad-based, not concentrated in one outlier.",
        ),
        QuantMetric(
            key="cross_strike_consistency", label="Consistency Score", value=consistency,
            display=f"{len(robust_variants)}/{len(traded)} ({consistency:.0f}%)",
            rating=_rate_higher(consistency, 40, 60, 80),
            category="Cross-Strike Confidence",
            explanation="Share of variants that are both profitable AND have a Monte Carlo probability ≥ 65%. "
                        "MC probability is sample-size aware (unlike SQN), so it gives a fair verdict even with "
                        "10–20 trades. Higher means the quality holds consistently across strikes.",
        ),
        QuantMetric(
            key="median_sqn", label="Median System Quality", value=median_sqn,
            display=f"{median_sqn:.2f}", rating=_rate_higher(median_sqn, 1.6, 2.5, 3.0),
            category="Cross-Strike Confidence",
            explanation="The typical (middle) System Quality Number across all variants. Under 1.6 is poor, 2.5–3 good, 3+ excellent. "
                        "Using the median ignores one lucky strike and shows the normal case.",
        ),
        QuantMetric(
            key="pooled_mc_prob", label="Pooled MC Probability", value=pooled_mc_prob,
            display=f"{pooled_mc_prob:.1f}%", rating=_rate_higher(pooled_mc_prob, 50, 75, 90),
            category="Cross-Strike Confidence",
            explanation="We pool every trade from every strike and reshuffle it thousands of times; this is the share of "
                        "reshuffles that stayed profitable. Above 90% means the combined edge barely depends on luck.",
        ),
        QuantMetric(
            key="median_variant_mc", label="Median Variant MC Probability", value=median_mc,
            display=f"{median_mc:.1f}%", rating=_rate_higher(median_mc, 50, 70, 85),
            category="Cross-Strike Confidence",
            explanation="The typical single-strike Monte Carlo probability of profit. Tells you how robust an average "
                        "individual strike is on its own, not just the pooled total.",
        ),
    ]

    return DurabilityVerdict(
        confidence_level=level,
        confidence_rating=rating,
        metrics=metrics,
        variants=sorted(variants, key=lambda v: (v.opt_type, v.strike)),
        pooled_monte_carlo=pooled_mc,
        variants_total=total,
        variants_traded=len(traded),
    )


def _confidence_level(pct_profitable: float, pooled_mc_prob: float, median_sqn: float, consistency: float) -> tuple[str, str]:
    if pct_profitable >= 80 and pooled_mc_prob >= 80 and median_sqn >= 2.0 and consistency >= 70:
        return "HIGH", RATING_EXCELLENT
    if pct_profitable >= 65 and pooled_mc_prob >= 65 and median_sqn >= 1.6 and consistency >= 50:
        return "MODERATE", RATING_GOOD
    if pct_profitable >= 50 and pooled_mc_prob >= 50:
        return "LOW", RATING_BAD
    return "VERY LOW", RATING_VERY_BAD


def _overall(metrics: list[QuantMetric]) -> tuple[float, str]:
    scores = [_RATING_SCORE[m.rating] for m in metrics if m.rating in _RATING_SCORE]
    if not scores:
        return 0.0, RATING_NEUTRAL
    score = float(np.mean(scores))
    if score >= 80:
        rating = RATING_EXCELLENT
    elif score >= 60:
        rating = RATING_GOOD
    elif score >= 40:
        rating = RATING_BAD
    else:
        rating = RATING_VERY_BAD
    return round(score, 1), rating
