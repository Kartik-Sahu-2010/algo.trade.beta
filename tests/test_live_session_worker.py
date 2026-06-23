from __future__ import annotations

from datetime import date, datetime

import pandas as pd
import pytz

from scripts.run_live_session import _live_execution_config, _open_positions_for_subscriptions, _strategy_config_for_instrument, _tick_timestamp, resolve_instruments
from src.core.enums import TradingMode
from src.engine.live_candles import HistoricalCandleReconciler, LiveInstrument, WebSocketCandleBuilder, build_candle_rows, candle_start_for_time, reconcile_interval_seconds
from src.engine.live_models import MarketTick


IST = pytz.timezone("Asia/Kolkata")


class FakeKiteForWorker:
    def instruments(self, exchange: str):
        if exchange == "NFO":
            return pd.DataFrame(
                [
                    {
                        "instrument_token": 111,
                        "tradingsymbol": "NIFTY26JUN25000CE",
                        "exchange": "NFO",
                        "name": "NIFTY",
                        "expiry": date(2026, 6, 25),
                        "strike": 25000,
                        "instrument_type": "CE",
                    },
                    {
                        "instrument_token": 222,
                        "tradingsymbol": "NIFTY26JUN25000PE",
                        "exchange": "NFO",
                        "name": "NIFTY",
                        "expiry": date(2026, 6, 25),
                        "strike": 25000,
                        "instrument_type": "PE",
                    },
                ]
            )
        return pd.DataFrame(
            [
                {
                    "instrument_token": 333,
                    "tradingsymbol": "RELIANCE",
                    "exchange": "NSE",
                }
            ]
        )


class FakeHistoricalClient:
    def __init__(self) -> None:
        self.calls = []

    def historical_data(self, instrument_token, from_date, to_date, interval, oi=True):
        self.calls.append(
            {
                "instrument_token": instrument_token,
                "from_date": from_date,
                "to_date": to_date,
                "interval": interval,
                "oi": oi,
            }
        )
        return []


def test_resolve_instruments_subscribes_ce_and_pe_for_both():
    config = {
        "common": {
            "asset_type": "Option",
            "opt_underlying": "NIFTY",
            "opt_expiry": "2026-06-25",
            "opt_strike": 25000,
            "opt_type": "BOTH",
        }
    }

    subscriptions = resolve_instruments(FakeKiteForWorker(), config)

    assert [item.instrument_token for item in subscriptions] == [111, 222]
    assert [item.option_type for item in subscriptions] == ["CE", "PE"]
    assert [item.tradingsymbol for item in subscriptions] == ["NIFTY26JUN25000CE", "NIFTY26JUN25000PE"]


def test_resolve_instruments_uses_exact_stock_symbol():
    config = {
        "common": {
            "asset_type": "Stock / Index",
            "exchange": "NSE",
            "symbol": "RELIANCE",
        }
    }

    subscriptions = resolve_instruments(FakeKiteForWorker(), config)

    assert len(subscriptions) == 1
    assert subscriptions[0].instrument_token == 333
    assert subscriptions[0].tradingsymbol == "RELIANCE"


def test_open_positions_for_subscriptions_filters_nonzero_subscribed_symbols():
    subscriptions = [
        LiveInstrument(111, "NIFTY26JUN25000CE", "NFO", "CE"),
        LiveInstrument(222, "NIFTY26JUN25000PE", "NFO", "PE"),
    ]
    positions = {
        "net": [
            {"exchange": "NFO", "tradingsymbol": "NIFTY26JUN25000CE", "quantity": 75},
            {"exchange": "NFO", "tradingsymbol": "NIFTY26JUN25000PE", "quantity": 0},
            {"exchange": "NFO", "tradingsymbol": "BANKNIFTY26JUN50000CE", "quantity": 75},
        ]
    }

    open_positions = _open_positions_for_subscriptions(positions, subscriptions)

    assert len(open_positions) == 1
    assert open_positions[0]["tradingsymbol"] == "NIFTY26JUN25000CE"


def test_live_execution_config_defaults_market_protection_to_two_percent():
    config = {"execution": {}}

    live_config = _live_execution_config(config)

    assert live_config.market_protection_percent == 2.0
    assert live_config.software_exit_only is True
    assert live_config.place_gtt_stop_backup is False  # GTT stop backup now defaults OFF
    assert live_config.software_stop_buffer_points == -1.0
    assert live_config.stop_limit_retries_before_market == 0


def test_strategy_config_reads_dual_target_breakeven_from_common():
    config = {
        "common": {
            "strategy_key": "daily_reset_ema_pullback",
            "fast_ema": 9,
            "slow_ema": 21,
            "rr": 3.0,
            "effective_qty": 75,
            "dual_target": True,
            "dual_target_breakeven": True,
            "breakeven_buffer_r": 0.7,
        }
    }
    instrument = LiveInstrument(111, "NIFTY26JUN25000CE", "NFO", "CE")

    strategy_config = _strategy_config_for_instrument(config, instrument, TradingMode.PAPER)

    assert strategy_config.dual_target is True
    assert strategy_config.dual_target_breakeven is True
    assert strategy_config.breakeven_buffer_r == 0.7
    assert strategy_config.max_quantity == 150


