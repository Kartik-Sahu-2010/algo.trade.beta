# /backtest — Run a CLI backtest

Run the EMA pullback backtest from the terminal against a local CSV file.

## What to do

1. Check that `.venv` exists. If not, tell the user to run:
   ```bash
   python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
   ```

2. Ask the user for the CSV path if `$ARGUMENTS` is empty, otherwise use the first argument as the CSV path.

3. Run the backtest with sane defaults. Use this command (substitute CSV_PATH):
   ```bash
   .venv/bin/python scripts/run_backtest.py \
     --csv CSV_PATH \
     --symbol NIFTY \
     --from 2025-01-01 \
     --to 2025-12-31 \
     --rr 4 \
     --output-csv data/last_backtest_trades.csv
   ```

4. If `$ARGUMENTS` contains flags like `--symbol`, `--from`, `--to`, `--rr`, pass them through verbatim.

5. After the run, show the printed results summary. If `data/last_backtest_trades.csv` was written, mention that the trade journal was saved there.

6. If the run fails, show the error and suggest checking:
   - CSV column names (need: timestamp, open, high, low, close, volume)
   - Date range (--from / --to must overlap data)
   - venv is active and dependencies installed

## Notes
- Never modify strategy parameters without asking the user first.
- Default fill policy is CONSERVATIVE (stop wins same-candle conflicts).
- Logs are written to `logs/algo_trade.log`. Check there for detailed trace.
