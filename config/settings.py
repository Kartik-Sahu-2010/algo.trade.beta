"""
Central configuration using pydantic-settings.
All secrets are read from environment variables — never hardcoded.
"""
from __future__ import annotations

from datetime import date
from typing import Optional
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from src.core.enums import TradingMode, FillPolicy


class KiteSettings(BaseSettings):
    """Kite Connect credentials — all from environment."""
    model_config = SettingsConfigDict(env_prefix="KITE_", env_file=".env", extra="ignore")

    api_key: str = Field(default="", description="Kite API key")
    api_secret: str = Field(default="", description="Kite API secret")
    access_token: str = Field(default="", description="Kite access token (refreshed daily)")


class AppSettings(BaseSettings):
    """Application-level settings."""
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    enable_live_trading: bool = Field(
        default=False,
        description="Safety gate. Must be explicitly true to place live orders.",
    )
    default_mode: TradingMode = Field(default=TradingMode.BACKTEST)
    log_level: str = Field(default="DEBUG")
    log_file: str = Field(default="logs/algo_trade.log")
    data_cache_dir: str = Field(default="data/cache")


class StrategyConfig(BaseSettings):
    """
    Full strategy configuration — safe to instantiate from UI or env.
    Pydantic validates all inputs before the engine uses them.
    """
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # --- EMA parameters ---
    strategy_key: str = Field(default="daily_reset_ema_pullback")
    fast_ema_length: int = Field(default=20, ge=1, le=500)
    slow_ema_length: int = Field(default=50, ge=1, le=500)
    risk_reward: float = Field(default=4.0, gt=0)
    max_stop_loss_points: float = Field(
        default=0.0,
        ge=0,
        description=(
            "Cap on stop distance in points (entry - stop). 0 disables the cap. "
            "When the natural setup-low risk exceeds this, the stop is tightened to "
            "entry - cap while the target stays anchored to the natural risk, so the "
            "realised reward:risk improves rather than the target shrinking."
        ),
    )
    min_clean_candles_before_pullback: int = Field(
        default=2,
        ge=1,
        le=50,
        description=(
            "Minimum number of consecutive candles fully above the fast EMA "
            "(low > fast EMA) required before a dip is accepted as a valid pullback. "
            "The count resets when a candle is not fully above the fast EMA, the trend "
            "turns invalid, or a new trading day begins. Default 2."
        ),
    )

    # --- Date/session ---
    use_date_filter: bool = True
    from_date: date = Field(default=date(2025, 1, 1))
    to_date: date = Field(default=date(2026, 12, 31))
    session_start_hour: int = Field(default=9, ge=0, le=23)
    session_start_minute: int = Field(default=15, ge=0, le=59)
    wait_minutes_after_open: int = Field(default=50, ge=0, le=375)
    force_exit_hour: int = Field(default=15, ge=0, le=23)
    force_exit_minute: int = Field(default=10, ge=0, le=59)
    timezone: str = Field(default="Asia/Kolkata")

    # --- Instrument ---
    exchange: str = Field(default="NSE")
    instrument_token: int = Field(default=256265)
    symbol: str = Field(default="NIFTY")
    timeframe: str = Field(default="5minute")

    # --- Execution ---
    quantity: int = Field(default=1, ge=1)
    max_trades_per_day: int = Field(default=1, ge=1)
    allow_short: bool = False
    mode: TradingMode = Field(default=TradingMode.BACKTEST)
    fill_policy: FillPolicy = Field(default=FillPolicy.CONSERVATIVE)
    dual_target: bool = Field(
        default=False,
        description=(
            "Scale-out. When true, each entry is taken with two lots (each of "
            "`quantity`) sharing one stop: the first lot targets half the selected "
            "risk:reward (R/2) and the second lot targets the full target. Modeled "
            "as a single Trade with a partial exit, so it does not increase the trade "
            "count. Honoured by backtest and by paper/live execution; live rests two "
            "target limits (T1 at R/2, T2 at full) and books the first lot as a "
            "partial. The breakeven add-on below stays backtest-only."
        ),
    )
    dual_target_t1_r: float = Field(
        default=0.0,
        ge=0,
        description=(
            "R multiple at which the dual-target first lot (T1) books. 0 = auto = "
            "risk_reward / 2 (the legacy half-target). Capped at risk_reward. No effect "
            "unless dual_target is on. The breakeven buffer is capped at this level."
        ),
    )
    dual_target_breakeven: bool = Field(
        default=False,
        description=(
            "Dual-target add-on (backtest only). When the first lot's R/2 target fills, "
            "move the remaining lot's stop to entry plus the configured breakeven buffer. The "
            "original stop is retained as the risk basis; only the remaining lot's exit "
            "check uses the breakeven stop. No effect unless dual_target is on."
        ),
    )
    breakeven_buffer_r: float = Field(
        default=0.0,
        ge=0,
        description=(
            "R multiple added above entry (BUY) when dual_target_breakeven moves the stop "
            "to breakeven. The backtest converts this per signal using the trade's stop "
            "distance and caps it at risk_reward / 2. 0 = exact entry."
        ),
    )
    breakeven_buffer_points: float = Field(
        default=0.0,
        ge=0,
        description=(
            "Legacy absolute points added above entry (BUY) when dual_target_breakeven "
            "moves the stop to breakeven. Used only when breakeven_buffer_r is 0."
        ),
    )
    time_breakeven_enabled: bool = Field(
        default=False,
        description=(
            "Time-based re-bracket (backtest only). When an open trade has been live for "
            "at least `time_breakeven_minutes` without booking its first target (T1 for "
            "dual-target, or simply without hitting the target for single-target), "
            "re-bracket it: the target drops to entry + the breakeven buffer and the stop "
            "rises to entry. Whichever level price touches first wins (CONSERVATIVE breaks "
            "a same-candle tie to the stop / break-even). The original full target is "
            "abandoned and the dual-target scale-out is dropped. Trades that already booked "
            "T1 keep the dual-target breakeven. Original target/stop are preserved as the "
            "return/risk basis; only the live exit check uses the re-bracketed levels."
        ),
    )
    time_breakeven_minutes: float = Field(
        default=15.0,
        gt=0,
        description=(
            "Minutes since entry after which time_breakeven_enabled re-brackets the trade "
            "(target -> entry + buffer, stop -> entry). The re-bracket fires on the first "
            "candle whose timestamp is at least this many minutes after the entry candle."
        ),
    )
    dual_target_risk_cap_enabled: bool = Field(
        default=False,
        description=(
            "Backtest-only dual-target gate. When true, an entry whose risk (entry - stop, "
            "in points) exceeds `dual_target_max_risk_points` is taken as a single lot "
            "instead of the dual-target scale-out. Trades at or below the threshold still "
            "use dual target. No effect unless dual_target is on."
        ),
    )
    dual_target_max_risk_points: float = Field(
        default=0.0,
        ge=0,
        description=(
            "Risk threshold in points for dual_target_risk_cap_enabled. When the trade's "
            "risk (entry - stop) is greater than this value, the dual-target scale-out is "
            "skipped and a single lot is taken."
        ),
    )

    # --- Risk ---
    max_daily_loss: float = Field(default=5000.0, gt=0)
    max_capital_per_trade: float = Field(default=100000.0, gt=0)
    max_quantity: int = Field(default=100, ge=1)

    @field_validator("slow_ema_length")
    @classmethod
    def slow_must_be_greater_than_fast(cls, v: int, info) -> int:
        fast = info.data.get("fast_ema_length", 20)
        if v <= fast:
            raise ValueError(f"slow_ema_length ({v}) must be > fast_ema_length ({fast})")
        return v