def test_live_execution_config_reads_market_protection_percent():
    config = {"execution": {"market_protection_percent": 1.25, "software_exit_only": False, "place_gtt_stop_backup": False, "software_stop_buffer_points": -0.5}}

    live_config = _live_execution_config(config)

    assert live_config.market_protection_percent == 1.25
    assert live_config.software_exit_only is False
    assert live_config.place_gtt_stop_backup is False
    assert live_config.software_stop_buffer_points == -0.5


def test_live_execution_config_migrates_positive_software_stop_buffer():
    config = {"execution": {"software_stop_buffer_points": 2.0}}

    live_config = _live_execution_config(config)

    assert live_config.software_stop_buffer_points == -2.0


def test_build_candle_rows_keeps_only_closed_candles():
    subscription = LiveInstrument(111, "NIFTY26JUN25000CE", "NFO", "CE")
    reconcile_time = IST.localize(datetime(2026, 6, 15, 9, 20, 30))
    raw_candles = [
        {
            "date": IST.localize(datetime(2026, 6, 15, 9, 15)),
            "open": 100,
            "high": 110,
            "low": 99,
            "close": 108,
            "volume": 1000,
            "oi": 500,
        },
        {
            "date": IST.localize(datetime(2026, 6, 15, 9, 18)),
            "open": 108,
            "high": 112,
            "low": 105,
            "close": 111,
            "volume": 1200,
            "oi": 550,
        },
    ]

    rows = build_candle_rows(raw_candles, subscription, "3minute", reconcile_time)

    assert len(rows) == 1
    assert rows[0]["source"] == "KITE_HISTORICAL_RECONCILE"
    assert rows[0]["timestamp"] == "2026-06-15T09:15:00+05:30"
    assert rows[0]["close"] == 108.0


def test_candle_start_for_time_aligns_to_nse_session():
    assert candle_start_for_time(IST.localize(datetime(2026, 6, 15, 9, 19, 59)), "3minute").isoformat() == "2026-06-15T09:18:00+05:30"
    assert candle_start_for_time(IST.localize(datetime(2026, 6, 15, 9, 24, 0)), "5minute").isoformat() == "2026-06-15T09:20:00+05:30"


def test_websocket_candle_builder_emits_when_next_candle_starts():
    subscription = LiveInstrument(111, "NIFTY26JUN25000CE", "NFO", "CE")
    builder = WebSocketCandleBuilder([subscription], "3minute")

    assert builder.update(
        MarketTick(
            instrument_token=111,
            symbol=subscription.tradingsymbol,
            last_price=100.0,
            timestamp=IST.localize(datetime(2026, 6, 15, 9, 15, 5)),
            volume=1000,
        )
    ) == []
    assert builder.update(
        MarketTick(
            instrument_token=111,
            symbol=subscription.tradingsymbol,
            last_price=106.0,
            timestamp=IST.localize(datetime(2026, 6, 15, 9, 17, 58)),
            volume=1225,
        )
    ) == []

    rows = builder.update(
        MarketTick(
            instrument_token=111,
            symbol=subscription.tradingsymbol,
            last_price=103.0,
            timestamp=IST.localize(datetime(2026, 6, 15, 9, 18, 1)),
            volume=1300,
        )
    )

    assert len(rows) == 1
    assert rows[0]["source"] == "WEBSOCKET_TICKS"
    assert rows[0]["timestamp"] == "2026-06-15T09:15:00+05:30"
    assert rows[0]["open"] == 100.0
    assert rows[0]["high"] == 106.0
    assert rows[0]["low"] == 100.0
    assert rows[0]["close"] == 106.0
    assert rows[0]["volume"] == 225.0


def test_tick_timestamp_treats_naive_kite_timestamp_as_ist():
    timestamp = _tick_timestamp({"exchange_timestamp": datetime(2026, 6, 15, 9, 39, 4)})

    assert timestamp.isoformat() == "2026-06-15T09:39:04+05:30"


def test_reconcile_interval_seconds_follows_timeframe():
    assert reconcile_interval_seconds("minute") == 60
    assert reconcile_interval_seconds("3minute") == 180
    assert reconcile_interval_seconds("5minute") == 300


def test_historical_reconciler_uses_three_day_default_lookback():
    client = FakeHistoricalClient()
    reconciler = HistoricalCandleReconciler(client)
    subscription = LiveInstrument(111, "NIFTY26JUN25000CE", "NFO", "CE")
    reconcile_time = IST.localize(datetime(2026, 6, 15, 9, 20, 30))

    result = reconciler.reconcile([subscription], "3minute", reconcile_time=reconcile_time)

    assert result.candle_count == 0
    assert client.calls[0]["from_date"].isoformat() == "2026-06-12T09:15:00+05:30"
    assert client.calls[0]["to_date"] == reconcile_time
    assert client.calls[0]["interval"] == "3minute"