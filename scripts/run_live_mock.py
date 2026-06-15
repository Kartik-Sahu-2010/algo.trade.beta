#!/usr/bin/env python3
"""Run a fake paper/live execution flow without Kite credentials or real orders."""
from __future__ import annotations

import argparse
import os
import sys
from datetime import date, datetime
from pathlib import Path
from threading import Thread, Timer

import pytz

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config.settings import LiveExecutionConfig, StrategyConfig
from src.core.enums import Side, SignalType, TradingMode
from src.core.logger import setup_logging
from src.core.models import Signal
from src.core.time_utils import ist_now
from src.engine.fake_order_client import FakeLiveOrderClient
from src.engine.live_audit import LiveCsvAuditLogger
from src.engine.live_execution import LatestTickStore, LiveSignalExecutor
from src.engine.live_models import MarketTick

IST = pytz.timezone("Asia/Kolkata")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run a fake live execution scenario")
    parser.add_argument(
        "--scenario",
        choices=["skip", "entry", "target", "stop"],
        default="target",
        help="Mock scenario to run",
    )
    parser.add_argument("--symbol", default="NIFTY26JUN25000CE")
    parser.add_argument("--token", type=int, default=12345)
    parser.add_argument("--entry", type=float, default=155.0)
    parser.add_argument("--stop", type=float, default=145.0)
    parser.add_argument("--target", type=float, default=185.0)
    parser.add_argument("--bandwidth", type=float, default=1.5)
    parser.add_argument("--qty", type=int, default=75)
    parser.add_argument("--audit-dir", default="logs/live_mock")
    parser.add_argument("--entry-wait-timeout", type=float, default=1.0)
    parser.add_argument("--entry-order-timeout", type=float, default=0.2)
    parser.add_argument("--exit-timeout", type=float, default=0.2)
    parser.add_argument("--watchdog-ms", type=int, default=100)
    parser.add_argument("--order-checks-per-second", type=float, default=10.0)
    parser.add_argument("--tick-buffer", type=float, default=0.0)
    parser.add_argument("--max-tick-age", type=float, default=2.0)
    parser.add_argument("--exit-retry-delay", type=float, default=0.25)
    return parser.parse_args()


def make_signal(args: argparse.Namespace) -> Signal:
    return Signal(
        timestamp=IST.localize(datetime.combine(ist_now().date(), datetime.strptime("10:00", "%H:%M").time())),
        symbol=args.symbol,
        side=Side.BUY,
        signal_type=SignalType.ENTRY,
        reason="Mock original EMA pullback signal",
        entry_price=args.entry,
        stop_loss=args.stop,
        target=args.target,
        metadata={
            "ema20": args.entry - 3.5,
            "ema50": args.entry - 7.0,
            "pullback_high": args.entry - 1.0,
            "setup_low": args.stop,
        },
    )


def make_executor(args: argparse.Namespace) -> tuple[LiveSignalExecutor, LatestTickStore, FakeLiveOrderClient, LiveCsvAuditLogger]:
    strategy_config = StrategyConfig(
        symbol=args.symbol,
        exchange="NFO",
        instrument_token=args.token,
        strategy_key="daily_reset_ema_pullback",
        fast_ema_length=20,
        slow_ema_length=50,
        risk_reward=(args.target - args.entry) / (args.entry - args.stop),
        mode=TradingMode.PAPER,
        quantity=args.qty,
        max_trades_per_day=5,
        max_capital_per_trade=9999999,
        from_date=date(2026, 1, 1),
        to_date=date(2026, 12, 31),
    )
    live_config = LiveExecutionConfig(
        entry_bandwidth_points=args.bandwidth,
        entry_wait_timeout_seconds=args.entry_wait_timeout,
        price_check_interval_ms=args.watchdog_ms,
        order_checks_per_second=args.order_checks_per_second,
        entry_order_timeout_seconds=args.entry_order_timeout,
        exit_timeout_seconds=args.exit_timeout,
        exit_retry_delay_seconds=args.exit_retry_delay,
        tick_buffer_points=args.tick_buffer,
        max_tick_age_seconds=args.max_tick_age,
        audit_log_dir=args.audit_dir,
    )
    tick_store = LatestTickStore()
    order_client = FakeLiveOrderClient()
    audit = LiveCsvAuditLogger(args.audit_dir, trading_day=ist_now().date(), async_write=False)
    executor = LiveSignalExecutor(
        strategy_config,
        live_config,
        tick_store,
        order_client,
        audit,
        session_id="MOCKLIVE001",
    )
    return executor, tick_store, order_client, audit


def run_entry_with_return_to_range(
    executor: LiveSignalExecutor,
    tick_store: LatestTickStore,
    args: argparse.Namespace,
    signal: Signal,
):
    result_holder = {}
    entry_cap = args.entry + args.bandwidth
    tick_store.update(MarketTick(args.token, args.symbol, last_price=entry_cap + 1.0, best_ask=entry_cap + 1.0))

    thread = Thread(target=lambda: result_holder.setdefault("result", executor.execute_signal(signal)))
    thread.start()
    timer = Timer(
        0.1,
        lambda: tick_store.update(MarketTick(args.token, args.symbol, last_price=entry_cap, best_ask=entry_cap)),
    )
    timer.start()
    thread.join(timeout=2)
    timer.cancel()
    return result_holder.get("result")


def main() -> None:
    setup_logging(log_level=os.environ.get("LOG_LEVEL", "DEBUG"), log_file="logs/algo_trade.log")
    args = parse_args()
    signal = make_signal(args)
    executor, tick_store, order_client, audit = make_executor(args)

    if args.scenario == "skip":
        tick_store.update(
            MarketTick(args.token, args.symbol, last_price=args.entry + args.bandwidth + 2, best_ask=args.entry + args.bandwidth + 2)
        )
        entry_result = executor.execute_signal(signal)
    else:
        entry_result = run_entry_with_return_to_range(executor, tick_store, args, signal)

    print(f"Entry result: {entry_result.status} — {entry_result.reason}")
    if entry_result.trade:
        print(f"Trade id: {entry_result.trade.trade_id}  entry={entry_result.trade.entry_price:.2f}")

    if args.scenario in {"target", "stop"} and entry_result.trade:
        if args.scenario == "target":
            order_client.complete_order(str(entry_result.trade.metadata["target_order_id"]), average_price=args.target)
            tick_store.update(MarketTick(args.token, args.symbol, last_price=args.target, best_bid=args.target))
        else:
            order_client.complete_order(str(entry_result.trade.metadata["stop_order_id"]), average_price=args.stop)
            tick_store.update(MarketTick(args.token, args.symbol, last_price=args.stop, best_bid=args.stop))

        exit_result = executor.monitor_trade_until_exit(entry_result.trade, timeout_seconds=1)
        print(f"Exit result: {exit_result.status} — {exit_result.reason}")
        if exit_result.trade:
            print(f"Exit price: {exit_result.trade.exit_price:.2f}  PnL={exit_result.trade.pnl:.2f}")

    audit.flush()
    print(f"Audit folder: {audit.day_dir}")
    print("No Kite credentials were used. No real orders were placed.")


if __name__ == "__main__":
    main()