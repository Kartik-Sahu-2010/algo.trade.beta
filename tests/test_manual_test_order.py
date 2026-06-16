from __future__ import annotations

import csv
from datetime import date

from src.core.enums import Side, TradingMode
from src.engine.live_models import OrderSnapshot
from src.engine.live_order_client import KiteOrderClient
from src.engine.manual_test_order import (
    append_test_order_log,
    build_manual_test_order_request,
    limit_price_from_quote,
    position_quantity,
    round_to_tick,
    test_order_log_path as build_test_order_log_path,
    test_order_text_log_path as build_test_order_text_log_path,
    wait_for_terminal_order,
)


def test_manual_test_order_request_is_hard_limited_to_one_limit_share():
    request = build_manual_test_order_request(symbol=" reliance ", exchange="nse", side=Side.BUY, price=1325.05)

    assert request.symbol == "RELIANCE"
    assert request.exchange == "NSE"
    assert request.side == Side.BUY
    assert request.order_type == "LIMIT"
    assert request.quantity == 1
    assert request.price == 1325.05
    assert request.product == "MIS"


def test_manual_test_order_limit_price_uses_depth_with_one_tick_buffer():
    quote = {
        "last_price": 1325.0,
        "depth": {
            "sell": [{"price": 1325.10}],
            "buy": [{"price": 1324.90}],
        },
    }

    assert limit_price_from_quote(quote, Side.BUY) == 1325.15
    assert limit_price_from_quote(quote, Side.SELL) == 1324.85


def test_manual_test_order_limit_price_uses_instrument_tick_size():
    quote = {
        "last_price": 1332.8,
        "depth": {
            "sell": [{"price": 1332.9}],
            "buy": [{"price": 1332.8}],
        },
    }

    assert limit_price_from_quote(quote, Side.BUY, tick_size=0.10) == 1333.0
    assert limit_price_from_quote(quote, Side.SELL, tick_size=0.10) == 1332.7


def test_round_to_tick_rounds_to_nearest_valid_tick():
    assert round_to_tick(1325.123) == 1325.1
    assert round_to_tick(1325.126) == 1325.15


def test_position_quantity_sums_matching_symbol_only():
    positions = {
        "net": [
            {"exchange": "NSE", "tradingsymbol": "RELIANCE", "quantity": 1},
            {"exchange": "NSE", "tradingsymbol": "RELIANCE", "quantity": -1},
            {"exchange": "NFO", "tradingsymbol": "RELIANCE", "quantity": 5},
            {"exchange": "NSE", "tradingsymbol": "TCS", "quantity": 3},
        ]
    }

    assert position_quantity(positions, exchange="NSE", symbol="RELIANCE") == 0


def test_append_test_order_log_writes_separate_dated_csv_and_text_log(tmp_path):
    path = append_test_order_log(
        {
            "event_time": "2026-06-16T10:00:00+05:30",
            "test_id": "abc123",
            "event_type": "BUY_REQUEST",
            "symbol": "RELIANCE",
            "request": {"quantity": 1},
            "error_message": "sample failure",
        },
        base_dir=tmp_path,
        trading_day=date(2026, 6, 16),
    )

    assert path == build_test_order_log_path(tmp_path, date(2026, 6, 16))
    with path.open() as handle:
        rows = list(csv.DictReader(handle))
    assert rows[0]["test_id"] == "abc123"
    assert rows[0]["event_type"] == "BUY_REQUEST"
    assert rows[0]["request"] == '{"quantity":1}'
    text_log = build_test_order_text_log_path(tmp_path, date(2026, 6, 16))
    assert text_log.exists()
    text = text_log.read_text()
    assert "event_type: BUY_REQUEST" in text
    assert "test_id: abc123" in text
    assert "error_message: sample failure" in text
    assert '"quantity": 1' in text


def test_wait_for_terminal_order_returns_complete_snapshot():
    calls = []

    def get_order(order_id: str):
        calls.append(order_id)
        return OrderSnapshot(order_id=order_id, status="COMPLETE")

    snapshot = wait_for_terminal_order(get_order, "K123", timeout_seconds=0.1)

    assert snapshot is not None
    assert snapshot.order_id == "K123"
    assert snapshot.is_success
    assert calls == ["K123"]


class FakeKiteOrders:
    def orders(self):
        return [{"order_id": "K123", "status": "COMPLETE"}]


def test_kite_order_client_get_orders_reads_broker_order_book():
    client = KiteOrderClient(FakeKiteOrders(), mode=TradingMode.LIVE, enable_live_trading=True)

    assert client.get_orders() == [{"order_id": "K123", "status": "COMPLETE"}]