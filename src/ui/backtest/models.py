"""Shared models for the Backtest Streamlit page."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date


@dataclass(frozen=True)
class BacktestFormValues:
    strategy_key: str
    asset_type: str
    symbol: str
    exchange: str
    timeframe: str
    opt_underlying: str
    opt_expiry: date
    opt_strike: int | float
    opt_type: str
    fast_ema: int
    slow_ema: int
    rr: float
    from_date: date
    to_date: date
    wait_min: int
    force_exit_h: int
    force_exit_m: int
    qty: int
    effective_qty: int
    max_trades: int
    max_daily_loss: float
    max_capital: float
    fill_policy: str
    data_source: str
    csv_path: str | None
    max_stop_loss_points: float = 0.0
    dual_target: bool = False
    dual_target_t1_r: float = 0.0
    dual_target_breakeven: bool = False
    breakeven_buffer_r: float = 0.0
    time_breakeven_enabled: bool = False
    time_breakeven_minutes: float = 15.0
    dual_target_risk_cap_enabled: bool = False
    dual_target_max_risk_points: float = 0.0
    run_requested: bool = False


@dataclass(frozen=True)
class BacktestRunResult:
    result: object
    params: dict[str, object]
