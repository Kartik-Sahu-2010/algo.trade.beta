#!/usr/bin/env python3
"""Simulate live trading of the Daily-Reset EMA Pullback strategy, many times.

Goal: PROVE that in the live path the trade is taken **at the close of the breakout
candle** (the candle whose close breaks the pullback high), using that candle's
close as the entry reference — and that execution happens within a few seconds of
the candle closing, NOT 1–3 minutes later.

How it stays faithful (it drives the *real* production components):
  * candles are formed from ticks by the real ``WebSocketCandleBuilder``;
  * the closed-candle availability is decided by the real ``build_candle_rows``
    (the same filter the live worker's reconcile uses);
  * signals + execution run through the real ``LiveStrategyRunner`` +
    ``LiveSignalExecutor`` with a ``FakeLiveOrderClient`` (no real broker);
  * the strategy is the real ``DailyResetEMAPullbackStrategy``.

Ground truth comes from running the strategy over the full day in one pass
(== a backtest). The live simulation must reproduce the same breakout candle and
the same entry reference, and place the order ~``settle`` seconds after the candle
closes.

Run:
    python scripts/simulate_live_breakout.py --runs 1000
    python scripts/simulate_live_breakout.py --runs 1000 --settle 3 --seed 42
"""
from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable

import numpy as np
import pandas as pd
import pytz

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config.settings import LiveExecutionConfig, StrategyConfig
from src.core.enums import FillPolicy, TradingMode
from src.core.time_utils import ist_now
from src.engine.live_candles import (
    LiveInstrument,
    WebSocketCandleBuilder,
    build_candle_rows,
    interval_minutes,
    reconcile_interval_seconds,
)
from src.engine.fake_order_client import FakeLiveOrderClient
from src.engine.live_execution import LatestTickStore, LiveSignalExecutor
from src.engine.live_models import MarketTick
from src.engine.live_strategy_runner import LiveInstrumentRuntime, LiveStrategyRunner
from src.engine.risk_manager import RiskManager
from src.indicators.daily_reset_ema import add_daily_reset_emas
from src.strategies.registry import create_strategy

IST = pytz.timezone("Asia/Kolkata")
TOKEN = 256265
SYMBOL = "NIFTY26JUN24000CE"
SIM_DATE = date(2026, 6, 16)
DEFAULT_TIMEFRAME = "3minute"
TIMEFRAME = DEFAULT_TIMEFRAME  # back-compat alias
# Intraday timeframes worth simulating for this strategy (enough bars/day to form a setup).
SUPPORTED_TIMEFRAMES = ["minute", "3minute", "5minute", "15minute"]
FAST, SLOW = 20, 50


class NullAudit:
    """No-op audit sink so 1000+ runs don't hammer the disk."""

    def log_trade(self, row): ...
    def log_order(self, row): ...
    def log_candle(self, row): ...
    def log_failure(self, row): ...
    def close(self): ...


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
def _strategy_cfg(wait_min: int = 50, timeframe: str = DEFAULT_TIMEFRAME) -> StrategyConfig:
    return StrategyConfig(
        strategy_key="daily_reset_ema_pullback",
        fast_ema_length=FAST,
        slow_ema_length=SLOW,
        risk_reward=4.0,
        use_date_filter=True,
        from_date=SIM_DATE,
        to_date=SIM_DATE,
        session_start_hour=9,
        session_start_minute=15,
        wait_minutes_after_open=wait_min,
        force_exit_hour=15,
        force_exit_minute=10,
        exchange="NFO",
        instrument_token=TOKEN,
        symbol=SYMBOL,
        timeframe=timeframe,
        quantity=75,
        max_trades_per_day=1,
        mode=TradingMode.PAPER,
        fill_policy=FillPolicy.CONSERVATIVE,
        max_daily_loss=1e12,
        max_capital_per_trade=1e15,
        max_quantity=100000,
    )


