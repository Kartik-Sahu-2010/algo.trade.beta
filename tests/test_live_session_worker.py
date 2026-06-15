from __future__ import annotations

from datetime import date, datetime

import pandas as pd
import pytz

from scripts.run_live_session import resolve_instruments
from src.engine.live_candles import LiveInstrument, build_candle_rows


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
    assert rows[0]["timestamp"] == "2026-06-15T09:15:00+05:30"
    assert rows[0]["close"] == 108.0