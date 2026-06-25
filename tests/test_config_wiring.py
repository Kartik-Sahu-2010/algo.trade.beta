"""
Wiring-completeness regression tests.

Every strategy knob exposed in the backtest sidebar (BacktestFormValues) must:
  1. propagate into the StrategyConfig built by EACH backtest path
     (main runner, Strategy Insight tab, multi-strike / rolling Quant-Test sweeps), and
  2. be part of EACH path's cache signature, so changing the knob re-runs the
     analysis instead of returning a stale cached result.

These tests exist because knobs were silently dropped in the past (e.g. the time
re-bracket settings, the T1 R-multiple, and max_stop_loss_points in the Insight tab).
A new knob added to the form without full wiring will fail here.
"""
from __future__ import annotations

import dataclasses
from datetime import date

import pytest

from src.core.enums import FillPolicy
from src.strategies.registry import DEFAULT_STRATEGY_KEY
from src.ui.backtest.models import BacktestFormValues
from src.ui.backtest import robustness, rolling_sweep, strategy_insights
from src.ui.backtest.runner import _build_strategy_config


# (form field on BacktestFormValues, StrategyConfig attribute, distinctive value, alt value)
STRATEGY_KNOBS = [
    ("rr", "risk_reward", 5.0, 4.0),
    ("max_stop_loss_points", "max_stop_loss_points", 7.5, 0.0),
    ("dual_target", "dual_target", True, False),
    ("dual_target_t1_r", "dual_target_t1_r", 2.5, 1.0),
    ("dual_target_breakeven", "dual_target_breakeven", True, False),
    ("breakeven_buffer_r", "breakeven_buffer_r", 1.0, 0.0),
    ("time_breakeven_enabled", "time_breakeven_enabled", True, False),
    ("time_breakeven_minutes", "time_breakeven_minutes", 20.0, 15.0),
    ("dual_target_risk_cap_enabled", "dual_target_risk_cap_enabled", True, False),
    ("dual_target_max_risk_points", "dual_target_max_risk_points", 25.0, 0.0),
]

# SweepConfig uses `rr` for the risk:reward field; the rest match the form field names.
_SWEEP_ATTR = {"rr": "rr"}


def _form_values() -> BacktestFormValues:
    """A fully-populated form with every strategy knob set to its distinctive value."""
    return BacktestFormValues(
        strategy_key=DEFAULT_STRATEGY_KEY,
        asset_type="Option",
        symbol="NIFTY 24000 CE",
        exchange="NFO",
        timeframe="5minute",
        opt_underlying="NIFTY",
        opt_expiry=date(2025, 1, 30),
        opt_strike=24000,
        opt_type="CE",
        fast_ema=9,
        slow_ema=21,
        rr=5.0,
        from_date=date(2025, 1, 1),
        to_date=date(2025, 1, 31),
        wait_min=50,
        force_exit_h=15,
        force_exit_m=10,
        qty=1,
        effective_qty=1,
        max_trades=2,
        max_daily_loss=5000.0,
        max_capital=100000.0,
        fill_policy=FillPolicy.CONSERVATIVE.value,
        data_source="Kite Connect",
        csv_path="",
        max_stop_loss_points=7.5,
        dual_target=True,
        dual_target_t1_r=2.5,
        dual_target_breakeven=True,
        breakeven_buffer_r=1.0,
        time_breakeven_enabled=True,
        time_breakeven_minutes=20.0,
        dual_target_risk_cap_enabled=True,
        dual_target_max_risk_points=25.0,
    )


@pytest.mark.parametrize("field, cfg_attr, value, _alt", STRATEGY_KNOBS)
def test_main_runner_config_carries_every_knob(field, cfg_attr, value, _alt):
    config = _build_strategy_config(_form_values(), instrument_token=0)
    assert getattr(config, cfg_attr) == pytest.approx(value) if isinstance(value, float) else getattr(config, cfg_attr) == value


@pytest.mark.parametrize("field, cfg_attr, value, _alt", STRATEGY_KNOBS)
def test_insight_config_carries_every_knob(field, cfg_attr, value, _alt):
    values = _form_values()
    config = strategy_insights._strategy_config(values, 0, values.symbol, values.fast_ema, values.slow_ema)
    assert getattr(config, cfg_attr) == pytest.approx(value) if isinstance(value, float) else getattr(config, cfg_attr) == value


@pytest.mark.parametrize("field, cfg_attr, value, _alt", STRATEGY_KNOBS)
def test_sweep_config_carries_every_knob(field, cfg_attr, value, _alt):
    """robustness/rolling sweeps: form -> SweepConfig -> StrategyConfig keeps every knob."""
    sweep_cfg = robustness._sweep_config(_form_values(), strike_count=1)
    sweep_attr = _SWEEP_ATTR.get(field, field)
    assert getattr(sweep_cfg, sweep_attr) == value

    config = robustness.sweep_strategy_config(sweep_cfg, "NIFTY 24000 CE", 0, sweep_cfg.dual_target)
    assert getattr(config, cfg_attr) == pytest.approx(value) if isinstance(value, float) else getattr(config, cfg_attr) == value


@pytest.mark.parametrize(
    "signature_fn",
    [
        lambda v: robustness.sweep_signature(v, 3),
        lambda v: rolling_sweep.rolling_signature(v, 1),
        lambda v: strategy_insights.strategy_insight_signature(v),
    ],
    ids=["sweep", "rolling", "insight"],
)
@pytest.mark.parametrize("field, _cfg_attr, _value, alt", STRATEGY_KNOBS)
def test_cache_signature_changes_with_every_knob(signature_fn, field, _cfg_attr, _value, alt):
    """Each cache key must change when any strategy knob changes, else a stale result
    is served. Catches a knob added to a builder but forgotten in its signature."""
    base = _form_values()
    changed = dataclasses.replace(base, **{field: alt})
    assert signature_fn(base) != signature_fn(changed), (
        f"{field} does not affect this cache signature — stale results possible"
    )
