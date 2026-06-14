#!/usr/bin/env python3
"""
Download historical candle data from Kite Connect and save to parquet.

Prerequisites:
  1. Set KITE_API_KEY and KITE_ACCESS_TOKEN in your .env file.
  2. Install kiteconnect: pip install kiteconnect

Usage:
    python scripts/download_kite_data.py --symbol NIFTY --from 2025-01-01 --to 2025-06-30
    python scripts/download_kite_data.py --token 256265 --interval 5minute --output data/NIFTY_5min.parquet
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dotenv import load_dotenv

load_dotenv()

from src.data.cache import DataCache
from src.data.kite_data_provider import KiteDataProvider


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Download Kite historical data")
    parser.add_argument("--token", type=int, default=None, help="Instrument token")
    parser.add_argument("--symbol", default="NIFTY", help="Symbol to resolve if token not given")
    parser.add_argument("--exchange", default="NSE")
    parser.add_argument("--interval", default="5minute")
    parser.add_argument("--from", dest="from_date", default="2025-01-01")
    parser.add_argument("--to", dest="to_date", default="2025-12-31")
    parser.add_argument("--output", default=None, help="Output parquet path (optional)")
    parser.add_argument("--no-cache", action="store_true", help="Skip cache and re-download")
    return parser.parse_args()


def main() -> None:
    args = parse_args()

    api_key = os.environ.get("KITE_API_KEY", "")
    access_token = os.environ.get("KITE_ACCESS_TOKEN", "")

    if not api_key or not access_token:
        print(
            "ERROR: KITE_API_KEY and KITE_ACCESS_TOKEN must be set in .env\n"
            "Copy .env.example → .env and fill in your credentials."
        )
        sys.exit(1)

    cache = DataCache("data/cache")
    provider = KiteDataProvider(api_key, access_token, cache=cache)

    from_date = date.fromisoformat(args.from_date)
    to_date = date.fromisoformat(args.to_date)

    token = args.token
    if token is None:
        print(f"Resolving instrument token for {args.symbol}/{args.exchange}…")
        token = provider.get_instrument_token(args.symbol, args.exchange)
        if token is None:
            print(f"Could not resolve token for {args.symbol}. Pass --token explicitly.")
            sys.exit(1)
        print(f"Resolved: {args.symbol} → token {token}")

    if args.no_cache:
        cache.invalidate(token, from_date, to_date, args.interval)

    print(f"Downloading {args.interval} data for token {token} [{from_date} → {to_date}]…")
    df = provider.get_historical_candles(token, from_date, to_date, args.interval)

    if df.empty:
        print("No data returned.")
        sys.exit(1)

    print(f"Downloaded {len(df)} candles.")
    print(df.head())

    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        if args.output.endswith(".parquet"):
            df.to_parquet(args.output, index=False)
        else:
            df.to_csv(args.output, index=False)
        print(f"Saved to: {args.output}")


if __name__ == "__main__":
    main()
