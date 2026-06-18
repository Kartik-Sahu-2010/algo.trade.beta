"""Models for the Live Monitor sidebar."""
from __future__ import annotations

from dataclasses import dataclass

from src.core.enums import TradingMode
from src.ui.backtest.models import BacktestFormValues


@dataclass(frozen=True)
class LiveExecutionFormValues:
    entry_bandwidth_points: float
    max_entry_slippage_points: float
    max_entry_slippage_risk_fraction: float
    entry_wait_timeout_seconds: float
    price_check_interval_ms: int
    order_checks_per_second: float
    entry_order_timeout_seconds: float
    exit_timeout_seconds: float
    exit_retry_delay_seconds: float
    stop_limit_retries_before_market: int
    tick_buffer_points: float
    software_stop_buffer_points: float
    max_tick_age_seconds: float
    audit_log_dir: str
    software_exit_only: bool
    place_gtt_stop_backup: bool
    place_target_order: bool
    place_protective_stop: bool
    use_stop_market: bool


@dataclass(frozen=True)
class LiveChartFormValues:
    previous_days: int
    refresh_seconds: int
    socket_reconcile_settle_seconds: int
    execute_instant: bool


@dataclass(frozen=True)
class LiveMonitorFormValues:
    mode: TradingMode
    common: BacktestFormValues
    execution: LiveExecutionFormValues
    chart: LiveChartFormValues
