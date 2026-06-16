"""Manual one-share Kite order test helpers."""
from __future__ import annotations

import csv
import json
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from time import monotonic, sleep
from typing import Any, Callable, Mapping, Optional
from urllib.error import URLError
from urllib.request import urlopen

from src.core.enums import Side
from src.core.time_utils import ist_now
from src.engine.live_models import OrderRequest, OrderSnapshot


TEST_ORDER_COLUMNS = [
    "event_time", "test_id", "event_type", "mode", "exchange", "symbol", "side",
    "quantity", "order_type", "product", "variety", "validity", "order_id", "status",
    "filled_quantity", "pending_quantity", "average_price", "price", "trigger_price",
    "status_message", "public_ipv4", "public_ip_auto", "net_position_before",
    "net_position_after", "equity_cash", "order_count_today", "tick_size", "request", "response",
    "error_type", "error_message",
]


def build_manual_test_order_request(
    *,
    symbol: str,
    exchange: str,
    side: Side,
    price: float,
    product: str = "MIS",
    variety: str = "regular",
    validity: str = "DAY",
    tag: str = "ATBTEST",
) -> OrderRequest:
    clean_symbol = symbol.strip().upper()
    clean_exchange = exchange.strip().upper()
    if not clean_symbol:
        raise ValueError("Test order symbol is required")
    if side not in {Side.BUY, Side.SELL}:
        raise ValueError("Manual test order only supports BUY or SELL")
    if price <= 0:
        raise ValueError("Manual test order limit price must be positive")
    return OrderRequest(
        symbol=clean_symbol,
        exchange=clean_exchange,
        side=side,
        order_type="LIMIT",
        quantity=1,
        product=product,
        variety=variety,
        validity=validity,
        price=price,
        tag=f"{tag}{side.value[:1]}"[:20],
    )


def limit_price_from_quote(quote: Mapping[str, Any], side: Side, tick_size: float = 0.05, buffer_ticks: int = 1) -> float:
    if tick_size <= 0:
        tick_size = 0.05
    depth_side = "sell" if side == Side.BUY else "buy"
    reference = _depth_price(quote, depth_side) or _positive_float(quote.get("last_price"))
    if reference <= 0:
        raise ValueError("A positive quote price is required for the manual test limit order")
    offset = max(0, buffer_ticks) * tick_size
    raw_price = reference + offset if side == Side.BUY else max(tick_size, reference - offset)
    return round_to_tick(raw_price, tick_size)


def round_to_tick(price: float, tick_size: float = 0.05) -> float:
    if tick_size <= 0 or price <= 0:
        return float(price)
    tick = Decimal(str(tick_size))
    steps = Decimal(str(price)) / tick
    return float((steps.to_integral_value(rounding=ROUND_HALF_UP) * tick).quantize(tick))


def test_order_log_path(base_dir: str | Path = "logs/test_orders", trading_day: Optional[date] = None) -> Path:
    day = trading_day or ist_now().date()
    return Path(base_dir) / day.isoformat() / f"test_order_audit_{day.isoformat()}.csv"


def test_order_text_log_path(base_dir: str | Path = "logs/test_orders", trading_day: Optional[date] = None) -> Path:
    day = trading_day or ist_now().date()
    return Path(base_dir) / day.isoformat() / f"test_order_diagnostics_{day.isoformat()}.log"


def append_test_order_log(
    row: Mapping[str, Any],
    *,
    base_dir: str | Path = "logs/test_orders",
    trading_day: Optional[date] = None,
) -> Path:
    path = test_order_log_path(base_dir, trading_day)
    path.parent.mkdir(parents=True, exist_ok=True)
    exists = path.exists() and path.stat().st_size > 0
    prepared = {column: _serialize(row.get(column, "")) for column in TEST_ORDER_COLUMNS}
    with path.open("a", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=TEST_ORDER_COLUMNS)
        if not exists:
            writer.writeheader()
        writer.writerow(prepared)
    append_test_order_text_log(row, base_dir=base_dir, trading_day=trading_day)
    return path


