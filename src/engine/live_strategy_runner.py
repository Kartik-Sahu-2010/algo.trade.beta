"""Live closed-candle strategy runner for Paper/Live sessions."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from threading import Thread
from typing import Callable, Mapping, Optional

import pandas as pd

from config.settings import LiveExecutionConfig, StrategyConfig
from src.core.exceptions import RiskViolationError
from src.core.logger import get_logger
from src.core.models import Signal, Trade
from src.core.time_utils import ist_now, to_ist
from src.engine.live_audit import LiveCsvAuditLogger
from src.engine.live_candles import LiveInstrument
from src.engine.live_execution import LiveSignalExecutor
from src.engine.live_models import LiveExecutionResult
from src.engine.risk_manager import RiskManager
from src.indicators.daily_reset_ema import add_daily_reset_emas
from src.strategies.base import BaseStrategy

logger = get_logger(__name__)


StatusCallback = Callable[[dict[str, object]], None]


@dataclass(slots=True)
class LiveInstrumentRuntime:
    instrument: LiveInstrument
    strategy_config: StrategyConfig
    strategy: BaseStrategy
    executor: LiveSignalExecutor
    warmed_up: bool = False
    last_processed_candle_at: Optional[datetime] = None
    monitor_thread: Optional[Thread] = None


class LiveStrategyRunner:
    """Turns reconciled closed candles into strategy signals and live execution calls."""

    def __init__(
        self,
        runtimes: list[LiveInstrumentRuntime],
        risk_manager: RiskManager,
        audit_logger: LiveCsvAuditLogger,
        live_config: LiveExecutionConfig,
        status_callback: StatusCallback | None = None,
        start_exit_monitor: bool = True,
        halt_callback: Callable[[], None] | None = None,
    ) -> None:
        self._runtimes = {runtime.instrument.instrument_token: runtime for runtime in runtimes}
        self._risk = risk_manager
        self._audit = audit_logger
        self._live_config = live_config
        self._status_callback = status_callback
        self._start_exit_monitor = start_exit_monitor
        self._halt_callback = halt_callback

    def process_snapshot(
        self,
        rows: list[Mapping[str, object]],
        reconcile_time: datetime | None = None,
    ) -> list[LiveExecutionResult]:
        current_reconcile_time = reconcile_time or ist_now()
        results: list[LiveExecutionResult] = []
        logger.debug(
            "Live strategy snapshot processing started rows={} instruments={} reconcile_time={}",
            len(rows),
            len(self._runtimes),
            current_reconcile_time.isoformat(),
        )

        for token, runtime in self._runtimes.items():
            df = self._prepared_dataframe(rows, token, runtime.strategy_config)
            if df.empty:
                logger.debug(
                    "Live strategy snapshot skipped empty dataframe symbol={} token={}",
                    runtime.instrument.tradingsymbol,
                    token,
                )
                continue
            results.extend(self._process_instrument(runtime, df, current_reconcile_time))

        logger.debug(
            "Live strategy snapshot processing completed results={}",
            [result.status for result in results],
        )
        return results

    def _process_instrument(
        self,
        runtime: LiveInstrumentRuntime,
        df: pd.DataFrame,
        reconcile_time: datetime,
    ) -> list[LiveExecutionResult]:
        results: list[LiveExecutionResult] = []
        execute_signals = runtime.warmed_up
        processed = 0
        errors = 0
        candidate_indices = self._candidate_indices(runtime, df)
        logger.info(
            "Live strategy instrument processing symbol={} token={} rows={} candidates={} warmed_up={} last_processed={}",
            runtime.instrument.tradingsymbol,
            runtime.instrument.instrument_token,
            len(df),
            len(candidate_indices),
            runtime.warmed_up,
            runtime.last_processed_candle_at.isoformat() if runtime.last_processed_candle_at else "",
        )

        for idx in candidate_indices:
            row = df.iloc[idx]
            candle_time = to_ist(row["timestamp"].to_pydatetime() if hasattr(row["timestamp"], "to_pydatetime") else row["timestamp"])
            self._audit_candle(runtime, row, reconcile_time)

            position_size = self._open_trade_count()
            self._risk.reset_daily(candle_time.date())
            runtime.last_processed_candle_at = candle_time
            processed += 1
            try:
                signal = runtime.strategy.on_candle(df, idx, position_size)
            except Exception as exc:
                logger.exception("Live strategy failed for {} at {}: {}", runtime.instrument.tradingsymbol, candle_time, exc)
                self._log_failure(
                    runtime,
                    component="STRATEGY",
                    reason="Strategy failed while processing closed candle",
                    exc=exc,
                    recovery_action="Skip this candle, continue monitoring future closed candles, and inspect strategy code/audit data",
                )
                self._emit_status(
                    {
                        "last_strategy_event": "STRATEGY_ERROR",
                        "last_strategy_symbol": runtime.instrument.tradingsymbol,
                        "last_signal_reason": str(exc),
                    }
                )
                errors += 1
                continue

            if not signal or not signal.is_entry:
                self._audit_no_signal(runtime, row, position_size, reconcile_time)
                continue
            logger.info(
                "Live strategy signal emitted symbol={} token={} candle_time={} entry={} stop={} target={} execute_signals={}",
                signal.symbol,
                runtime.instrument.instrument_token,
                signal.timestamp.isoformat(),
                signal.entry_price,
                signal.stop_loss,
                signal.target,
                execute_signals,
            )
            if not execute_signals:
                self._audit_warmup_signal(runtime, signal, reconcile_time)
                continue

            result = self._execute_signal(runtime, signal, candle_time)
            results.append(result)
            if result.status == "ERROR":
                errors += 1

        if not runtime.warmed_up:
            runtime.warmed_up = True
            if runtime.last_processed_candle_at is None and not df.empty:
                runtime.last_processed_candle_at = to_ist(df.iloc[-1]["timestamp"].to_pydatetime())
            self._emit_status(
                {
                    "last_strategy_event": "WARMED_UP" if errors == 0 else "WARMUP_ERROR",
                    "last_strategy_symbol": runtime.instrument.tradingsymbol,
                    "strategy_error_count": errors,
                    "last_processed_candle_at": runtime.last_processed_candle_at.isoformat() if runtime.last_processed_candle_at else "",
                }
            )
        elif processed and not results and errors == 0:
            self._emit_status(
                {
                    "last_strategy_event": "CANDLES_PROCESSED",
                    "last_strategy_symbol": runtime.instrument.tradingsymbol,
                    "processed_candles": processed,
                    "last_processed_candle_at": runtime.last_processed_candle_at.isoformat() if runtime.last_processed_candle_at else "",
                }
            )
        elif processed and not results:
            self._emit_status(
                {
                    "last_strategy_event": "PROCESSING_ERROR",
                    "last_strategy_symbol": runtime.instrument.tradingsymbol,
                    "processed_candles": processed,
                    "strategy_error_count": errors,
                    "last_processed_candle_at": runtime.last_processed_candle_at.isoformat() if runtime.last_processed_candle_at else "",
                }
            )

        return results

    def _execute_signal(
        self,
        runtime: LiveInstrumentRuntime,
        signal: Signal,
        candle_time: datetime,
    ) -> LiveExecutionResult:
        try:
            self._risk.validate_signal(signal, candle_time.date(), self._open_trade_count())
        except RiskViolationError as exc:
            self._audit.log_failure(
                {
                    "event_time": ist_now(),
                    "session_id": runtime.executor.session_id,
                    "mode": runtime.strategy_config.mode.value,
                    "component": "RISK_MANAGER",
                    "severity": "WARN",
                    "reason": "Live signal rejected by risk manager",
                    "exception_type": exc.__class__.__name__,
                    "message": str(exc),
                    "recovery_action": "Skip signal and continue monitoring closed candles",
                }
            )
            self._emit_status({"last_strategy_event": "SIGNAL_REJECTED", "last_strategy_symbol": signal.symbol, "last_signal_reason": str(exc)})
            return LiveExecutionResult(status="SKIPPED", reason=str(exc), tick=None)

        try:
            result = runtime.executor.execute_signal(
                signal,
                quantity=runtime.strategy_config.quantity,
                instrument_token=runtime.instrument.instrument_token,
            )
        except Exception as exc:
            logger.exception("Live signal execution failed for {}: {}", signal.symbol, exc)
            self._log_failure(
                runtime,
                component="LIVE_EXECUTOR",
                reason="Live signal execution failed",
                exc=exc,
                recovery_action="Check Kite order book/positions manually, then continue or stop the worker from dashboard",
            )
            self._emit_status(
                {
                    "last_strategy_event": "SIGNAL_ERROR",
                    "last_strategy_symbol": signal.symbol,
                    "last_signal_at": signal.timestamp.isoformat(),
                    "last_signal_reason": str(exc),
                }
            )
            return LiveExecutionResult(status="ERROR", reason=str(exc), tick=None)

        self._emit_status(
            {
                "last_strategy_event": f"SIGNAL_{result.status}",
                "last_strategy_symbol": signal.symbol,
                "last_signal_at": signal.timestamp.isoformat(),
                "last_signal_reason": result.reason,
            }
        )
        logger.info(
            "Live signal execution result symbol={} candle_time={} status={} reason={} trade_id={}",
            signal.symbol,
            candle_time.isoformat(),
            result.status,
            result.reason,
            result.trade_id,
        )

        if result.status == "OPEN" and result.trade is not None and self._start_exit_monitor:
            self._start_monitor_thread(runtime, result.trade)
        return result

    def _start_monitor_thread(self, runtime: LiveInstrumentRuntime, trade: Trade) -> None:
        if runtime.monitor_thread and runtime.monitor_thread.is_alive():
            return

        def monitor() -> None:
            try:
                result = runtime.executor.monitor_trade_until_exit(trade, runtime.instrument.instrument_token, timeout_seconds=None)
                if result.status == "CLOSED" and result.trade and result.trade.exit_time:
                    self._risk.record_trade_pnl(result.trade.exit_time.date(), result.trade.pnl)
                status_updates = {
                    "last_strategy_event": f"TRADE_{result.status}",
                    "last_strategy_symbol": runtime.instrument.tradingsymbol,
                    "last_trade_id": result.trade_id,
                    "last_trade_reason": result.reason,
                }
                if result.status == "EXIT_PENDING":
                    status_updates.update(
                        {
                            "status": "ERROR",
                            "message": "Exit order pending; manual broker reconciliation required",
                        }
                    )
                self._emit_status(status_updates)
                if result.status == "EXIT_PENDING" and self._halt_callback is not None:
                    self._halt_callback()
            except Exception as exc:
                logger.exception("Live exit monitor failed for {} trade {}: {}", runtime.instrument.tradingsymbol, trade.trade_id, exc)
                self._log_failure(
                    runtime,
                    component="EXIT_MONITOR",
                    reason="Live exit monitor failed",
                    exc=exc,
                    recovery_action="Check Kite order book/positions manually and use kill switch if needed",
                )
                self._emit_status(
                    {
                        "last_strategy_event": "TRADE_MONITOR_ERROR",
                        "last_strategy_symbol": runtime.instrument.tradingsymbol,
                        "last_trade_id": trade.trade_id,
                        "last_trade_reason": str(exc),
                    }
                )

        runtime.monitor_thread = Thread(target=monitor, name=f"live-exit-monitor-{runtime.instrument.instrument_token}", daemon=True)
        runtime.monitor_thread.start()
        logger.info(
            "Live exit monitor thread started symbol={} token={} trade_id={}",
            runtime.instrument.tradingsymbol,
            runtime.instrument.instrument_token,
            trade.trade_id,
        )

    def _candidate_indices(self, runtime: LiveInstrumentRuntime, df: pd.DataFrame) -> list[int]:
        if runtime.last_processed_candle_at is None:
            return list(range(len(df)))
        timestamps = pd.to_datetime(df["timestamp"])
        return [idx for idx, ts in enumerate(timestamps) if to_ist(ts.to_pydatetime()) > runtime.last_processed_candle_at]

    def _open_trade_count(self) -> int:
        return sum(1 for runtime in self._runtimes.values() if runtime.executor.active_trade and runtime.executor.active_trade.is_open)

    def _prepared_dataframe(
        self,
        rows: list[Mapping[str, object]],
        instrument_token: int,
        config: StrategyConfig,
    ) -> pd.DataFrame:
        token_rows = [dict(row) for row in rows if int(row.get("instrument_token") or 0) == instrument_token]
        if not token_rows:
            return pd.DataFrame()
        df = pd.DataFrame(token_rows)
        df["timestamp"] = pd.to_datetime(df["timestamp"])
        if df["timestamp"].dt.tz is None:
            df["timestamp"] = df["timestamp"].dt.tz_localize(config.timezone)
        else:
            df["timestamp"] = df["timestamp"].dt.tz_convert(config.timezone)
        numeric_columns = ["open", "high", "low", "close", "volume"]
        for column in numeric_columns:
            df[column] = pd.to_numeric(df[column], errors="coerce")
        df = df.dropna(subset=["timestamp", "open", "high", "low", "close"])
        df = df.sort_values("timestamp").drop_duplicates(subset=["timestamp"], keep="last").reset_index(drop=True)
        return add_daily_reset_emas(
            df,
            fast_length=config.fast_ema_length,
            slow_length=config.slow_ema_length,
            timezone=config.timezone,
            overwrite=True,
        )

    def _audit_candle(self, runtime: LiveInstrumentRuntime, row: pd.Series, reconcile_time: datetime) -> None:
        fast_col = f"ema{runtime.strategy_config.fast_ema_length}"
        slow_col = f"ema{runtime.strategy_config.slow_ema_length}"
        self._audit.log_candle(
            {
                "event_time": ist_now(),
                "session_id": runtime.executor.session_id,
                "mode": runtime.strategy_config.mode.value,
                "candle_time": row["timestamp"],
                "source": row.get("source", "KITE_HISTORICAL_RECONCILE"),
                "symbol": runtime.instrument.tradingsymbol,
                "instrument_token": runtime.instrument.instrument_token,
                "strategy_key": runtime.strategy_config.strategy_key,
                "timeframe": runtime.strategy_config.timeframe,
                "open": row["open"],
                "high": row["high"],
                "low": row["low"],
                "close": row["close"],
                "volume": row.get("volume", ""),
                "fast_ema": row[fast_col],
                "slow_ema": row[slow_col],
                "historical_reconcile_ts": reconcile_time,
            }
        )

    def _audit_warmup_signal(self, runtime: LiveInstrumentRuntime, signal: Signal, reconcile_time: datetime) -> None:
        self._audit.log_trade(
            {
                "event_time": ist_now(),
                "session_id": runtime.executor.session_id,
                "mode": runtime.strategy_config.mode.value,
                "event_type": "WARMUP_SIGNAL_SKIPPED",
                "reason": "Historical startup signal skipped; worker only executes newly closed candles after warmup",
                "symbol": signal.symbol,
                "instrument_token": runtime.instrument.instrument_token,
                "strategy_key": runtime.strategy_config.strategy_key,
                "timeframe": runtime.strategy_config.timeframe,
                "candle_time": signal.timestamp,
                "strategy_entry": signal.entry_price,
                "stop_loss": signal.stop_loss,
                "target_price": signal.target,
                "quantity": runtime.strategy_config.quantity,
                "price_check_interval_ms": self._live_config.price_check_interval_ms,
                "order_checks_per_second": self._live_config.order_checks_per_second,
                "historical_reconcile_ts": reconcile_time,
            }
        )

    def _audit_no_signal(
        self,
        runtime: LiveInstrumentRuntime,
        row: pd.Series,
        position_size: int,
        reconcile_time: datetime,
    ) -> None:
        fast_col = f"ema{runtime.strategy_config.fast_ema_length}"
        slow_col = f"ema{runtime.strategy_config.slow_ema_length}"
        strategy_state = getattr(runtime.strategy, "state", "UNAVAILABLE")
        state_value = getattr(strategy_state, "value", strategy_state)
        self._audit.log_trade(
            {
                "event_time": ist_now(),
                "session_id": runtime.executor.session_id,
                "mode": runtime.strategy_config.mode.value,
                "event_type": "NO_SIGNAL",
                "reason": "Strategy returned no entry signal for processed closed candle",
                "symbol": runtime.instrument.tradingsymbol,
                "instrument_token": runtime.instrument.instrument_token,
                "strategy_key": runtime.strategy_config.strategy_key,
                "timeframe": runtime.strategy_config.timeframe,
                "candle_time": row["timestamp"],
                "open": row.get("open", ""),
                "high": row.get("high", ""),
                "low": row.get("low", ""),
                "close": row.get("close", ""),
                "fast_ema": row.get(fast_col, ""),
                "slow_ema": row.get(slow_col, ""),
                "quantity": runtime.strategy_config.quantity,
                "position_size": position_size,
                "strategy_state": state_value,
                "price_check_interval_ms": self._live_config.price_check_interval_ms,
                "order_checks_per_second": self._live_config.order_checks_per_second,
                "historical_reconcile_ts": reconcile_time,
            }
        )

    def _log_failure(
        self,
        runtime: LiveInstrumentRuntime,
        component: str,
        reason: str,
        exc: Exception,
        recovery_action: str,
        severity: str = "ERROR",
    ) -> None:
        self._audit.log_failure(
            {
                "event_time": ist_now(),
                "session_id": runtime.executor.session_id,
                "mode": runtime.strategy_config.mode.value,
                "component": component,
                "severity": severity,
                "reason": reason,
                "exception_type": exc.__class__.__name__,
                "message": str(exc),
                "recovery_action": recovery_action,
            }
        )

    def _emit_status(self, updates: dict[str, object]) -> None:
        if self._status_callback:
            self._status_callback(updates)