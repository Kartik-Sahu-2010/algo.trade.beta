# /download-data — Download historical data from Kite Connect

Download OHLCV candle data for a symbol and save it locally.

## Prerequisites check

1. Verify `.env` exists and has credentials:
   ```bash
   grep -c "KITE_API_KEY=." .env 2>/dev/null || echo "missing"
   grep -c "KITE_ACCESS_TOKEN=." .env 2>/dev/null || echo "missing"
   ```
   If missing, tell the user to copy `.env.example → .env` and fill in their credentials.

2. Check kiteconnect is installed:
   ```bash
   .venv/bin/python -c "import kiteconnect" 2>&1
   ```
   If not: `.venv/bin/pip install kiteconnect`

## Run the download

Use `$ARGUMENTS` to extract symbol, date range, and interval. Defaults:
- symbol: NIFTY
- from: 2025-01-01
- to: 2025-12-31
- interval: 5minute
- output: `data/{SYMBOL}_{INTERVAL}.csv`

```bash
.venv/bin/python scripts/download_kite_data.py \
  --symbol SYMBOL \
  --from FROM_DATE \
  --to TO_DATE \
  --interval INTERVAL \
  --output data/SYMBOL_INTERVAL.csv
```

## After download

1. Confirm the number of rows downloaded.
2. Show the first 3 rows so the user can verify the format.
3. Tell the user to use this CSV path in the Backtest page or CLI.

## Notes
- Kite access tokens expire daily — if you get a 403, the user must refresh the token.
- Data is cached locally in `data/cache/` as parquet — re-running with the same params is fast.
- To force re-download (bypass cache), add `--no-cache` to the command.
