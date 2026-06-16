"""CI guard for the live breakout-candle timing simulation.

Runs a representative batch through the real live components and asserts the
money-critical invariants: the trade is taken on the breakout candle, at that
candle's close, within the execution window — never 1–3 minutes later — in BOTH
the default settle mode and the instant (socket-candle) mode.

The full 1000+ run lives in scripts/simulate_live_breakout.py.
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import simulate_live_breakout as sim  # noqa: E402


@pytest.mark.parametrize("seed,settle", [(1, 2.0), (123, 3.0)])
def test_breakout_timing_batch_all_pass(seed, settle):
    summary = sim.run_batch(runs=120, seed=seed, settle=settle)
    assert summary["no_setup"] == 0
    assert summary["checks"] == 120 * len(sim.ALL_MODES)
    assert not summary["failed"], [(r.mode, r.detail) for r in summary["failed"][:5]]
    assert summary["passed"] == summary["checks"]


@pytest.mark.parametrize("timeframe", sim.SUPPORTED_TIMEFRAMES)
def test_all_supported_timeframes_pass(timeframe):
    summary = sim.run_batch(runs=60, seed=11, settle=2.0, timeframe=timeframe)
    assert summary["timeframe"] == timeframe
    assert summary["no_setup"] == 0, f"generator produced no setup for {timeframe}"
    assert not summary["failed"], [(r.mode, r.detail) for r in summary["failed"][:5]]
    assert summary["passed"] == summary["checks"]


def test_settle_mode_lag_is_settle_plus_first_tick():
    settle = 2.0
    summary = sim.run_batch(runs=120, seed=7, settle=settle, modes=(sim.MODE_SETTLE,))
    lags = summary["by_mode"][sim.MODE_SETTLE]["lags"]
    assert lags
    # lag = first-tick latency (≤1s) + settle  → bounded, and far below the reconcile interval.
    assert min(lags) >= settle               # never faster than the deliberate settle wait
    assert max(lags) <= settle + 1.0 + 1e-6
    assert max(lags) < 60.0
    assert max(lags) < summary["reconcile_interval"]


def test_instant_mode_is_strictly_faster_and_subsecond():
    settle = 2.0
    summary = sim.run_batch(runs=120, seed=7, settle=settle, modes=(sim.MODE_INSTANT,))
    lags = summary["by_mode"][sim.MODE_INSTANT]["lags"]
    assert lags
    assert max(lags) < settle                 # instant removes the settle wait
    assert max(lags) <= 1.0 + 1e-6            # only the first-tick-of-next-bar latency
    assert max(lags) < 60.0


def test_single_scenario_invariants_both_modes():
    cfg = sim._strategy_cfg()
    live_cfg = sim._live_cfg()
    rng = np.random.default_rng(5)
    gen = sim._generate_valid(rng, cfg)
    assert gen is not None
    candles, gt = gen

    for mode in sim.ALL_MODES:
        r = sim._run_one(candles, gt, cfg, live_cfg, settle=2.0, mode=mode, first_tick_latency=0.4)
        assert r.candle_formation_ok, f"[{mode}] ticks did not rebuild the breakout candle OHLC"
        assert r.closed_filter_ok, f"[{mode}] breakout candle availability check failed"
        assert r.trade_taken, f"[{mode}] {r.detail}"
        assert r.correct_candle, f"[{mode}] {r.detail}"
        assert r.correct_entry_ref, f"[{mode}] entry reference != breakout candle close"
        assert r.fill_near_close, f"[{mode}] fill drifted more than one tick from the close"
        assert r.lag_ok, f"[{mode}] lag {r.lag_seconds}s outside the expected window"
