#!/usr/bin/env python3
"""Run the Paper/Live WebSocket worker as a separate process.

This process owns KiteTicker subscription and heartbeat status. Streamlit starts
and stops it, but trading/session state survives Streamlit page reruns.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import signal
import sys
import time
from datetime import date, datetime
from pathlib import Path
from threading import Event, Lock
from typing import Any

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dotenv import load_dotenv

from config.settings import AppSettings, KiteSettings, LiveExecutionConfig, StrategyConfig
from src.core.enums import FillPolicy, TradingMode
from src.core.logger import get_logger, setup_logging
from src.core.time_utils import ist_now, to_ist
from src.engine.live_audit import LiveCsvAuditLogger
from src.engine.live_candles import DEFAULT_RECONCILE_INTERVAL_SECONDS, HistoricalCandleReconciler, LiveInstrument
from src.engine.fake_order_client import FakeLiveOrderClient
from src.engine.live_execution import LatestTickStore, LiveSignalExecutor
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
            self.status_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self.status_path.with_suffix(".tmp")
            tmp_path.write_text(json.dumps(self._state, indent=2, default=str))
            tmp_path.replace(self.status_path)

    def current_status(self) -> str:
        with self._lock:
            return str(self._state.get("status", ""))

    def increment_tick(self, tick_time: str) -> None:
        with self._lock:
            tick_count = int(self._state.get("tick_count", 0)) + 1
        self.update(tick_count=tick_count, last_tick_at=tick_time, status="RUNNING")


class TickCsvWriter:
    columns = ["event_time", "instrument_token", "symbol", "last_price", "best_bid", "best_ask", "volume"]

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = Lock()

    def write(self, row: dict[str, Any]) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            write_header = not self.path.exists() or self.path.stat().st_size == 0
            with self.path.open("a", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=self.columns, extrasaction="ignore")
                if write_header:
                    writer.writeheader()
                writer.writerow({column: row.get(column, "") for column in self.columns})


class CandleSnapshotWriter:
    columns = [
        "reconcile_time",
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
        self._lock = Lock()

    def write_snapshot(self, rows: list[dict[str, Any]]) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self.path.with_suffix(".tmp")
            with tmp_path.open("w", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=self.columns, extrasaction="ignore")
                writer.writeheader()
                for row in rows:
                    writer.writerow({column: row.get(column, "") for column in self.columns})
            tmp_path.replace(self.path)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run Paper/Live Kite WebSocket worker")
    parser.add_argument("--config", required=True, help="Frozen dashboard config JSON path")
    parser.add_argument("--session-id", required=True)
    parser.add_argument("--status-path", required=True)
    parser.add_argument("--tick-log-path", required=True)
    return parser.parse_args()


def load_config(path: str | Path) -> dict[str, Any]:
    return json.loads(Path(path).read_text())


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
        return [LiveInstrument(int(row["instrument_token"]), str(row["tradingsymbol"]), exchange)]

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
            )
        )
    return subscriptions


def _tick_timestamp(raw: dict[str, Any]) -> datetime:
    value = raw.get("exchange_timestamp") or raw.get("last_trade_time")
    if isinstance(value, datetime):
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


def _live_execution_config(config: dict[str, Any]) -> LiveExecutionConfig:
    execution = config.get("execution", {})
    return LiveExecutionConfig(
        entry_bandwidth_points=float(execution.get("entry_bandwidth_points", 1.5)),
        entry_wait_timeout_seconds=float(execution.get("entry_wait_timeout_seconds", 10.0)),
        price_check_interval_ms=int(execution.get("price_check_interval_ms", 100)),
        order_checks_per_second=float(execution.get("order_checks_per_second", 2.0)),
        entry_order_timeout_seconds=float(execution.get("entry_order_timeout_seconds", 5.0)),
        exit_timeout_seconds=float(execution.get("exit_timeout_seconds", 3.0)),
        exit_retry_delay_seconds=float(execution.get("exit_retry_delay_seconds", 0.25)),
        tick_buffer_points=float(execution.get("tick_buffer_points", 0.0)),
        max_tick_age_seconds=float(execution.get("max_tick_age_seconds", 2.0)),
        audit_log_dir=str(execution.get("audit_log_dir", "logs/live")),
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
    setup_logging(log_level=os.environ.get("LOG_LEVEL", "INFO"), log_file=os.environ.get("LOG_FILE", "logs/algo_trade.log"))

    config = load_config(args.config)
    mode = TradingMode(str(config.get("mode", TradingMode.PAPER.value)))
    status = StatusWriter(Path(args.status_path), args.session_id, mode)
    tick_writer = TickCsvWriter(Path(args.tick_log_path))
    candle_writer = CandleSnapshotWriter(Path(args.tick_log_path).with_name("candles.csv"))
    live_config = _live_execution_config(config)
    app_settings = AppSettings()
    audit = LiveCsvAuditLogger(live_config.audit_log_dir, async_write=True)
    tick_store = LatestTickStore()
    status.update(config_path=str(args.config), message="Loading Kite credentials")

    if mode == TradingMode.LIVE and os.environ.get("ENABLE_LIVE_TRADING", "false").lower() != "true":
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
        audit.close()
        return 2

    kite_settings = KiteSettings()
    if not kite_settings.api_key or not kite_settings.access_token:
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
        audit.close()
        return 2

    try:
        from kiteconnect import KiteConnect, KiteTicker  # type: ignore
    except ImportError as exc:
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
        audit.close()
        return 2

    kite = KiteConnect(api_key=kite_settings.api_key)
    kite.set_access_token(kite_settings.access_token)
    try:
        subscriptions = resolve_instruments(kite, config)
    except Exception as exc:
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
        audit.close()
        return 2

    tokens = [subscription.instrument_token for subscription in subscriptions]
    by_token = {subscription.instrument_token: subscription for subscription in subscriptions}
    common_config = config.get("common", {})
    execution_config = config.get("execution", {})
    interval = str(common_config.get("timeframe", "3minute"))
    reconcile_interval_seconds = float(execution_config.get("historical_reconcile_interval_seconds", DEFAULT_RECONCILE_INTERVAL_SECONDS))
    reconciler = HistoricalCandleReconciler(kite)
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
        reconcile_interval_seconds=reconcile_interval_seconds,
        message="Connecting KiteTicker",
    )

    stop_event = Event()
    ticker = KiteTicker(kite_settings.api_key, kite_settings.access_token)

    def stop_worker(signum=None, frame=None) -> None:
        status.update(status="STOPPING", message="Stop requested")
        stop_event.set()
        try:
            ticker.close()
        except Exception:
            pass

    signal.signal(signal.SIGTERM, stop_worker)
    signal.signal(signal.SIGINT, stop_worker)

    def on_connect(ws, response) -> None:
        try:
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
                tick_store.update(
                    MarketTick(
                        instrument_token=token,
                        symbol=subscription.tradingsymbol,
                        last_price=float(row["last_price"]),
                        timestamp=ts,
                        best_bid=best_bid or None,
                        best_ask=best_ask or None,
                        volume=float(row["volume"] or 0.0),
                    )
                )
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
        ticker.connect(threaded=True)
        next_reconcile_at = 0.0
        while not stop_event.is_set():
            current_time = time.monotonic()
            if current_time >= next_reconcile_at:
                try:
                    result = reconciler.reconcile(subscriptions, interval)
                    candle_writer.write_snapshot(result.rows)
                    execution_results = strategy_runner.process_snapshot(result.rows, result.reconcile_time)
                    status.update(
                        status="RUNNING",
                        candle_count=result.candle_count,
                        last_candle_at=result.last_candle_at,
                        last_reconcile_at=result.reconcile_time.isoformat(),
                        last_execution_results=[item.status for item in execution_results],
                        message="Historical candles reconciled and strategy runner processed closed candles",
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
                next_reconcile_at = current_time + reconcile_interval_seconds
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
        audit.close()
        if status.current_status() == "ERROR":
            status.update(stopped_at=ist_now().isoformat(), message="Worker stopped after error")
        else:
            status.update(status="STOPPED", stopped_at=ist_now().isoformat(), message="Worker stopped")

    return 0


def main() -> None:
    raise SystemExit(run_worker(parse_args()))


if __name__ == "__main__":
    main()