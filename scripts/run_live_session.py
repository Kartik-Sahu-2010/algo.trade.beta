#!/usr/bin/env python3
"""Run the Paper/Live WebSocket worker as a separate process.

This process owns KiteTicker subscription and heartbeat status. Streamlit starts
and stops it, but trading/session state survives Streamlit page reruns.
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import time
from datetime import date, datetime
from pathlib import Path
from queue import Empty, Full, Queue
from threading import Event, Lock
from typing import Any

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dotenv import load_dotenv

from config.settings import AppSettings, KiteSettings, LiveExecutionConfig, StrategyConfig
from src.core.enums import FillPolicy, TradingMode
from src.core.logger import get_logger, setup_logging
from src.core.time_utils import ist_now, make_ist, to_ist
from src.engine.live_audit import LiveCsvAuditLogger
from src.engine.live_candles import (
    DEFAULT_CANDLE_LOOKBACK_DAYS,
    HistoricalCandleReconciler,
    LiveInstrument,
    WebSocketCandleBuilder,
    reconcile_interval_seconds as candle_reconcile_interval_seconds,
)
from src.engine.fake_order_client import FakeLiveOrderClient
from src.engine.live_execution import LatestTickStore, LiveSignalExecutor
from src.engine.live_io import QueuedCsvAppendWriter, QueuedCsvSnapshotWriter, QueuedJsonSnapshotWriter
from src.engine.live_models import MarketTick
from src.engine.live_order_client import KiteOrderClient
from src.engine.live_strategy_runner import LiveInstrumentRuntime, LiveStrategyRunner
from src.engine.risk_manager import RiskManager
from src.strategies.registry import create_strategy

logger = get_logger(__name__)

class StatusWriter:
    def __init__(self, status_path: Path, session_id: str, mode: TradingMode) -> None:
        self.status_path = status_path
        self.session_id = session_id
        self.mode = mode
        self._lock = Lock()
        self._writer = QueuedJsonSnapshotWriter(status_path, name="live-status-writer")
        self._last_tick_status_write_at = 0.0
        self._state: dict[str, Any] = {
            "session_id": session_id,
            "mode": mode.value,
            "status": "STARTING",
            "started_at": ist_now().isoformat(),
            "updated_at": ist_now().isoformat(),
            "pid": os.getpid(),
            "subscribed_tokens": [],
            "symbols": [],
            "tick_count": 0,
            "last_tick_at": "",
            "candle_count": 0,
            "last_candle_at": "",
            "last_reconcile_at": "",
            "message": "Starting live worker",
        }

    def update(self, **updates: Any) -> None:
        with self._lock:
            self._state.update(updates)
            self._state["updated_at"] = ist_now().isoformat()
            snapshot = dict(self._state)
        self._writer.write(snapshot)

    def current_status(self) -> str:
        with self._lock:
            return str(self._state.get("status", ""))

    def increment_tick(self, tick_time: str) -> None:
        with self._lock:
            tick_count = int(self._state.get("tick_count", 0)) + 1
            self._state.update(
                {
                    "tick_count": tick_count,
                    "last_tick_at": tick_time,
                    "status": "RUNNING",
                    "updated_at": ist_now().isoformat(),
                }
            )
            current_time = time.monotonic()
            if current_time - self._last_tick_status_write_at < 1.0:
                return
            self._last_tick_status_write_at = current_time
            snapshot = dict(self._state)
        self._writer.write(snapshot)

    def close(self) -> None:
        self._writer.close()


class TickCsvWriter:
    columns = ["event_time", "instrument_token", "symbol", "last_price", "best_bid", "best_ask", "volume"]

    def __init__(self, path: Path) -> None:
        self.path = path
        self._writer = QueuedCsvAppendWriter(path, self.columns, name="live-tick-csv-writer")

    def write(self, row: dict[str, Any]) -> None:
        self._writer.write(row)

    def close(self) -> None:
        self._writer.close()


class CandleSnapshotWriter:
    columns = [
        "reconcile_time",
        "source",
        "instrument_token",
        "symbol",
        "timestamp",
        "open",
        "high",
        "low",
        "close",
        "volume",
        "oi",
    ]

    def __init__(self, path: Path) -> None:
        self.path = path
        self._writer = QueuedCsvSnapshotWriter(path, self.columns, name="live-candle-snapshot-writer")

    def write_snapshot(self, rows: list[dict[str, Any]]) -> None:
        self._writer.write_snapshot(rows)

    def close(self) -> None:
        self._writer.close()


def _candle_key(row: dict[str, Any]) -> tuple[int, str]:
    return int(row.get("instrument_token") or 0), str(row.get("timestamp") or "")


def _merge_candle_rows(
    rows_by_key: dict[tuple[int, str], dict[str, Any]],
    rows: list[dict[str, Any]],
    *,
    replace_historical: bool,
) -> None:
    for row in rows:
        key = _candle_key(row)
        if key[0] <= 0 or not key[1]:
            continue
        existing = rows_by_key.get(key)
        if not replace_historical and existing and existing.get("source") == "KITE_HISTORICAL_RECONCILE":
            continue
        rows_by_key[key] = dict(row)


def _sorted_candle_rows(rows_by_key: dict[tuple[int, str], dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(rows_by_key.values(), key=lambda row: (str(row.get("symbol", "")), str(row.get("timestamp", ""))))


def _candle_period(rows: list[dict[str, Any]]) -> tuple[str, str]:
    timestamps = [str(row.get("timestamp", "")) for row in rows if row.get("timestamp")]
    if not timestamps:
        return "", ""
    return min(timestamps), max(timestamps)


def _drain_socket_candle_queue(queue: Queue[dict[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    while True:
        try:
            rows.append(queue.get_nowait())
        except Empty:
            return rows


def _close_worker_io(
    status: StatusWriter,
    tick_writer: TickCsvWriter,
    candle_writer: CandleSnapshotWriter,
    audit: LiveCsvAuditLogger,
) -> None:
    audit.close()
    tick_writer.close()
    candle_writer.close()
    status.close()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run Paper/Live Kite WebSocket worker")
    parser.add_argument("--config", required=True, help="Frozen dashboard config JSON path")
    parser.add_argument("--session-id", required=True)
    parser.add_argument("--status-path", required=True)
    parser.add_argument("--tick-log-path", required=True)
    return parser.parse_args()


def load_config(path: str | Path) -> dict[str, Any]:
    return json.loads(Path(path).read_text())


def _log_worker_config_summary(config: dict[str, Any], mode: TradingMode, session_id: str) -> None:
    common = config.get("common", {})
    execution = config.get("execution", {})
    logger.info(
        "Live worker config loaded session_id={} mode={} strategy={} asset_type={} symbol={} exchange={} timeframe={} option={} qty={} max_trades={} audit_dir={}",
        session_id,
        mode.value,
        common.get("strategy_key"),
        common.get("asset_type"),
        common.get("symbol"),
        common.get("exchange"),
        common.get("timeframe"),
        {
            "underlying": common.get("opt_underlying"),
            "expiry": str(common.get("opt_expiry", "")),
            "strike": common.get("opt_strike"),
            "type": common.get("opt_type"),
        }
        if common.get("asset_type") == "Option"
        else "",
        common.get("effective_qty") or common.get("qty"),
        common.get("max_trades"),
        execution.get("audit_log_dir"),
    )
    logger.debug(
        "Live worker execution config session_id={} entry_bandwidth={} entry_wait={} order_poll={} entry_order_timeout={} exit_timeout={} tick_watchdog_ms={} max_tick_age={} target_order={} protective_stop={} stop_market={}",
        session_id,
        execution.get("entry_bandwidth_points"),
        execution.get("entry_wait_timeout_seconds"),
        execution.get("order_checks_per_second"),
        execution.get("entry_order_timeout_seconds"),
        execution.get("exit_timeout_seconds"),
        execution.get("price_check_interval_ms"),
        execution.get("max_tick_age_seconds"),
        execution.get("place_target_order"),
        execution.get("place_protective_stop"),
        execution.get("use_stop_market"),
    )


def log_worker_failure(
    audit: LiveCsvAuditLogger,
    session_id: str,
    mode: TradingMode,
    component: str,
    reason: str,
    recovery_action: str,
    exc: Exception | None = None,
    message: str = "",
    severity: str = "ERROR",
) -> None:
    audit.log_failure(
        {
            "event_time": ist_now(),
            "session_id": session_id,
            "mode": mode.value,
            "component": component,
            "severity": severity,
            "reason": reason,
            "exception_type": exc.__class__.__name__ if exc else "",
            "message": str(exc) if exc else message,
            "recovery_action": recovery_action,
        }
    )


def _expiry_date(raw: Any) -> date:
    if isinstance(raw, date):
        return raw
    return date.fromisoformat(str(raw))


def _safe_tick_size(row: Any) -> float:
    """Instrument tick size from a Kite instruments row, defaulting to 0.05."""
    try:
        value = float(row.get("tick_size", 0.0) or 0.0)
    except Exception:
        value = 0.0
    return value if value > 0 else 0.05


def resolve_instruments(kite: Any, config: dict[str, Any]) -> list[LiveInstrument]:
    common = config.get("common", config)
    asset_type = str(common.get("asset_type", "Stock / Index"))
    exchange = str(common.get("exchange", "NSE"))

    if asset_type != "Option":
        symbol = str(common.get("symbol", "")).upper()
        instruments = pd.DataFrame(kite.instruments(exchange))
        mask = (instruments["tradingsymbol"].astype(str).str.upper() == symbol) & (instruments["exchange"].astype(str).str.upper() == exchange.upper())
        matches = instruments[mask]
        if matches.empty:
            raise RuntimeError(f"Instrument not found for {exchange}:{symbol}. Use an exact Kite tradingsymbol for live worker.")
        row = matches.iloc[0]
        return [
            LiveInstrument(
                int(row["instrument_token"]),
                str(row["tradingsymbol"]),
                exchange,
                tick_size=_safe_tick_size(row),
            )
        ]

    underlying = str(common.get("opt_underlying", "NIFTY"))
    expiry = _expiry_date(common.get("opt_expiry"))
    strike = float(common.get("opt_strike"))
    opt_type = str(common.get("opt_type", "CE"))
    option_types = ["CE", "PE"] if opt_type == "BOTH" else [opt_type]

    instruments = pd.DataFrame(kite.instruments("NFO"))
    instruments["expiry_date"] = pd.to_datetime(instruments["expiry"]).dt.date
    instruments["strike"] = instruments["strike"].astype(float)

    subscriptions: list[LiveInstrument] = []
    for side in option_types:
        mask = (
            (instruments["name"] == underlying)
            & (instruments["instrument_type"] == side)
            & (instruments["expiry_date"] == expiry)
            & (instruments["strike"] == strike)
        )
        matches = instruments[mask]
        if matches.empty:
            raise RuntimeError(f"NFO contract not found: {underlying} {int(strike)} {side} {expiry}")
        row = matches.iloc[0]
        subscriptions.append(
            LiveInstrument(
                instrument_token=int(row["instrument_token"]),
                tradingsymbol=str(row["tradingsymbol"]),
                exchange="NFO",
                option_type=side,
                tick_size=_safe_tick_size(row),
            )
        )
    return subscriptions


def _tick_timestamp(raw: dict[str, Any]) -> datetime:
    value = raw.get("exchange_timestamp") or raw.get("last_trade_time")
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return make_ist(value)
        return to_ist(value)
    return ist_now()


def _depth_price(raw: dict[str, Any], side: str) -> float:
    depth = raw.get("depth") or {}
    levels = depth.get(side) or []
    if not levels:
        return 0.0
    try:
        return float(levels[0].get("price") or 0.0)
    except Exception:
        return 0.0


def _date_from_config(raw: Any, default: date) -> date:
    if isinstance(raw, date):
        return raw
    if not raw:
        return default
    return date.fromisoformat(str(raw))


def _strategy_config_for_instrument(
    config: dict[str, Any],
    instrument: LiveInstrument,
    mode: TradingMode,
) -> StrategyConfig:
    common = config.get("common", {})
    return StrategyConfig(
        strategy_key=str(common.get("strategy_key", "daily_reset_ema_pullback")),
        fast_ema_length=int(common.get("fast_ema", 20)),
        slow_ema_length=int(common.get("slow_ema", 50)),
        risk_reward=float(common.get("rr", 4.0)),
        use_date_filter=True,
        from_date=_date_from_config(common.get("from_date"), date.today()),
        to_date=_date_from_config(common.get("to_date"), date.today()),
        session_start_hour=9,
        session_start_minute=15,
        wait_minutes_after_open=int(common.get("wait_min", 50)),
        force_exit_hour=int(common.get("force_exit_h", 15)),
        force_exit_minute=int(common.get("force_exit_m", 10)),
        exchange=instrument.exchange,
        instrument_token=instrument.instrument_token,
        symbol=instrument.tradingsymbol,
        timeframe=str(common.get("timeframe", "3minute")),
        quantity=int(common.get("effective_qty") or common.get("qty") or 1),
        max_trades_per_day=int(common.get("max_trades", 1)),
        mode=mode,
        fill_policy=FillPolicy(str(common.get("fill_policy", FillPolicy.CONSERVATIVE.value))),
        max_daily_loss=float(common.get("max_daily_loss", 5000.0)),
        max_capital_per_trade=float(common.get("max_capital", 100000.0)),
        max_quantity=max(1, int(common.get("effective_qty") or common.get("qty") or 1)),
    )


def _position_quantity(position: dict[str, Any]) -> int:
    try:
        return int(position.get("quantity") or 0)
    except Exception:
        return 0


def _open_positions_for_subscriptions(positions: Any, subscriptions: list[LiveInstrument]) -> list[dict[str, Any]]:
    if isinstance(positions, dict):
        raw_positions = positions.get("net", []) or []
    elif isinstance(positions, list):
        raw_positions = positions
    else:
        raw_positions = []

    subscribed = {(item.exchange.upper(), item.tradingsymbol.upper()) for item in subscriptions}
    subscribed_symbols = {item.tradingsymbol.upper() for item in subscriptions}
    open_positions: list[dict[str, Any]] = []
    for position in raw_positions:
        if not isinstance(position, dict) or _position_quantity(position) == 0:
            continue
        symbol = str(position.get("tradingsymbol") or position.get("symbol") or "").upper()
        exchange = str(position.get("exchange") or "").upper()
        if (exchange and (exchange, symbol) in subscribed) or (not exchange and symbol in subscribed_symbols):
            open_positions.append(dict(position))
    return open_positions


def _position_summary(positions: list[dict[str, Any]]) -> str:
    parts = []
    for position in positions:
        symbol = position.get("tradingsymbol") or position.get("symbol") or "UNKNOWN"
        exchange = position.get("exchange") or ""
        parts.append(f"{exchange}:{symbol} qty={_position_quantity(position)}" if exchange else f"{symbol} qty={_position_quantity(position)}")
    return ", ".join(parts)


def _live_execution_config(config: dict[str, Any]) -> LiveExecutionConfig:
    execution = config.get("execution", {})
    return LiveExecutionConfig(
        entry_bandwidth_points=float(execution.get("entry_bandwidth_points", 1.5)),
        max_entry_slippage_risk_fraction=float(execution.get("max_entry_slippage_risk_fraction", 0.25)),
        entry_wait_timeout_seconds=float(execution.get("entry_wait_timeout_seconds", 10.0)),
        price_check_interval_ms=int(execution.get("price_check_interval_ms", 100)),
        order_checks_per_second=float(execution.get("order_checks_per_second", 2.0)),
        entry_order_timeout_seconds=float(execution.get("entry_order_timeout_seconds", 5.0)),
        exit_timeout_seconds=float(execution.get("exit_timeout_seconds", 3.0)),
        exit_retry_delay_seconds=float(execution.get("exit_retry_delay_seconds", 0.25)),
        tick_buffer_points=float(execution.get("tick_buffer_points", 0.0)),
        max_tick_age_seconds=float(execution.get("max_tick_age_seconds", 2.0)),
        audit_log_dir=str(execution.get("audit_log_dir", "logs/live")),
        market_protection_percent=float(execution.get("market_protection_percent", 2.0)),
        place_target_order=bool(execution.get("place_target_order", True)),
        place_protective_stop=bool(execution.get("place_protective_stop", True)),
        use_stop_market=bool(execution.get("use_stop_market", True)),
    )


def _build_strategy_runner(
    kite: Any,
    app_settings: AppSettings,
    config: dict[str, Any],
    subscriptions: list[LiveInstrument],
    mode: TradingMode,
    tick_store: LatestTickStore,
    audit: LiveCsvAuditLogger,
    live_config: LiveExecutionConfig,
    session_id: str,
    status: StatusWriter,
) -> LiveStrategyRunner:
    risk_config = _strategy_config_for_instrument(config, subscriptions[0], mode)
    risk = RiskManager(risk_config)
    runtimes: list[LiveInstrumentRuntime] = []

    for instrument in subscriptions:
        strategy_config = _strategy_config_for_instrument(config, instrument, mode)
        order_client = (
            FakeLiveOrderClient()
            if mode == TradingMode.PAPER
            else KiteOrderClient(
                kite,
                mode=mode,
                enable_live_trading=app_settings.enable_live_trading,
                dry_run=False,
            )
        )
        executor = LiveSignalExecutor(
            strategy_config,
            live_config,
            tick_store,
            order_client,
            audit,
            session_id=session_id,
            tick_size=instrument.tick_size,
        )
        runtimes.append(
            LiveInstrumentRuntime(
                instrument=instrument,
                strategy_config=strategy_config,
                strategy=create_strategy(strategy_config.strategy_key, strategy_config),
                executor=executor,
            )
        )

    return LiveStrategyRunner(
        runtimes,
        risk,
        audit,
        live_config,
        status_callback=lambda updates: status.update(**updates),
    )


def run_worker(args: argparse.Namespace) -> int:
    load_dotenv(override=True)
    setup_logging(log_level=os.environ.get("LOG_LEVEL", "DEBUG"), log_file=os.environ.get("LOG_FILE", "logs/algo_trade.log"))
    logger.info(
        "Live worker process starting session_id={} pid={} config={} status_path={} tick_log_path={}",
        args.session_id,
        os.getpid(),
        args.config,
        args.status_path,
        args.tick_log_path,
    )

    config = load_config(args.config)
    mode = TradingMode(str(config.get("mode", TradingMode.PAPER.value)))
    _log_worker_config_summary(config, mode, args.session_id)
    status = StatusWriter(Path(args.status_path), args.session_id, mode)
    tick_writer = TickCsvWriter(Path(args.tick_log_path))
    candle_writer = CandleSnapshotWriter(Path(args.tick_log_path).with_name("candles.csv"))
    live_config = _live_execution_config(config)
    app_settings = AppSettings()
    audit = LiveCsvAuditLogger(live_config.audit_log_dir, async_write=True)
    tick_store = LatestTickStore()
    status.update(config_path=str(args.config), message="Loading Kite credentials")
    logger.debug("Live worker status writer initialised path={}", args.status_path)

    if mode == TradingMode.LIVE and os.environ.get("ENABLE_LIVE_TRADING", "false").lower() != "true":
        logger.error("LIVE worker blocked because ENABLE_LIVE_TRADING is not true session_id={}", args.session_id)
        status.update(status="ERROR", message="ENABLE_LIVE_TRADING=true is required for LIVE worker")
        log_worker_failure(
            audit,
            args.session_id,
            mode,
            component="LIVE_GATE",
            reason="LIVE worker blocked because ENABLE_LIVE_TRADING is not true",
            message="ENABLE_LIVE_TRADING=true is required for LIVE worker",
            recovery_action="Use PAPER mode or explicitly enable live trading in environment after manual verification",
        )
        _close_worker_io(status, tick_writer, candle_writer, audit)
        return 2

    kite_settings = KiteSettings()
    if not kite_settings.api_key or not kite_settings.access_token:
        logger.error(
            "Kite credentials missing session_id={} api_key_present={} access_token_present={}",
            args.session_id,
            bool(kite_settings.api_key),
            bool(kite_settings.access_token),
        )
        status.update(status="ERROR", message="KITE_API_KEY and KITE_ACCESS_TOKEN are required")
        log_worker_failure(
            audit,
            args.session_id,
            mode,
            component="KITE_CREDENTIALS",
            reason="Kite credentials missing for live worker",
            message="KITE_API_KEY and KITE_ACCESS_TOKEN are required",
            recovery_action="Refresh Kite access token and restart the worker",
        )
        _close_worker_io(status, tick_writer, candle_writer, audit)
        return 2

    try:
        from kiteconnect import KiteConnect, KiteTicker  # type: ignore
    except ImportError as exc:
        logger.exception("kiteconnect import failed")
        status.update(status="ERROR", message="kiteconnect is not installed")
        log_worker_failure(
            audit,
            args.session_id,
            mode,
            component="DEPENDENCY",
            reason="kiteconnect import failed",
            exc=exc,
            recovery_action="Install dependencies from requirements.txt and restart the worker",
        )
        _close_worker_io(status, tick_writer, candle_writer, audit)
        return 2

    kite = KiteConnect(api_key=kite_settings.api_key)
    kite.set_access_token(kite_settings.access_token)
    logger.info("Kite client initialised session_id={} api_key_present={} access_token_present={}", args.session_id, bool(kite_settings.api_key), bool(kite_settings.access_token))
    try:
        subscriptions = resolve_instruments(kite, config)
    except Exception as exc:
        logger.exception("Instrument resolution failed session_id={}", args.session_id)
        status.update(status="ERROR", message=str(exc))
        log_worker_failure(
            audit,
            args.session_id,
            mode,
            component="INSTRUMENT_RESOLUTION",
            reason="Unable to resolve Kite instruments for worker subscription",
            exc=exc,
            recovery_action="Check symbol/expiry/strike/exchange in the Live Monitor left panel and restart",
        )
        _close_worker_io(status, tick_writer, candle_writer, audit)
        return 2

    tokens = [subscription.instrument_token for subscription in subscriptions]
    by_token = {subscription.instrument_token: subscription for subscription in subscriptions}
    logger.info(
        "Live worker instruments resolved session_id={} subscriptions={}",
        args.session_id,
        [
            {
                "token": subscription.instrument_token,
                "symbol": subscription.tradingsymbol,
                "exchange": subscription.exchange,
                "option_type": subscription.option_type,
            }
            for subscription in subscriptions
        ],
    )
    if mode == TradingMode.LIVE:
        startup_order_client = KiteOrderClient(
            kite,
            mode=mode,
            enable_live_trading=app_settings.enable_live_trading,
            dry_run=False,
        )
        try:
            startup_positions = startup_order_client.get_positions()
        except Exception as exc:
            logger.exception("Startup position reconciliation failed session_id={}", args.session_id)
            status.update(status="ERROR", message="Could not verify existing Kite positions before LIVE startup")
            log_worker_failure(
                audit,
                args.session_id,
                mode,
                component="STARTUP_RECONCILIATION",
                severity="CRITICAL",
                reason="Unable to verify Kite positions at worker startup",
                exc=exc,
                recovery_action="Check Kite positions manually and restart only after confirming there is no untracked subscribed-symbol exposure",
            )
            _close_worker_io(status, tick_writer, candle_writer, audit)
            return 2
        open_startup_positions = _open_positions_for_subscriptions(startup_positions, subscriptions)
        if open_startup_positions:
            summary = _position_summary(open_startup_positions)
            logger.critical("LIVE startup blocked by existing Kite position(s) session_id={} positions={}", args.session_id, summary)
            status.update(
                status="ERROR",
                message="Existing Kite position detected for subscribed symbol; startup blocked",
                startup_open_positions=open_startup_positions,
            )
            log_worker_failure(
                audit,
                args.session_id,
                mode,
                component="STARTUP_RECONCILIATION",
                severity="CRITICAL",
                reason="Existing Kite position detected for subscribed symbol at worker startup",
                message=summary,
                recovery_action="Square off or manually reconcile the open position before starting a new LIVE worker session",
            )
            _close_worker_io(status, tick_writer, candle_writer, audit)
            return 2
    common_config = config.get("common", {})
    execution_config = config.get("execution", {})
    interval = str(common_config.get("timeframe", "3minute"))
    reconcile_interval = float(
        execution_config.get("historical_reconcile_interval_seconds")
        or candle_reconcile_interval_seconds(interval)
    )
    candle_lookback_days = int(execution_config.get("candle_lookback_days", DEFAULT_CANDLE_LOOKBACK_DAYS))
    socket_reconcile_settle_seconds = float(execution_config.get("socket_reconcile_settle_seconds", 3.0))
    execute_instant = bool(execution_config.get("execute_instant", False))
    logger.info(
        "Live candle settings session_id={} interval={} reconcile_interval_seconds={} lookback_days={} socket_reconcile_settle_seconds={} execute_instant={}",
        args.session_id,
        interval,
        reconcile_interval,
        candle_lookback_days,
        socket_reconcile_settle_seconds,
        execute_instant,
    )
    reconciler = HistoricalCandleReconciler(kite)
    socket_candle_builder = WebSocketCandleBuilder(subscriptions, interval)
    socket_candle_queue: Queue[dict[str, Any]] = Queue(maxsize=1000)
    candle_rows_by_key: dict[tuple[int, str], dict[str, Any]] = {}
    initial_reconcile_done = False
    strategy_runner = _build_strategy_runner(
        kite,
        app_settings,
        config,
        subscriptions,
        mode,
        tick_store,
        audit,
        live_config,
        args.session_id,
        status,
    )
    status.update(
        status="CONNECTING",
        subscribed_tokens=tokens,
        symbols=[subscription.tradingsymbol for subscription in subscriptions],
        candle_path=str(Path(args.tick_log_path).with_name("candles.csv")),
        reconcile_interval_seconds=reconcile_interval,
        candle_lookback_days=candle_lookback_days,
        candle_timeframe=interval,
        message="Connecting KiteTicker",
    )

    stop_event = Event()
    ticker = KiteTicker(kite_settings.api_key, kite_settings.access_token)

    def stop_worker(signum=None, frame=None) -> None:
        logger.warning("Live worker stop requested session_id={} signal={}", args.session_id, signum)
        status.update(status="STOPPING", message="Stop requested")
        stop_event.set()
        try:
            ticker.close()
        except Exception:
            pass

    signal.signal(signal.SIGTERM, stop_worker)
    signal.signal(signal.SIGINT, stop_worker)
    last_tick_batch_log_at = 0.0
    tick_batches_since_log = 0
    ticks_since_log = 0

    def on_connect(ws, response) -> None:
        try:
            logger.info("WebSocket connected session_id={} response={}", args.session_id, response)
            ws.subscribe(tokens)
            ws.set_mode(ws.MODE_FULL, tokens)
            status.update(status="RUNNING", message="Subscribed to Kite WebSocket ticks")
            logger.info("Live worker subscribed tokens={} symbols={}", tokens, [item.tradingsymbol for item in subscriptions])
        except Exception as exc:
            logger.exception("WebSocket subscription failed: {}", exc)
            status.update(status="ERROR", message=f"WebSocket subscription failed: {exc}")
            log_worker_failure(
                audit,
                args.session_id,
                mode,
                component="WEBSOCKET_SUBSCRIBE",
                reason="WebSocket subscription failed",
                exc=exc,
                recovery_action="Restart worker after checking token validity and instrument subscriptions",
            )
            stop_event.set()

    def on_ticks(ws, ticks) -> None:
        nonlocal last_tick_batch_log_at, tick_batches_since_log, ticks_since_log
        tick_batches_since_log += 1
        ticks_since_log += len(ticks)
        current_log_time = time.monotonic()
        if current_log_time - last_tick_batch_log_at >= 5.0:
            logger.debug(
                "WebSocket tick summary session_id={} batches={} ticks={} socket_candle_queue_size={}",
                args.session_id,
                tick_batches_since_log,
                ticks_since_log,
                socket_candle_queue.qsize(),
            )
            last_tick_batch_log_at = current_log_time
            tick_batches_since_log = 0
            ticks_since_log = 0
        for raw in ticks:
            try:
                token = int(raw.get("instrument_token") or 0)
                subscription = by_token.get(token)
                if subscription is None:
                    continue
                ts = _tick_timestamp(raw)
                best_bid = _depth_price(raw, "buy")
                best_ask = _depth_price(raw, "sell")
                row = {
                    "event_time": ts.isoformat(),
                    "instrument_token": token,
                    "symbol": subscription.tradingsymbol,
                    "last_price": float(raw.get("last_price") or 0.0),
                    "best_bid": best_bid or "",
                    "best_ask": best_ask or "",
                    "volume": float(raw.get("volume_traded") or raw.get("volume") or 0.0),
                }
                tick_writer.write(row)
                tick = MarketTick(
                    instrument_token=token,
                    symbol=subscription.tradingsymbol,
                    last_price=float(row["last_price"]),
                    timestamp=ts,
                    best_bid=best_bid or None,
                    best_ask=best_ask or None,
                    volume=float(row["volume"] or 0.0),
                )
                tick_store.update(tick)
                for candle_row in socket_candle_builder.update(tick):
                    try:
                        socket_candle_queue.put_nowait(candle_row)
                        logger.info(
                            "Socket closed candle queued session_id={} symbol={} token={} candle_time={} close={} queue_size={}",
                            args.session_id,
                            candle_row.get("symbol"),
                            candle_row.get("instrument_token"),
                            candle_row.get("timestamp"),
                            candle_row.get("close"),
                            socket_candle_queue.qsize(),
                        )
                    except Full:
                        logger.error("Socket candle queue full; dropping closed candle {}", candle_row.get("timestamp"))
                status.increment_tick(ts.isoformat())
            except Exception as exc:
                logger.exception("Tick handling failed: {}", exc)
                status.update(last_tick_error=str(exc), message="Tick handling failed; worker continues")
                log_worker_failure(
                    audit,
                    args.session_id,
                    mode,
                    component="TICK_STREAM",
                    reason="Tick handling failed",
                    exc=exc,
                    recovery_action="Worker skipped the malformed tick and continues; inspect ticks.csv and Kite payload",
                )

    def on_close(ws, code, reason) -> None:
        logger.warning("WebSocket closed session_id={} code={} reason={} stop_requested={}", args.session_id, code, reason, stop_event.is_set())
        if not stop_event.is_set():
            status.update(status="DISCONNECTED", message=f"WebSocket closed: {code} {reason}")
            log_worker_failure(
                audit,
                args.session_id,
                mode,
                component="WEBSOCKET",
                severity="WARN",
                reason="WebSocket closed unexpectedly",
                message=f"{code} {reason}",
                recovery_action="Watch worker status; restart if ticks do not resume",
            )

    def on_error(ws, code, reason) -> None:
        logger.error("WebSocket error session_id={} code={} reason={}", args.session_id, code, reason)
        status.update(status="ERROR", message=f"WebSocket error: {code} {reason}")
        log_worker_failure(
            audit,
            args.session_id,
            mode,
            component="WEBSOCKET",
            reason="WebSocket error callback received",
            message=f"{code} {reason}",
            recovery_action="Check Kite session/network and restart worker if the stream does not recover",
        )

    ticker.on_connect = on_connect
    ticker.on_ticks = on_ticks
    ticker.on_close = on_close
    ticker.on_error = on_error

    try:
        logger.info("Connecting KiteTicker session_id={} tokens={}", args.session_id, tokens)
        ticker.connect(threaded=True)
        next_reconcile_at = 0.0
        while not stop_event.is_set():
            current_time = time.monotonic()
            if current_time >= next_reconcile_at:
                try:
                    result = reconciler.reconcile(
                        subscriptions,
                        interval,
                        lookback_days=candle_lookback_days,
                    )
                    _merge_candle_rows(candle_rows_by_key, result.rows, replace_historical=True)
                    snapshot_rows = _sorted_candle_rows(candle_rows_by_key)
                    first_candle_at, last_candle_at = _candle_period(snapshot_rows)
                    candle_writer.write_snapshot(snapshot_rows)
                    execution_results = strategy_runner.process_snapshot(snapshot_rows, result.reconcile_time)
                    initial_reconcile_done = True
                    status.update(
                        status="RUNNING",
                        candle_count=len(snapshot_rows),
                        first_candle_at=first_candle_at,
                        last_candle_at=last_candle_at,
                        last_reconcile_at=result.reconcile_time.isoformat(),
                        candle_source="KITE_HISTORICAL_RECONCILE",
                        candle_timeframe=interval,
                        candle_lookback_days=candle_lookback_days,
                        last_execution_results=[item.status for item in execution_results],
                        message="Historical candles reconciled and strategy runner processed closed candles",
                    )
                    logger.info(
                        "Historical reconcile processed session_id={} rows={} first={} last={} execution_results={}",
                        args.session_id,
                        len(snapshot_rows),
                        first_candle_at,
                        last_candle_at,
                        [item.status for item in execution_results],
                    )
                except Exception as exc:
                    status.update(last_reconcile_error=str(exc), message="Historical candle reconciliation failed")
                    logger.exception("Historical candle reconciliation failed: {}", exc)
                    log_worker_failure(
                        audit,
                        args.session_id,
                        mode,
                        component="CANDLE_RECONCILE",
                        reason="Historical candle reconciliation or strategy processing failed",
                        exc=exc,
                        recovery_action="Worker continues; check Kite historical API, candle CSV, and strategy audit rows",
                    )
                next_reconcile_at = current_time + reconcile_interval

            socket_rows = _drain_socket_candle_queue(socket_candle_queue)
            if socket_rows:
                _merge_candle_rows(candle_rows_by_key, socket_rows, replace_historical=False)
                snapshot_rows = _sorted_candle_rows(candle_rows_by_key)
                first_candle_at, last_candle_at = _candle_period(snapshot_rows)
                socket_first_at, socket_last_at = _candle_period(socket_rows)
                candle_writer.write_snapshot(snapshot_rows)
                # Default (execute_instant=False): execution runs ONLY on official Kite reconciled
                # candles so live entries match the backtest. A socket-built candle (tick-derived
                # OHLC) drives the chart and pulls the next official reconcile forward.
                # execute_instant=True: act on the tick-built candle immediately (lowest latency,
                # may differ slightly from backtest). Periodic reconciliation keeps running either way.
                socket_execution_results: list[Any] = []
                if initial_reconcile_done and execute_instant:
                    socket_execution_results = strategy_runner.process_snapshot(snapshot_rows, ist_now())
                elif initial_reconcile_done:
                    next_reconcile_at = min(next_reconcile_at, current_time + socket_reconcile_settle_seconds)
                status.update(
                    status="RUNNING",
                    candle_count=len(snapshot_rows),
                    first_candle_at=first_candle_at,
                    last_candle_at=last_candle_at,
                    last_socket_candle_at=socket_last_at,
                    last_socket_candle_batch_from=socket_first_at,
                    candle_source="WEBSOCKET_TICKS",
                    candle_timeframe=interval,
                    candle_lookback_days=candle_lookback_days,
                    execute_instant=execute_instant,
                    last_execution_results=[item.status for item in socket_execution_results],
                    message=(
                        (
                            "WebSocket closed candle executed instantly"
                            if execute_instant
                            else "WebSocket closed candle written; prompt official reconcile scheduled for strategy execution"
                        )
                        if initial_reconcile_done
                        else "WebSocket closed candle written; waiting for historical warmup before strategy execution"
                    ),
                )
                logger.info(
                    "Socket candle batch processed session_id={} socket_rows={} snapshot_rows={} socket_from={} socket_to={} warmed_up={} execute_instant={} execution_results={} next_reconcile_in={:.1f}s",
                    args.session_id,
                    len(socket_rows),
                    len(snapshot_rows),
                    socket_first_at,
                    socket_last_at,
                    initial_reconcile_done,
                    execute_instant,
                    [item.status for item in socket_execution_results],
                    max(0.0, next_reconcile_at - time.monotonic()),
                )
            status.update(heartbeat_at=ist_now().isoformat())
            time.sleep(1)
    except Exception as exc:
        status.update(status="ERROR", message=str(exc))
        logger.exception("Live worker crashed: {}", exc)
        log_worker_failure(
            audit,
            args.session_id,
            mode,
            component="WORKER",
            reason="Live worker crashed",
            exc=exc,
            recovery_action="Check order book/positions manually, then restart worker only after status is understood",
        )
        return 1
    finally:
        if status.current_status() == "ERROR":
            status.update(stopped_at=ist_now().isoformat(), message="Worker stopped after error")
            logger.error("Live worker stopping after ERROR session_id={}", args.session_id)
        else:
            status.update(status="STOPPED", stopped_at=ist_now().isoformat(), message="Worker stopped")
            logger.info("Live worker stopping cleanly session_id={}", args.session_id)
        _close_worker_io(status, tick_writer, candle_writer, audit)
        logger.info("Live worker I/O closed session_id={}", args.session_id)

    return 0


def main() -> None:
    raise SystemExit(run_worker(parse_args()))


if __name__ == "__main__":
    main()