from __future__ import annotations

import pandas as pd

from src.ui.components.charts import _to_lightweight_unix, build_candlestick_chart


def test_lightweight_unix_preserves_ist_wall_time_for_naive_timestamp():
    chart_time = _to_lightweight_unix(pd.Timestamp("2026-06-15 09:15:00"))
    visible_time = pd.Timestamp(chart_time, unit="s")

    assert visible_time.strftime("%Y-%m-%d %H:%M:%S") == "2026-06-15 09:15:00"


def test_lightweight_unix_preserves_ist_wall_time_for_aware_timestamp():
    chart_time = _to_lightweight_unix(pd.Timestamp("2026-06-15T09:15:00+05:30"))
    visible_time = pd.Timestamp(chart_time, unit="s")

    assert visible_time.strftime("%Y-%m-%d %H:%M:%S") == "2026-06-15 09:15:00"


def test_plotly_open_trade_draws_stop_and_target_to_latest_candle():
    candles = pd.DataFrame(
        {
            "timestamp": pd.to_datetime(["2026-06-15 10:00:00", "2026-06-15 10:05:00"]),
            "open": [150.0, 152.0],
            "high": [153.0, 155.0],
            "low": [149.0, 151.0],
            "close": [152.0, 154.0],
            "volume": [1000, 1200],
        }
    )
    trades = pd.DataFrame(
        [
            {
                "entry_time": pd.Timestamp("2026-06-15 10:00:00"),
                "entry_price": 150.0,
                "stop_loss": 144.0,
                "target": 174.0,
                "exit_time": pd.NaT,
                "exit_price": pd.NA,
                "pnl": 0.0,
            }
        ]
    )

    fig = build_candlestick_chart(candles, trades_df=trades)

    assert len(fig.layout.shapes) == 2
    assert {shape["y0"] for shape in fig.layout.shapes} == {144.0, 174.0}
    assert all(shape["x1"] == pd.Timestamp("2026-06-15 10:05:00") for shape in fig.layout.shapes)