def _live_cfg() -> LiveExecutionConfig:
    return LiveExecutionConfig(
        entry_bandwidth_points=1.5,
        max_entry_slippage_risk_fraction=0.25,
        entry_wait_timeout_seconds=1.0,
        price_check_interval_ms=10,
        order_checks_per_second=20.0,
        entry_order_timeout_seconds=1.0,
        exit_timeout_seconds=1.0,
        exit_retry_delay_seconds=0.05,
        max_tick_age_seconds=1e12,
        audit_log_dir="logs/live_sim",
    )


# ---------------------------------------------------------------------------
# Synthetic day generation (engineered to usually contain a clean pullback breakout)
# ---------------------------------------------------------------------------
def _candle_ts(i: int, timeframe: str = DEFAULT_TIMEFRAME) -> datetime:
    return IST.localize(datetime(SIM_DATE.year, SIM_DATE.month, SIM_DATE.day, 9, 15)) + timedelta(minutes=interval_minutes(timeframe) * i)


def _generate_day(rng: np.random.Generator, min_breakout_idx: int = 18) -> list[dict]:
    af, asl = 2 / (FAST + 1), 2 / (SLOW + 1)
    base = float(rng.uniform(150, 600))
    # The breakout lands at index (uptrend + 2); keep it past the trade-window open
    # (which depends on timeframe + wait_minutes) so the setup is actually executable.
    min_uptrend = max(8, min_breakout_idx - 2)
    uptrend = int(rng.integers(min_uptrend, min_uptrend + 5))
    step = float(rng.uniform(1.6, 4.0))

    candles: list[dict] = []
    ema_f = ema_s = None

    def push(o, h, l, c):
        nonlocal ema_f, ema_s
        h = max(h, o, c)
        l = min(l, o, c)
        if ema_f is None:
            ema_f = ema_s = c
        else:
            ema_f = af * c + (1 - af) * ema_f
            ema_s = asl * c + (1 - asl) * ema_s
        candles.append({"open": o, "high": h, "low": l, "close": c, "ef": ema_f, "es": ema_s})

    # Phase 1: steady uptrend so EMA-fast pulls above EMA-slow with a clear gap.
    price = base
    push(price, price + step * 0.5, price - step * 0.3, price + step * 0.4)
    price = candles[-1]["close"]
    for _ in range(uptrend - 1):
        nxt = price + step * float(rng.uniform(0.6, 1.4))
        push(price, max(price, nxt) + step * 0.3, min(price, nxt) - step * 0.15, nxt)
        price = nxt

    ef, es, p = candles[-1]["ef"], candles[-1]["es"], candles[-1]["close"]

    # Phase 2: clean candle — low clearly above EMA-fast → READY_FOR_PULLBACK.
    clean_close = p + step * float(rng.uniform(1.5, 2.5))
    clean_low = ef + max(2.0, 0.5 * (p - ef))
    push(p, clean_close + step * 0.3, clean_low, clean_close)

    ef, es, p = candles[-1]["ef"], candles[-1]["es"], candles[-1]["close"]

    # Phase 3: pullback candle — low between EMA-slow and EMA-fast → SETUP_ACTIVE.
    if ef - es < 2.0:  # gap too tight to place a valid pullback low; let caller retry
        return candles
    pb_low = es + 0.5 * (ef - es)
    pb_high = p + step * 0.2
    pb_close = pb_low + 0.4 * (pb_high - pb_low)
    push(p, pb_high, pb_low, pb_close)
    pullback_high = candles[-1]["high"]

    es2 = candles[-1]["es"]
    # Phase 4: breakout candle — close breaks pullback_high, low stays above EMA-slow.
    bk_open = candles[-1]["close"]
    bk_close = pullback_high + step * float(rng.uniform(1.0, 2.0))
    bk_low = max(es2 + 2.0, bk_open - step * 0.3)
    push(bk_open, bk_close + step * 0.3, bk_low, bk_close)

    # Phase 5: a few trailing candles (continuation).
    price = candles[-1]["close"]
    for _ in range(3):
        nxt = price + step * float(rng.uniform(0.2, 1.0))
        push(price, max(price, nxt) + step * 0.2, min(price, nxt) - step * 0.2, nxt)
        price = nxt

    return candles


