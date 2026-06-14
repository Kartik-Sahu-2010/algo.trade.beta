"""
Time and timezone utilities.
All market times are IST (Asia/Kolkata) internally.
"""
from __future__ import annotations

from datetime import datetime, time, date, timedelta
from typing import Optional

import pytz

IST = pytz.timezone("Asia/Kolkata")
NSE_OPEN = time(9, 15)
NSE_CLOSE = time(15, 30)


def to_ist(dt: datetime, source_tz: Optional[str] = None) -> datetime:
    """Convert a datetime to IST. If naive, assumes source_tz (default UTC)."""
    if dt.tzinfo is None:
        src = pytz.timezone(source_tz) if source_tz else pytz.UTC
        dt = src.localize(dt)
    return dt.astimezone(IST)


def ist_now() -> datetime:
    return datetime.now(IST)


def make_ist(dt: datetime) -> datetime:
    """Attach IST timezone to a naive datetime without converting."""
    if dt.tzinfo is None:
        return IST.localize(dt)
    return dt.astimezone(IST)


def trading_date(dt: datetime, tz: str = "Asia/Kolkata") -> date:
    """Return the trading date (IST date) for a given datetime."""
    return to_ist(dt, tz).date()


def session_start(trade_date: date, hour: int = 9, minute: int = 15) -> datetime:
    return IST.localize(datetime(trade_date.year, trade_date.month, trade_date.day, hour, minute))


def session_end(trade_date: date, hour: int = 15, minute: int = 30) -> datetime:
    return IST.localize(datetime(trade_date.year, trade_date.month, trade_date.day, hour, minute))


def trade_window_start(
    trade_date: date,
    session_hour: int = 9,
    session_minute: int = 15,
    wait_minutes: int = 50,
) -> datetime:
    """Time after which new trades are allowed (session_start + wait_minutes)."""
    start = session_start(trade_date, session_hour, session_minute)
    return start + timedelta(minutes=wait_minutes)


def force_exit_time(trade_date: date, hour: int = 15, minute: int = 10) -> datetime:
    """No new trades or open positions allowed after this time."""
    return IST.localize(datetime(trade_date.year, trade_date.month, trade_date.day, hour, minute))


def is_market_open(dt: datetime) -> bool:
    """Check if the given datetime falls within NSE market hours (9:15 – 15:30 IST)."""
    ist_dt = to_ist(dt)
    t = ist_dt.time()
    return NSE_OPEN <= t <= NSE_CLOSE


def minutes_since_open(dt: datetime, session_hour: int = 9, session_minute: int = 15) -> float:
    ist_dt = to_ist(dt)
    open_dt = session_start(ist_dt.date(), session_hour, session_minute)
    return (ist_dt - open_dt).total_seconds() / 60
