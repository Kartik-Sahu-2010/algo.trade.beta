from __future__ import annotations

import pandas as pd

from src.ui.pages.live_monitor import (
    _chart_refresh_due_slot,
    _chart_refresh_boundary_seconds,
    _current_chart_refresh_slot,
    _filter_recent_chart_candles,
    _live_trade_audit_to_chart_trades,
)


def test_live_chart_filter_uses_current_ist_day_when_previous_days_zero():
    df = pd.DataFrame(
        {
            "timestamp": [
                "2026-06-14T15:25:00+05:30",
                "2026-06-15T09:15:00+05:30",
                "2026-06-15T10:15:00+05:30",
            ],
            "close": [99, 100, 101],
        }
    )

    filtered = _filter_recent_chart_candles(
        df,
        previous_days=0,
        now=pd.Timestamp("2026-06-15T10:30:00+05:30"),
    )

    assert filtered["close"].tolist() == [100, 101]


def test_live_chart_filter_includes_previous_ist_calendar_days():
    df = pd.DataFrame(
        {
            "timestamp": [
                "2026-06-12T15:25:00+05:30",
                "2026-06-13T09:15:00+05:30",
                "2026-06-14T09:15:00+05:30",
                "2026-06-15T09:15:00+05:30",
            ],
            "close": [98, 99, 100, 101],
        }
    )

    filtered = _filter_recent_chart_candles(
        df,
        previous_days=2,
        now=pd.Timestamp("2026-06-15T10:30:00+05:30"),
    )

    assert filtered["close"].tolist() == [99, 100, 101]


def test_chart_refresh_boundaries_match_clock_slots():
    assert _chart_refresh_boundary_seconds(15) == (15, 30, 45, 59)
    assert _chart_refresh_boundary_seconds(30) == (30, 59)
    assert _chart_refresh_boundary_seconds(60) == (59,)


def test_current_chart_refresh_slot_uses_latest_boundary():
    assert _current_chart_refresh_slot(30, pd.Timestamp("2026-06-15T10:41:05+05:30")) == "2026-06-15T10:40:59"
    assert _current_chart_refresh_slot(30, pd.Timestamp("2026-06-15T10:41:30+05:30")) == "2026-06-15T10:41:30"
    assert _current_chart_refresh_slot(30, pd.Timestamp("2026-06-15T10:41:59+05:30")) == "2026-06-15T10:41:59"


def test_chart_refresh_due_slot_includes_minute_close_fallback():
    assert _chart_refresh_due_slot(30, pd.Timestamp("2026-06-15T10:41:29+05:30")) is None
    assert _chart_refresh_due_slot(30, pd.Timestamp("2026-06-15T10:41:30+05:30")) == "2026-06-15T10:41:30"
    assert _chart_refresh_due_slot(30, pd.Timestamp("2026-06-15T10:41:34+05:30")) == "2026-06-15T10:41:30"
    assert _chart_refresh_due_slot(30, pd.Timestamp("2026-06-15T10:41:36+05:30")) is None
    assert _chart_refresh_due_slot(30, pd.Timestamp("2026-06-15T10:41:59+05:30")) == "2026-06-15T10:41:59"
    assert _chart_refresh_due_slot(30, pd.Timestamp("2026-06-15T10:42:00+05:30")) == "2026-06-15T10:42:00"
    assert _chart_refresh_due_slot(30, pd.Timestamp("2026-06-15T10:42:05+05:30")) == "2026-06-15T10:42:00"
    assert _chart_refresh_due_slot(30, pd.Timestamp("2026-06-15T10:42:06+05:30")) is None


def test_live_trade_audit_maps_entry_stop_target_for_chart_markers():
    audit_df = pd.DataFrame(
        [
            {
                "event_time": "2026-06-15T10:00:00+05:30",
                "session_id": "session-a",
                "trade_id": "trade-1",
                "event_type": "ENTRY_FILLED",
                "symbol": "NIFTY26JUN25000CE",
                "actual_entry_price": 150.0,
                "stop_loss": 144.0,
                "target_price": 174.0,
                "quantity": 75,
            },
            {
                "event_time": "2026-06-15T10:12:00+05:30",
                "session_id": "session-a",
                "trade_id": "trade-1",
                "event_type": "TARGET_HIT",
                "symbol": "NIFTY26JUN25000CE",
                "exit_price": 174.0,
                "pnl": 1800.0,
            },
        ]
    )

    trades = _live_trade_audit_to_chart_trades(
        audit_df,
        {"session_id": "session-a"},
        "NIFTY26JUN25000CE",
    )

    assert len(trades) == 1
    assert trades.iloc[0]["entry_price"] == 150.0
    assert trades.iloc[0]["stop_loss"] == 144.0
    assert trades.iloc[0]["target"] == 174.0
    assert trades.iloc[0]["exit_price"] == 174.0
    assert trades.iloc[0]["pnl"] == 1800.0


