from __future__ import annotations

from datetime import datetime

import pandas as pd
import pytest

from src.ui.backtest.strategy_insights import build_strike_basket, summarize_insight_trades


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