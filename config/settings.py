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
    log_level: str = Field(default="INFO")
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


# Singleton instances — import from here in all modules
kite_settings = KiteSettings()
app_settings = AppSettings()
