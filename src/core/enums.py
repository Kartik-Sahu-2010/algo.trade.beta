"""All enumerations used across the trading system."""
from enum import Enum


class TradingMode(str, Enum):
    BACKTEST = "BACKTEST"
    PAPER = "PAPER"
    LIVE = "LIVE"


class Side(str, Enum):
    BUY = "BUY"
    SELL = "SELL"
    NONE = "NONE"


class SignalType(str, Enum):
    ENTRY = "ENTRY"
    EXIT = "EXIT"
    NONE = "NONE"


class ExitReason(str, Enum):
    STOP_LOSS = "STOP_LOSS"
    BREAKEVEN = "BREAKEVEN"
    TARGET = "TARGET"
    FORCE_EXIT = "FORCE_EXIT"
    EOD_EXIT = "EOD_EXIT"
    MANUAL = "MANUAL"
    TREND_INVALID = "TREND_INVALID"
    NEW_DAY = "NEW_DAY"


class StrategyState(str, Enum):
    IDLE = "IDLE"
    READY_FOR_PULLBACK = "READY_FOR_PULLBACK"
    SETUP_ACTIVE = "SETUP_ACTIVE"
    IN_TRADE = "IN_TRADE"


class FillPolicy(str, Enum):
    CONSERVATIVE = "CONSERVATIVE"      # stop wins when both SL/target in same candle
    OPTIMISTIC = "OPTIMISTIC"          # target wins when both in same candle
    INTRABAR_UNKNOWN = "INTRABAR_UNKNOWN"  # mark trade as ambiguous


class TradeStatus(str, Enum):
    OPEN = "OPEN"
    CLOSED = "CLOSED"
    CANCELLED = "CANCELLED"
    AMBIGUOUS = "AMBIGUOUS"


class OrderType(str, Enum):
    MARKET = "MARKET"
    LIMIT = "LIMIT"
    SL = "SL"
    SL_M = "SL-M"


class OrderStatus(str, Enum):
    PENDING = "PENDING"
    OPEN = "OPEN"
    TRIGGER_PENDING = "TRIGGER PENDING"
    COMPLETE = "COMPLETE"
    REJECTED = "REJECTED"
    CANCELLED = "CANCELLED"
