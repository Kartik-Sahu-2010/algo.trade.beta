from __future__ import annotations

from datetime import datetime, timedelta

import numpy as np
import pandas as pd
import pytest

from src.engine.quant_analysis import (
    RATING_EXCELLENT,
    RATING_VERY_BAD,
    QuantReport,
    aggregate_durability,
    extract_trade_pnls,
    monte_carlo_bootstrap,
    run_quant_analysis,
)


def _trades(pnls, *, start="2026-01-01", risk=None, qty=75, entry=100.0):
    base = datetime.fromisoformat(start)
    rows = []
    for i, pnl in enumerate(pnls):
        stop = entry - (risk if risk is not None else 10.0) / qty
        rows.append(
            {
                "entry_time": base + timedelta(days=i, hours=1),
                "exit_time": base + timedelta(days=i, hours=2),
                "entry_price": entry,
                "exit_price": entry + pnl / qty,
                "stop_loss": stop,
                "quantity": qty,
                "pnl": float(pnl),
                "status": "CLOSED",
                "exit_reason": "TARGET" if pnl > 0 else "STOP_LOSS",
            }
        )
    return pd.DataFrame(rows)


def _metric(report: QuantReport, key: str):
    return next((m for m in report.metrics if m.key == key), None)


# --- extraction & guards -----------------------------------------------------
def test_empty_trades_returns_note():
    report = run_quant_analysis(pd.DataFrame())
    assert report.trade_count == 0
    assert report.metrics == []
    assert "No closed trades" in report.note


def test_extract_only_closed_in_exit_order():
    df = pd.DataFrame(
        {
            "pnl": [10.0, -5.0, 3.0],
            "status": ["CLOSED", "OPEN", "CLOSED"],
            "exit_time": ["2026-01-03", None, "2026-01-01"],
        }
    )
    pnls = extract_trade_pnls(df)
    assert list(pnls) == [3.0, 10.0]  # OPEN dropped, sorted by exit_time


# --- core metrics on a known series -----------------------------------------
def test_profit_factor_and_expectancy():
    report = run_quant_analysis(_trades([100, 100, -50, -50, 100]))
    pf = _metric(report, "profit_factor")
    assert pf.value == pytest.approx(300 / 100)
    exp = _metric(report, "expectancy")
    assert exp.value == pytest.approx(40.0)


def test_all_winners_profit_factor_infinite_and_excellent():
    report = run_quant_analysis(_trades([10, 20, 30, 40]))
    pf = _metric(report, "profit_factor")
    assert pf.display == "∞"
    assert pf.rating == RATING_EXCELLENT


def test_losing_strategy_flags_very_bad():
    report = run_quant_analysis(_trades([-10, -20, 5, -15, -30, 5, -10, -25]))
    assert _metric(report, "profit_factor").rating in {RATING_VERY_BAD}
    assert _metric(report, "expectancy").value < 0
    assert report.overall_rating in {RATING_VERY_BAD, "bad"}


def test_sample_size_rating_scales():
    small = run_quant_analysis(_trades([10, -5] * 6))   # 12 trades
    big = run_quant_analysis(_trades([10, -5] * 130))   # 260 trades
    assert _metric(small, "trade_count").rating == RATING_VERY_BAD
    assert _metric(big, "trade_count").rating == RATING_EXCELLENT


def test_max_drawdown_value():
    # equity: 100, 50, 150, 50, 150 -> peak 150 then 50 => dd 100
    report = run_quant_analysis(_trades([100, -50, 100, -100, 100]))
    assert _metric(report, "max_drawdown").value == pytest.approx(100.0)


def test_expectancy_r_present_with_risk_data():
    report = run_quant_analysis(_trades([20, -10, 20, -10], risk=10.0, qty=1, entry=100.0))
    exp_r = _metric(report, "expectancy_r")
    assert exp_r is not None
    # pnl/risk = [2,-1,2,-1] -> mean 0.5R
    assert exp_r.value == pytest.approx(0.5)


def test_loss_and_win_streaks():
    report = run_quant_analysis(_trades([10, -5, -5, -5, 10, 10]))
    streak = _metric(report, "loss_streak")
    assert streak.value == 3.0
    assert "win streak 2" in streak.detail.lower()


def test_equity_r2_high_for_smooth_curve():
    report = run_quant_analysis(_trades([10] * 30))  # perfectly linear up
    assert _metric(report, "equity_r2").value == pytest.approx(1.0, abs=1e-6)
    assert _metric(report, "equity_r2").rating == RATING_EXCELLENT


def test_profitable_months_metric():
    # 3 trades per month across 3 months: two positive months, one negative
    pnls = [50, 50, 50, -10, -10, -90, 30, 30, 30]
    df = _trades(pnls)
    # force month grouping by spreading exit_time across months
    months = (["2026-01-05"] * 3) + (["2026-02-05"] * 3) + (["2026-03-05"] * 3)
    df["exit_time"] = pd.to_datetime(months)
    report = run_quant_analysis(df)
    pm = _metric(report, "pct_profitable_months")
    assert pm is not None
    assert pm.value == pytest.approx(200 / 3, abs=0.1)  # 2 of 3 months positive


# --- statistical significance ------------------------------------------------
def test_strong_edge_is_significant():
    report = run_quant_analysis(_trades([10] * 40 + [-2] * 10))
    p = _metric(report, "p_value")
    assert p is not None and p.value < 0.05
    assert p.rating in {"good", RATING_EXCELLENT}


