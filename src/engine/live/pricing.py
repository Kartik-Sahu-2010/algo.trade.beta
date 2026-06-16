"""Price rounding helpers for live broker orders."""
from __future__ import annotations

from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal


def round_to_tick(price: float, tick_size: float, rounding: str = "nearest") -> float:
    """Round a price to a valid exchange tick so Kite does not reject the order.

    ``"down"`` is used for BUY limits so the order never exceeds the intended cap;
    ``"nearest"`` is used for target/stop levels.
    """
    if tick_size <= 0 or price <= 0:
        return float(price)
    tick = Decimal(str(tick_size))
    steps = Decimal(str(price)) / tick
    mode = ROUND_DOWN if rounding == "down" else ROUND_HALF_UP
    return float((steps.to_integral_value(rounding=mode) * tick).quantize(tick))