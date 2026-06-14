"""
Execution engine — drives live or paper trading in real time.
This is a skeleton; full WebSocket integration with Kite requires
additional infrastructure (scheduler, tick aggregator, etc.).
"""
from __future__ import annotations

from src.core.logger import get_logger
from datetime import datetime
from typing import Optional

import pytz

from config.settings import StrategyConfig
from src.brokers.base import Broker
from src.core.enums import ExitReason
from src.core.models import Trade
from src.engine.risk_manager import RiskManager
from src.engine.signal_engine import SignalEngine
from src.engine.trade_manager import TradeManager
from src.engine.portfolio import Portfolio

logger = get_logger(__name__)

IST = pytz.timezone("Asia/Kolkata")


class ExecutionEngine:
    """
    Orchestrates live / paper signal generation and order routing.
    Feed ticks via on_tick(). The engine aggregates them into candles
    and forwards completed candles to SignalEngine.
    """

    def __init__(
        self,
        signal_engine: SignalEngine,
        trade_manager: TradeManager,
        config: StrategyConfig,
    ) -> None:
        self.signal_engine = signal_engine
        self.trade_manager = trade_manager
        self.cfg = config
        logger.info(
            "ExecutionEngine ready  symbol={}  mode={}",
            config.symbol,
            config.mode.value,
        )

    def on_candle_close(self, candle_row) -> Optional[Trade]:
        """
        Call this when a 5-minute (or configured interval) candle closes.
        candle_row: pd.Series with all indicator columns.
        """
        ts: datetime = candle_row["timestamp"]
        if ts.tzinfo is None:
            ts = IST.localize(ts)
        trade_date = ts.astimezone(IST).date()

        # Check force exit
        force_exit_dt = IST.localize(
            datetime(
                trade_date.year,
                trade_date.month,
                trade_date.day,
                self.cfg.force_exit_hour,
                self.cfg.force_exit_minute,
            )
        )

        # Force close any open trades
        if ts >= force_exit_dt:
            for trade in self.trade_manager.get_open_trades():
                logger.info("Force exit at {} for trade {}", ts, trade.trade_id)
                self.trade_manager.close_trade(
                    trade,
                    float(candle_row["close"]),
                    ExitReason.FORCE_EXIT,
                    trade_date,
                )
            return None

        # Generate signal
        position_size = len(self.trade_manager.get_open_trades())
        self.signal_engine.set_position_size(position_size)
        signal = self.signal_engine.on_new_candle(candle_row)

        if signal and signal.is_entry:
            return self.trade_manager.process_signal(signal, trade_date)

        return None