def test_live_trade_audit_anchors_entry_markers_to_signal_candle_time():
    audit_df = pd.DataFrame(
        [
            {
                "event_time": "2026-06-15T14:46:00+05:30",
                "candle_time": "2026-06-15T14:40:00+05:30",
                "session_id": "session-a",
                "trade_id": "trade-1",
                "event_type": "ENTRY_FILLED",
                "symbol": "NIFTY26JUN25000CE",
                "actual_entry_price": 112.0,
                "stop_loss": 108.0,
                "target_price": 127.0,
                "quantity": 75,
            },
            {
                "event_time": "2026-06-15T14:55:00+05:30",
                "candle_time": "2026-06-15T14:40:00+05:30",
                "session_id": "session-a",
                "trade_id": "trade-1",
                "event_type": "STOP_HIT",
                "symbol": "NIFTY26JUN25000CE",
                "exit_price": 108.0,
                "pnl": -280.0,
            },
        ]
    )

    trades = _live_trade_audit_to_chart_trades(
        audit_df,
        {"session_id": "session-a"},
        "NIFTY26JUN25000CE",
    )

    assert len(trades) == 1
    assert trades.iloc[0]["entry_time"].isoformat() == "2026-06-15T14:40:00+05:30"
    assert trades.iloc[0]["exit_time"].isoformat() == "2026-06-15T14:55:00+05:30"


def test_live_trade_audit_maps_force_exit_for_chart_markers():
    audit_df = pd.DataFrame(
        [
            {
                "event_time": "2026-06-15T10:00:00+05:30",
                "session_id": "session-a",
                "trade_id": "trade-1",
                "event_type": "ENTRY_FILLED",
                "symbol": "NIFTY26JUN25000CE",
                "actual_entry_price": 150.0,
                "stop_loss": 144.0,
                "target_price": 174.0,
                "quantity": 75,
            },
            {
                "event_time": "2026-06-15T15:10:00+05:30",
                "session_id": "session-a",
                "trade_id": "trade-1",
                "event_type": "FORCE_EXIT",
                "symbol": "NIFTY26JUN25000CE",
                "exit_price": 160.0,
                "pnl": 750.0,
            },
        ]
    )

    trades = _live_trade_audit_to_chart_trades(
        audit_df,
        {"session_id": "session-a"},
        "NIFTY26JUN25000CE",
    )

    assert len(trades) == 1
    assert trades.iloc[0]["exit_price"] == 160.0
    assert trades.iloc[0]["pnl"] == 750.0


def test_live_trade_audit_does_not_map_pending_force_exit_as_closed():
    audit_df = pd.DataFrame(
        [
            {
                "event_time": "2026-06-15T10:00:00+05:30",
                "session_id": "session-a",
                "trade_id": "trade-1",
                "event_type": "ENTRY_FILLED",
                "symbol": "NIFTY26JUN25000CE",
                "actual_entry_price": 150.0,
                "stop_loss": 144.0,
                "target_price": 174.0,
                "quantity": 75,
            },
            {
                "event_time": "2026-06-15T15:10:00+05:30",
                "session_id": "session-a",
                "trade_id": "trade-1",
                "event_type": "FORCE_EXIT_PENDING",
                "symbol": "NIFTY26JUN25000CE",
                "exit_price": 160.0,
                "pnl": 750.0,
            },
        ]
    )

    trades = _live_trade_audit_to_chart_trades(
        audit_df,
        {"session_id": "session-a"},
        "NIFTY26JUN25000CE",
    )

    assert len(trades) == 1
    assert pd.isna(trades.iloc[0]["exit_price"])
    assert pd.isna(trades.iloc[0]["exit_time"])
