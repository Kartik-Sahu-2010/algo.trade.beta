#!/usr/bin/env python3
"""
CLI script to run a backtest without the Streamlit UI.

Usage:
    python scripts/run_backtest.py --csv data/NIFTY_5min.csv --symbol NIFTY
    python scripts/run_backtest.py --csv data/NIFTY_5min.csv --from 2025-01-01 --to 2025-06-30 --rr 4
"""
from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dotenv import load_dotenv
load_dotenv()

from src.core.logger import setup_logging
import os
setup_logging(log_level=os.environ.get("LOG_LEVEL", "DEBUG"), log_file="logs/algo_trade.log")

from config.settings import StrategyConfig
from src.core.enums import FillPolicy, TradingMode
from src.data.csv_data_provider import CsvDataProvider
from src.engine.backtest_engine import BacktestEngine
from src.strategies.daily_reset_ema_pullback import DailyResetEMAPullbackStrategy


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run EMA Pullback Backtest")
    parser.add_argument("--csv", required=True, help="Path to OHLCV CSV file")
    parser.add_argument("--symbol", default="NIFTY")
    parser.add_argument("--token", type=int, default=256265)
    parser.add_argument("--timeframe", default="5minute")
    parser.add_argument("--from", dest="from_date", default="2025-01-01")
    parser.add_argument("--to", dest="to_date", default="2025-12-31")
    parser.add_argument("--fast-ema", type=int, default=20)
    parser.add_argument("--slow-ema", type=int, default=50)
    parser.add_argument("--rr", type=float, default=4.0)
    parser.add_argument("--qty", type=int, default=1)
    parser.add_argument("--wait", type=int, default=50, help="Wait minutes after open")
    parser.add_argument(
        "--fill-policy",
        choices=["CONSERVATIVE", "OPTIMISTIC", "INTRABAR_UNKNOWN"],
        default="CONSERVATIVE",
    )
    parser.add_argument("--output-csv", default=None, help="Save trade journal to this CSV")
    return parser.parse_args()


def main() -> None:
    args = parse_args()

    from_date = date.fromisoformat(args.from_date)
    to_date = date.fromisoformat(args.to_date)

    cfg = StrategyConfig(
        symbol=args.symbol,
        instrument_token=args.token,
        timeframe=args.timeframe,
        from_date=from_date,
        to_date=to_date,
        fast_ema_length=args.fast_ema,
        slow_ema_length=args.slow_ema,
        risk_reward=args.rr,
        wait_minutes_after_open=args.wait,
        quantity=args.qty,
        fill_policy=FillPolicy(args.fill_policy),
        mode=TradingMode.BACKTEST,
    )

    print(f"Loading data from: {args.csv}")
    provider = CsvDataProvider(args.csv)
    df = provider.get_historical_candles(args.token, from_date, to_date, args.timeframe)

    if df.empty:
        print("No data found for the specified date range. Exiting.")
        sys.exit(1)

    print(f"Loaded {len(df)} candles for {args.symbol}")

    strategy = DailyResetEMAPullbackStrategy(cfg)
    engine = BacktestEngine(strategy, cfg)
    result = engine.run(df)

    m = result.metrics
    print("\n" + "=" * 60)
    print(f"  BACKTEST RESULTS — {args.symbol} ({from_date} → {to_date})")
    print("=" * 60)
    print(f"  Total Trades    : {m['total_trades']}")
    print(f"  Win Rate        : {m['win_rate']:.1f}%")
    print(f"  Total PnL       : ₹{m['total_pnl']:,.2f}")
    print(f"  Gross Profit    : ₹{m['gross_profit']:,.2f}")
    print(f"  Gross Loss      : ₹{m['gross_loss']:,.2f}")
    print(f"  Profit Factor   : {m['profit_factor']:.2f}")
    print(f"  Avg Win         : ₹{m['avg_win']:.2f}")
    print(f"  Avg Loss        : ₹{m['avg_loss']:.2f}")
    print(f"  Expectancy      : ₹{m['expectancy']:.2f}")
    print(f"  Max Drawdown    : ₹{m['max_drawdown']:,.2f} ({m['max_drawdown_pct']:.1f}%)")
    print(f"  Win Streak      : {m['longest_win_streak']}")
    print(f"  Loss Streak     : {m['longest_loss_streak']}")
    if m.get("sharpe_ratio"):
        print(f"  Sharpe Ratio    : {m['sharpe_ratio']:.2f}")
    print()
    print("  Pine Script Summary:")
    print(f"  Win Trades={m['winning_trades']}  Win Move={m['avg_win_move']:.2f}  "
          f"Loss Trades={m['losing_trades']}  Loss Move={m['avg_loss_move']:.2f}")
    print("=" * 60)

    if args.output_csv:
        result.trades.to_csv(args.output_csv, index=False)
        print(f"\nTrade journal saved to: {args.output_csv}")


if __name__ == "__main__":
    main()