class LiveExecutionConfig(BaseSettings):
    """Paper/live execution controls that must be frozen at session start."""
    model_config = SettingsConfigDict(env_prefix="LIVE_", env_file=".env", extra="ignore")

    entry_bandwidth_points: float = Field(
        default=1.5,
        ge=0,
        description=(
            "Headroom added above the latest ask when pricing the entry limit, so "
            "the order stays marketable through tick-to-fill latency."
        ),
    )
    max_entry_slippage_points: float = Field(
        default=1.25,
        ge=0,
        description=(
            "Hard ceiling on the entry limit = breakout + this many points. The BUY "
            "limit is min(ask + entry_bandwidth_points, breakout + max_entry_slippage_points), "
            "so a runaway price leaves the order unfilled (trade skipped) instead of "
            "entering a degraded R:R. Replaces the old risk-fraction slippage for pricing."
        ),
    )
    max_entry_slippage_risk_fraction: float = Field(
        default=0.25,
        ge=0,
        description=(
            "Caps live entry slippage relative to the trade's own risk so the "
            "accepted band scales across instruments and bounds R:R degradation. "
            "Effective entry cap = entry + max(entry_bandwidth_points, fraction * risk)."
        ),
    )
    entry_wait_timeout_seconds: float = Field(default=10.0, ge=0)
    price_check_interval_ms: int = Field(default=75, ge=10, le=1000)
    order_checks_per_second: float = Field(default=2.0, gt=0, le=20)
    entry_order_timeout_seconds: float = Field(
        default=3.0,
        gt=0,
        description=(
            "Per-stage entry fill window. Stage 1 rests the tight limit "
            "min(ask + entry_bandwidth_points, breakout + max_entry_slippage_points) "
            "for this long; if unfilled and the ask is still within the ceiling, the "
            "order is repriced up to breakout + max_entry_slippage_points and waited "
            "again for this long; still unfilled -> cancel and skip."
        ),
    )
    exit_timeout_seconds: float = Field(default=2.0, gt=0)
    exit_retry_delay_seconds: float = Field(default=0.25, ge=0.05, le=2.0)
    target_placement_wait_seconds: float = Field(
        default=2.0,
        gt=0,
        le=30,
        description=(
            "After placing a resting target LIMIT, wait up to this long for the broker to "
            "confirm the order exists (resting/filled). If it never materialises "
            "(rejected/errored) the lot is squared off at MARKET instead, so the position "
            "is never left without a target on a failed placement."
        ),
    )
    force_exit_max_attempts: int = Field(
        default=3,
        ge=1,
        le=10,
        description=(
            "Bounded retries for the 15:10 force-exit market square-off. Each attempt "
            "re-places (or re-polls, via idempotency) before surfacing EXIT_PENDING for "
            "manual reconciliation, so a single rejected/timed-out square-off does not "
            "leave the position open without another attempt."
        ),
    )
    tick_buffer_points: float = Field(default=0.0, ge=0)
    software_stop_buffer_points: float = Field(
        default=-0.05,
        ge=-100,
        le=0,
        description=(
            "In software-stop mode this buffer does two things: the stop trigger "
            "fires at stop_loss + abs(buffer) and the replacement sell limit rests "
            "at stop_loss + buffer. Smaller magnitude => the live stop triggers "
            "closer to the real stop (less early-exit divergence vs backtest)."
        ),
    )
    stop_limit_retries_before_market: int = Field(
        default=0,
        ge=0,
        le=20,
        description=(
            "After this many unfilled software stop-limit retries, escalate the stop "
            "exit to a protected MARKET sell. The fixed stop-limit (stop + buffer) "
            "cannot fill in a fast gap-down (bid below the limit); escalating to market "
            "guarantees the exit near the real price instead of resting unfilled until "
            "the 15:15 force-exit. 0 = go straight to market on the first stop hit."
        ),
    )
    max_tick_age_seconds: float = Field(default=2.0, gt=0)
    audit_log_dir: str = Field(default="logs/live")
    order_variety: str = Field(default="regular")
    order_product: str = Field(default="MIS")
    order_validity: str = Field(default="DAY")
    market_protection_percent: float = Field(default=2.0, ge=0, le=100)
    software_exit_only: bool = Field(
        default=True,
        description="Monitor target/stop in software and place exactly one broker exit order when a level is hit.",
    )
    place_gtt_stop_backup: bool = Field(default=False)
    place_target_order: bool = Field(default=True)
    place_protective_stop: bool = Field(default=True)
    use_stop_market: bool = Field(default=True)

    @field_validator("software_stop_buffer_points", mode="before")
    @classmethod
    def software_stop_buffer_must_be_negative(cls, value) -> float:
        buffer_value = float(-1.0 if value is None or value == "" else value)
        return -abs(buffer_value)


# Singleton instances — import from here in all modules
kite_settings = KiteSettings()
app_settings = AppSettings()
live_execution_settings = LiveExecutionConfig()