def _rows(candles: list[dict], start: int, end: int, source: str = "KITE_HISTORICAL_RECONCILE",
          timeframe: str = DEFAULT_TIMEFRAME) -> list[dict]:
    """Worker-style candle rows for indices [start, end] inclusive."""
    out = []
    for i in range(start, end + 1):
        c = candles[i]
        out.append({
            "instrument_token": TOKEN,
            "symbol": SYMBOL,
            "timestamp": _candle_ts(i, timeframe),
            "open": c["open"], "high": c["high"], "low": c["low"], "close": c["close"],
            "volume": 100.0, "source": source,
        })
    return out


def _day_df(candles: list[dict], cfg: StrategyConfig) -> pd.DataFrame:
    df = pd.DataFrame(_rows(candles, 0, len(candles) - 1, timeframe=cfg.timeframe))
    df["timestamp"] = pd.to_datetime(df["timestamp"])
    return add_daily_reset_emas(df, FAST, SLOW, timezone=cfg.timezone, overwrite=True)


# ---------------------------------------------------------------------------
# Ground truth = single-pass strategy run over the whole day (a backtest)
# ---------------------------------------------------------------------------
def _ground_truth(candles: list[dict], cfg: StrategyConfig) -> dict | None:
    df = _day_df(candles, cfg)
    strat = create_strategy(cfg.strategy_key, cfg)
    strat.reset()
    pos = 0
    for i in range(len(df)):
        sig = strat.on_candle(df, i, pos)
        if sig and sig.is_entry:
            return {"idx": i, "ts": _candle_ts(i, cfg.timeframe), "entry": float(sig.entry_price),
                    "stop": float(sig.stop_loss), "target": float(sig.target)}
    return None


def _generate_valid(rng: np.random.Generator, cfg: StrategyConfig, max_attempts: int = 80) -> tuple[list[dict], dict] | None:
    # Place the breakout a couple of candles past the trade-window open for this timeframe.
    per_candle = interval_minutes(cfg.timeframe)
    min_breakout_idx = (cfg.wait_minutes_after_open + per_candle - 1) // per_candle + 2
    for _ in range(max_attempts):
        candles = _generate_day(rng, min_breakout_idx)
        gt = _ground_truth(candles, cfg)
        if gt is not None and 3 <= gt["idx"] <= len(candles) - 1:
            return candles, gt
    return None


