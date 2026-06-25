from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace

import pandas as pd
import pytest

from src.core.enums import FillPolicy, TradingMode
from src.strategies.registry import DEFAULT_STRATEGY_KEY
from src.ui.backtest.strategy_insights import _strategy_config, build_strike_basket, summarize_insight_trades


def test_build_strike_basket_four_below_and_above_center() -> None:
    strikes = list(range(23000, 24100, 50))

    basket = build_strike_basket(strikes, 23512, each_side=4)

    assert basket == [23300, 23350, 23400, 23450, 23500, 23550, 23600, 23650, 23700]


def test_build_strike_basket_expands_near_edge() -> None:
    strikes = [23000, 23050, 23100, 23150, 23200, 23250]

    basket = build_strike_basket(strikes, 23020, each_side=4)

    assert basket == strikes


def test_summarize_insight_trades_uses_points_and_net_pnl() -> None:
    trades = pd.DataFrame(
        [
            {
                "entry_time": datetime(2026, 6, 1, 10, 15),
                "exit_time": datetime(2026, 6, 1, 10, 45),
                "entry_price": 100.0,
                "exit_price": 115.0,
                "quantity": 75,
                "pnl": 1125.0,
                "status": "CLOSED",
            },
            {
                "entry_time": datetime(2026, 6, 2, 10, 15),
                "exit_time": datetime(2026, 6, 2, 10, 45),
                "entry_price": 120.0,
                "exit_price": 115.0,
                "quantity": 75,
                "pnl": -375.0,
                "status": "CLOSED",
            },
        ]
    )

    row = summarize_insight_trades(
        trades,
        strategy_name="Daily Reset EMA Pullback",
        profile="EMA 9/21",
        strike=23500,
        option_type="CE",
        symbol="NIFTY 23500 CE",
    )

    assert row["Strategy"] == "EMA 9/21"
    assert row["Option"] == "CE"
    assert row["Strike"] == 23500
    assert row["Avg Win Point"] == pytest.approx(15.0)
    assert row["Avg Loss Point"] == pytest.approx(5.0)
    assert row["Win %"] == pytest.approx(50.0)
    assert row["Total Trade"] == 2
    assert row["Winning Trade"] == 1
    assert row["Total Net P&L"] < 750.0


def test_strategy_insight_config_uses_sidebar_rr_and_dual_target_break_even() -> None:
    values = SimpleNamespace(
        strategy_key=DEFAULT_STRATEGY_KEY,
        timeframe="5minute",
        from_date=date(2026, 6, 1),
        to_date=date(2026, 6, 10),
        rr=3.5,
        max_stop_loss_points=7.5,
        force_exit_h=15,
        force_exit_m=10,
        effective_qty=75,
        max_trades=2,
        max_daily_loss=10000.0,
        max_capital=200000.0,
        fill_policy=FillPolicy.CONSERVATIVE.value,
        dual_target=True,
        dual_target_t1_r=1.5,
        dual_target_breakeven=True,
        breakeven_buffer_r=1.25,
        time_breakeven_enabled=True,
        time_breakeven_minutes=20.0,
        dual_target_risk_cap_enabled=False,
        dual_target_max_risk_points=0.0,
    )

    config = _strategy_config(values, 12345, "NIFTY 23500 CE", 9, 21)

    assert config.mode == TradingMode.BACKTEST
    assert config.risk_reward == pytest.approx(3.5)
    assert config.max_stop_loss_points == pytest.approx(7.5)
    assert config.dual_target is True
    assert config.dual_target_t1_r == pytest.approx(1.5)
    assert config.dual_target_breakeven is True
    assert config.breakeven_buffer_r == pytest.approx(1.25)
    assert config.time_breakeven_enabled is True
    assert config.time_breakeven_minutes == pytest.approx(20.0)