def append_test_order_text_log(
    row: Mapping[str, Any],
    *,
    base_dir: str | Path = "logs/test_orders",
    trading_day: Optional[date] = None,
) -> Path:
    path = test_order_text_log_path(base_dir, trading_day)
    path.parent.mkdir(parents=True, exist_ok=True)
    event_time = _serialize(row.get("event_time")) or ist_now().isoformat()
    event_type = _serialize(row.get("event_type")) or "UNKNOWN"
    test_id = _serialize(row.get("test_id")) or ""
    with path.open("a", encoding="utf-8") as handle:
        handle.write("\n")
        handle.write("=" * 96 + "\n")
        handle.write(f"event_time: {event_time}\n")
        handle.write(f"event_type: {event_type}\n")
        if test_id:
            handle.write(f"test_id: {test_id}\n")
        handle.write("-" * 96 + "\n")
        for key in TEST_ORDER_COLUMNS:
            if key == "event_time":
                continue
            value = row.get(key, "")
            if value in (None, "", {}, []):
                continue
            if key in {"request", "response"}:
                handle.write(f"{key}:\n{_pretty_json(value)}\n")
            else:
                handle.write(f"{key}: {_serialize(value)}\n")
        extras = sorted(set(row.keys()) - set(TEST_ORDER_COLUMNS))
        if extras:
            handle.write("extra_fields:\n")
            for key in extras:
                handle.write(f"  {key}: {_serialize(row.get(key))}\n")
    return path


def position_quantity(positions: Any, *, exchange: str, symbol: str) -> int:
    rows = positions.get("net", []) if isinstance(positions, dict) else positions
    if not isinstance(rows, list):
        return 0
    clean_exchange = exchange.strip().upper()
    clean_symbol = symbol.strip().upper()
    quantity = 0
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        row_symbol = str(row.get("tradingsymbol") or row.get("symbol") or "").upper()
        row_exchange = str(row.get("exchange") or "").upper()
        if row_symbol != clean_symbol:
            continue
        if row_exchange and row_exchange != clean_exchange:
            continue
        try:
            quantity += int(row.get("quantity") or 0)
        except Exception:
            continue
    return quantity


def snapshot_fields(snapshot: Optional[OrderSnapshot]) -> dict[str, Any]:
    if snapshot is None:
        return {}
    return {
        "order_id": snapshot.order_id,
        "status": snapshot.status,
        "filled_quantity": snapshot.filled_quantity,
        "pending_quantity": snapshot.pending_quantity,
        "average_price": snapshot.average_price,
        "price": snapshot.price,
        "trigger_price": snapshot.trigger_price,
        "status_message": snapshot.status_message,
        "response": snapshot.raw,
    }


def wait_for_terminal_order(
    get_order: Callable[[str], Optional[OrderSnapshot]],
    order_id: str,
    *,
    timeout_seconds: float = 5.0,
    poll_interval_seconds: float = 0.5,
) -> Optional[OrderSnapshot]:
    deadline = monotonic() + timeout_seconds
    latest: Optional[OrderSnapshot] = None
    while True:
        latest = get_order(order_id) or latest
        if latest is not None and latest.is_terminal:
            return latest
        if monotonic() >= deadline:
            return latest
        sleep(max(0.1, poll_interval_seconds))


def public_ip_snapshot() -> dict[str, str]:
    return {
        "public_ipv4": _fetch_url("https://api.ipify.org"),
        "public_ip_auto": _fetch_url("https://api64.ipify.org"),
    }


def _depth_price(quote: Mapping[str, Any], side: str) -> float:
    depth = quote.get("depth") if isinstance(quote, Mapping) else None
    levels = depth.get(side, []) if isinstance(depth, Mapping) else []
    if not levels:
        return 0.0
    first = levels[0]
    if not isinstance(first, Mapping):
        return 0.0
    return _positive_float(first.get("price"))


def _positive_float(value: Any) -> float:
    try:
        price = float(value or 0.0)
    except Exception:
        return 0.0
    return price if price > 0 else 0.0


def _fetch_url(url: str) -> str:
    try:
        with urlopen(url, timeout=4) as response:
            return response.read().decode("utf-8", errors="replace").strip()
    except (OSError, URLError) as exc:
        return f"ERROR: {exc}"


def _serialize(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (str, int, float, bool)):
        return str(value)
    try:
        return json.dumps(value, default=str, sort_keys=True, separators=(",", ":"))
    except TypeError:
        return str(value)


def _pretty_json(value: Any) -> str:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return value
    try:
        return json.dumps(value, default=str, indent=2, sort_keys=True)
    except TypeError:
        return str(value)