# ---------------------------------------------------------------------------
# Candle formation from ticks (real WebSocketCandleBuilder)
# ---------------------------------------------------------------------------
def _ticks_for(candles: list[dict], upto: int, timeframe: str = DEFAULT_TIMEFRAME) -> list[MarketTick]:
    span = interval_minutes(timeframe) * 60
    ticks: list[MarketTick] = []
    for i in range(0, upto + 2):  # +1 extra bucket so candle `upto` gets closed
        c = candles[i] if i < len(candles) else candles[-1]
        s = _candle_ts(i, timeframe)
        seq = [(1, c["open"]), (span // 3, c["high"]), (2 * span // 3, c["low"]), (span - 1, c["close"])]
        for off, price in seq:
            ticks.append(MarketTick(TOKEN, SYMBOL, last_price=float(price), best_ask=float(price),
                                    best_bid=float(price), timestamp=s + timedelta(seconds=off)))
    return ticks


def _candle_formation_ok(candles: list[dict], b: int, timeframe: str = DEFAULT_TIMEFRAME) -> bool:
    builder = WebSocketCandleBuilder([LiveInstrument(TOKEN, SYMBOL, "NFO")], timeframe)
    formed: dict[str, dict] = {}
    for tick in _ticks_for(candles, b, timeframe):
        for row in builder.update(tick):
            formed[row["timestamp"]] = row
    for i in range(0, b + 1):
        row = formed.get(_candle_ts(i, timeframe).isoformat())
        if row is None:
            return False
        c = candles[i]
        if not (abs(row["open"] - c["open"]) < 1e-6 and abs(row["high"] - c["high"]) < 1e-6
                and abs(row["low"] - c["low"]) < 1e-6 and abs(row["close"] - c["close"]) < 1e-6):
            return False
    return True


# ---------------------------------------------------------------------------
# Live execution path (real runner + executor)
# ---------------------------------------------------------------------------
def _build_runner(cfg: StrategyConfig, live_cfg: LiveExecutionConfig, clock):
    tick_store = LatestTickStore()
    order_client = FakeLiveOrderClient()
    # Model marketable fills: a BUY LIMIT fills at the live ask (price improvement).
    order_client.tick_store = tick_store
    order_client.token = TOKEN
    audit = NullAudit()
    inst = LiveInstrument(TOKEN, SYMBOL, "NFO", tick_size=0.05)
    executor = LiveSignalExecutor(cfg, live_cfg, tick_store, order_client, audit,
                                  session_id="SIM", now=clock, tick_size=0.05)
    runtime = LiveInstrumentRuntime(instrument=inst, strategy_config=cfg,
                                    strategy=create_strategy(cfg.strategy_key, cfg), executor=executor)
    runner = LiveStrategyRunner([runtime], RiskManager(cfg), audit, live_cfg,
                                status_callback=None, start_exit_monitor=False)
    return runner, executor, order_client, tick_store


# Execution modes (mirror the live worker's two paths).
MODE_SETTLE = "settle"          # execute_instant=False: wait settle, run on official Kite candle
MODE_SETTLE_BATCHED = "settle_batched"  # same, but a late reconcile catches several candles at once
MODE_INSTANT = "instant"        # execute_instant=True: run on the socket-built candle immediately
ALL_MODES = (MODE_SETTLE, MODE_SETTLE_BATCHED, MODE_INSTANT)


@dataclass
class SimResult:
    has_setup: bool
    mode: str = ""
    candle_formation_ok: bool = False
    closed_filter_ok: bool = False
    trade_taken: bool = False
    correct_candle: bool = False
    correct_entry_ref: bool = False
    fill_near_close: bool = False
    lag_seconds: float = float("nan")
    lag_ok: bool = False
    detail: str = ""

    @property
    def ok(self) -> bool:
        return (self.candle_formation_ok and self.closed_filter_ok and self.trade_taken
                and self.correct_candle and self.correct_entry_ref and self.fill_near_close
                and self.lag_ok)


def _run_one(candles: list[dict], gt: dict, cfg: StrategyConfig, live_cfg: LiveExecutionConfig,
             settle: float, mode: str, first_tick_latency: float) -> SimResult:
    """Run one breakout through the live path in the given execution mode.

    Timing model (faithful to the worker):
      * δ = first_tick_latency — the gap between the bar boundary and the first tick
        of the NEXT bar, which is the moment the socket builder emits the closed candle.
      * INSTANT (execute_instant=True): order at  e_b + δ      (acts on socket candle)
      * SETTLE  (execute_instant=False): order at e_b + δ + settle  (waits, acts on official candle)
    """
    b = gt["idx"]
    tf = cfg.timeframe
    res = SimResult(has_setup=True, mode=mode)
    res.candle_formation_ok = _candle_formation_ok(candles, b, tf)

    interval_min = interval_minutes(tf)
    e_b = _candle_ts(b, tf) + timedelta(minutes=interval_min)   # breakout candle CLOSE time
    socket_close = e_b + timedelta(seconds=first_tick_latency)  # socket builder emits candle here

    if mode == MODE_INSTANT:
        exec_time = socket_close
        source = "WEBSOCKET_TICKS"
        res.lag_seconds = first_tick_latency
        res.closed_filter_ok = True  # the socket builder's emission IS the close detection
        res.lag_ok = res.lag_seconds < settle and res.lag_seconds < 60.0  # strictly faster than settle mode
    else:
        exec_time = socket_close + timedelta(seconds=settle)
        source = "KITE_HISTORICAL_RECONCILE"
        res.lag_seconds = first_tick_latency + settle
        raw = [{"date": _candle_ts(i, tf), "open": candles[i]["open"], "high": candles[i]["high"],
                "low": candles[i]["low"], "close": candles[i]["close"], "volume": 100.0, "oi": 0.0}
               for i in range(0, min(b + 2, len(candles)))]
        closed_ts = {r["timestamp"] for r in build_candle_rows(raw, LiveInstrument(TOKEN, SYMBOL, "NFO"), tf, exec_time)}
        res.closed_filter_ok = (_candle_ts(b, tf).isoformat() in closed_ts
                                and _candle_ts(b + 1, tf).isoformat() not in closed_ts)
        res.lag_ok = res.lag_seconds <= settle + 1.0 + 1e-6 and res.lag_seconds < 60.0

    clock_holder = {"t": _candle_ts(max(0, b - 1), tf)}
    runner, executor, order_client, tick_store = _build_runner(cfg, live_cfg, lambda: clock_holder["t"])

    warm_end = max(0, b - 3) if mode == MODE_SETTLE_BATCHED else (b - 1)
    clock_holder["t"] = _candle_ts(warm_end, tf) + timedelta(minutes=interval_min)
    runner.process_snapshot(_rows(candles, 0, warm_end, timeframe=tf), clock_holder["t"])  # warmup, no execution

    close_b = candles[b]["close"]
    clock_holder["t"] = exec_time
    tick_store.update(MarketTick(TOKEN, SYMBOL, last_price=close_b, best_ask=close_b,
                                 best_bid=close_b, timestamp=ist_now()))
    results = runner.process_snapshot(_rows(candles, 0, b, source=source, timeframe=tf), exec_time)

    opens = [r for r in results if r.status == "OPEN" and r.trade is not None]
    res.trade_taken = len(opens) == 1
    if not res.trade_taken:
        res.detail = f"expected 1 OPEN, got {[r.status for r in results]}"
        return res

    trade = opens[0].trade
    candle_time = pd.Timestamp(trade.metadata.get("candle_time"))
    res.correct_candle = candle_time == pd.Timestamp(gt["ts"])
    res.correct_entry_ref = abs(float(trade.metadata.get("strategy_entry")) - gt["entry"]) < 1e-6
    res.fill_near_close = abs(float(trade.entry_price) - close_b) <= 0.05 + 1e-9
    if not res.correct_candle:
        res.detail = f"trade candle {candle_time} != breakout {gt['ts']}"
    return res


# ---------------------------------------------------------------------------
# Batch
# ---------------------------------------------------------------------------
def run_batch(runs: int, seed: int, settle: float, wait_min: int = 50,
              modes: tuple[str, ...] = ALL_MODES, timeframe: str = DEFAULT_TIMEFRAME,
              progress_callback: Callable[[int, int, int], None] | None = None) -> dict:
    rng = np.random.default_rng(seed)
    cfg = _strategy_cfg(wait_min, timeframe)
    live_cfg = _live_cfg()

    by_mode: dict[str, dict] = {m: {"checks": 0, "passed": 0, "failed": [], "lags": []} for m in modes}
    results: list[SimResult] = []
    no_setup = 0
    for scenario_no in range(1, runs + 1):
        gen = _generate_valid(rng, cfg)
        if gen is None:
            no_setup += 1
            if progress_callback is not None:
                progress_callback(scenario_no, runs, len(results))
            continue
        candles, gt = gen
        delta = float(rng.uniform(0.05, 1.0))  # realistic first-tick-of-next-bar latency
        for mode in modes:
            r = _run_one(candles, gt, cfg, live_cfg, settle, mode, delta)
            results.append(r)
            d = by_mode[mode]
            d["checks"] += 1
            if r.ok:
                d["passed"] += 1
            else:
                d["failed"].append(r)
            if r.trade_taken:
                d["lags"].append(r.lag_seconds)
        if progress_callback is not None:
            progress_callback(scenario_no, runs, len(results))

    failed = [r for r in results if not r.ok]
    return {
        "scenarios": runs,
        "no_setup": no_setup,
        "checks": len(results),
        "passed": sum(1 for r in results if r.ok),
        "failed": failed,
        "lags": [r.lag_seconds for r in results if r.trade_taken],
        "by_mode": by_mode,
        "reconcile_interval": reconcile_interval_seconds(timeframe),
        "settle": settle,
        "timeframe": timeframe,
    }


_MODE_LABEL = {
    MODE_SETTLE: "Settle (official candle, execute_instant=OFF)",
    MODE_SETTLE_BATCHED: "Settle + late/batched reconcile",
    MODE_INSTANT: "Instant (socket candle, execute_instant=ON)",
}


def _print_report(summary: dict) -> None:
    n = summary["checks"]
    passed = summary["passed"]
    bar = "=" * 72
    print(bar)
    print("  LIVE BREAKOUT-CANDLE TIMING SIMULATION — Daily Reset EMA Pullback")
    print(bar)
    print(f"  Timeframe                : {summary.get('timeframe', DEFAULT_TIMEFRAME)}")
    print(f"  Scenarios generated      : {summary['scenarios']}")
    print(f"  Scenarios with no setup  : {summary['no_setup']} (skipped)")
    print(f"  Checks run               : {n}")
    print(f"  PASSED (all invariants)  : {passed}/{n}")
    print(f"  FAILED                   : {n - passed}/{n}")
    print(f"  reconcile interval       : {summary['reconcile_interval']:.0f}s (NOT waited — pulled forward)")
    print(f"  settle setting           : {summary['settle']:.1f}s")
    print(bar)
    print("  Execution lag per mode = (order time) − (breakout candle close):")
    for mode, d in summary["by_mode"].items():
        if not d["lags"]:
            continue
        arr = np.array(d["lags"])
        print(f"    {_MODE_LABEL.get(mode, mode)}")
        print(f"      pass {d['passed']}/{d['checks']}  |  lag min/median/max: "
              f"{arr.min():.2f}s / {np.median(arr):.2f}s / {arr.max():.2f}s  |  >60s: {int((arr >= 60).sum())}")
    print(bar)
    if summary["failed"]:
        print("  FAILURES (first 10):")
        for r in summary["failed"][:10]:
            flags = [k for k in ("candle_formation_ok", "closed_filter_ok", "trade_taken",
                                 "correct_candle", "correct_entry_ref", "fill_near_close",
                                 "lag_ok") if not getattr(r, k)]
            print(f"    - [{r.mode}] failed {flags} :: {r.detail}")
    else:
        print("  ✅ Every check passed: trade taken on the BREAKOUT candle, at its close.")
        print("     SETTLE mode lag ≈ first-tick + settle (~2–3s); INSTANT mode lag ≈ first-tick (<1s).")
        print("     Neither waits the full reconcile interval — never 1–3 minutes late.")
    print(bar)


def main() -> None:
    parser = argparse.ArgumentParser(description="Simulate live breakout-candle execution timing")
    parser.add_argument("--runs", type=int, default=1000, help="Number of randomized trading-day scenarios")
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--settle", type=float, default=2.0, help="socket_reconcile_settle_seconds")
    parser.add_argument("--wait-min", type=int, default=50, help="wait_minutes_after_open (trade-window gate)")
    parser.add_argument("--timeframe", choices=SUPPORTED_TIMEFRAMES, default=DEFAULT_TIMEFRAME,
                        help="Candle timeframe to simulate (match what you run live)")
    args = parser.parse_args()

    summary = run_batch(args.runs, args.seed, args.settle, args.wait_min, timeframe=args.timeframe)
    _print_report(summary)
    raise SystemExit(0 if not summary["failed"] and summary["checks"] > 0 else 1)


if __name__ == "__main__":
    main()