# --- Monte Carlo -------------------------------------------------------------
def test_monte_carlo_shape_and_probability():
    pnls = np.array([10.0, -5.0, 8.0, -4.0, 12.0, -6.0] * 10)
    mc = monte_carlo_bootstrap(pnls, sims=2000, seed=1)
    assert mc["final_pnls"].shape[0] == mc["sims"]
    assert mc["max_drawdowns"].shape[0] == mc["sims"]
    assert 0.0 <= mc["prob_profit"] <= 100.0
    assert mc["final_p5"] <= mc["final_median"] <= mc["final_p95"]
    assert (mc["max_drawdowns"] >= 0).all()


def test_monte_carlo_deterministic_with_seed():
    pnls = np.array([10.0, -5.0, 8.0, -4.0, 12.0, -6.0] * 10)
    a = monte_carlo_bootstrap(pnls, sims=1500, seed=42)
    b = monte_carlo_bootstrap(pnls, sims=1500, seed=42)
    assert a["prob_profit"] == b["prob_profit"]
    assert a["final_median"] == b["final_median"]


def test_monte_carlo_skipped_for_tiny_sample():
    assert monte_carlo_bootstrap(np.array([5.0])) == {}


def test_winning_strategy_high_mc_probability():
    report = run_quant_analysis(_trades([20, 20, 20, -5, 20, 20, -5, 20] * 6))
    mc_prob = _metric(report, "mc_prob_profit")
    assert mc_prob.value > 90.0
    assert mc_prob.rating == RATING_EXCELLENT


# --- report integrity --------------------------------------------------------
def test_every_metric_has_explanation_and_valid_rating():
    report = run_quant_analysis(_trades([10, -5, 8, -4, 12, -6] * 8))
    assert report.metrics
    valid = {"very_bad", "bad", "good", "excellent", "neutral"}
    for m in report.metrics:
        assert m.explanation.strip()
        assert m.label.strip()
        assert m.display.strip()
        assert m.rating in valid
        assert m.category.strip()


def test_overall_score_bounds_and_grouping():
    report = run_quant_analysis(_trades([10, -5, 8, -4, 12, -6] * 8))
    assert 0.0 <= report.overall_score <= 100.0
    grouped = report.by_category()
    assert "Monte Carlo Stress Test" in grouped
    assert "Risk-Adjusted Returns" in grouped


def test_excellent_strategy_scores_higher_than_poor():
    good = run_quant_analysis(_trades([30, 30, -8, 30, 30, -8, 30, -8] * 8))
    poor = run_quant_analysis(_trades([5, -8, -8, 5, -10, -8, 5, -12] * 8))
    assert good.overall_score > poor.overall_score


# --- multi-strike durability aggregation -------------------------------------
def _winning_pnls(n=40):
    return list(np.tile([1500.0, 1500.0, -500.0, 1500.0, -500.0], n // 5))


def _losing_pnls(n=40):
    return list(np.tile([500.0, -800.0, -800.0, 500.0, -900.0], n // 5))


def test_aggregate_no_trades_returns_no_data():
    variants = [{"label": f"{s} CE", "strike": s, "opt_type": "CE", "pnls": []} for s in (100, 200)]
    verdict = aggregate_durability(variants)
    assert verdict.confidence_level == "NO DATA"
    assert verdict.variants_traded == 0
    assert "no trades" in verdict.note.lower() or "any trades" in verdict.note.lower()


def test_aggregate_high_confidence_when_edge_is_broad():
    variants = []
    for i in range(10):
        for opt in ("CE", "PE"):
            variants.append({"label": f"{20000 + i*50} {opt}", "strike": 20000 + i * 50, "opt_type": opt, "pnls": _winning_pnls()})
    verdict = aggregate_durability(variants)
    assert verdict.confidence_level in {"HIGH", "MODERATE"}
    assert verdict.confidence_rating in {RATING_EXCELLENT, "good"}
    pm = next(m for m in verdict.metrics if m.key == "profitable_strikes")
    assert pm.value == 100.0
    assert verdict.variants_traded == 20
    assert verdict.pooled_monte_carlo  # pooled MC ran


def test_aggregate_low_confidence_when_only_a_few_strikes_work():
    variants = []
    # 2 winners, 8 losers -> 20% profitable -> low/very low confidence
    for i in range(10):
        pnls = _winning_pnls() if i < 2 else _losing_pnls()
        variants.append({"label": f"{i} CE", "strike": 100 + i, "opt_type": "CE", "pnls": pnls})
    verdict = aggregate_durability(variants)
    assert verdict.confidence_level in {"LOW", "VERY LOW"}
    pm = next(m for m in verdict.metrics if m.key == "profitable_strikes")
    assert pm.value == 20.0
    assert pm.rating == RATING_VERY_BAD


def test_aggregate_variants_sorted_and_flagged():
    variants = [
        {"label": "200 PE", "strike": 200, "opt_type": "PE", "pnls": _losing_pnls()},
        {"label": "100 CE", "strike": 100, "opt_type": "CE", "pnls": _winning_pnls()},
        {"label": "150 CE", "strike": 150, "opt_type": "CE", "pnls": []},
    ]
    verdict = aggregate_durability(variants)
    # sorted by (opt_type, strike): CE 100, CE 150, PE 200
    assert [v.label for v in verdict.variants] == ["100 CE", "150 CE", "200 PE"]
    by_label = {v.label: v for v in verdict.variants}
    assert by_label["100 CE"].profitable is True
    assert by_label["200 PE"].profitable is False
    assert by_label["150 CE"].trades == 0


def test_aggregate_every_metric_has_explanation():
    variants = [{"label": f"{i} CE", "strike": 100 + i, "opt_type": "CE", "pnls": _winning_pnls()} for i in range(5)]
    verdict = aggregate_durability(variants)
    valid = {"very_bad", "bad", "good", "excellent", "neutral"}
    for m in verdict.metrics:
        assert m.explanation.strip() and m.label.strip() and m.display.strip()
        assert m.rating in valid
