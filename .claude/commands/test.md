# /test — Run the test suite

Run pytest against the algo-trading system's test suite with optional coverage.

## What to do

1. Run all tests with verbose output:
   ```bash
   .venv/bin/python -m pytest tests/ -v
   ```

2. If `$ARGUMENTS` contains `--coverage` or `-c`, run with coverage:
   ```bash
   .venv/bin/python -m pytest tests/ -v --cov=src --cov-report=term-missing
   ```

3. If `$ARGUMENTS` names a specific file (e.g. `test_strategy_logic`), run only that file:
   ```bash
   .venv/bin/python -m pytest tests/test_strategy_logic.py -v
   ```

4. Parse the output and report:
   - Total tests, passed, failed, skipped
   - List any failing tests with their assertion error
   - If all pass, confirm "✅ All N tests pass"

5. If any test fails, investigate the failure:
   - Read the relevant source file and test file
   - Identify whether it's a logic bug or a test data issue
   - Propose a fix, but DO NOT apply it without asking the user

## Test files and what they cover
| File | Covers |
|---|---|
| `test_daily_reset_ema.py` | EMA daily reset, Pine Script formula accuracy |
| `test_strategy_logic.py` | State machine transitions, entry/exit rules |
| `test_backtest_engine.py` | Full engine: SL/target/force exit/fill policy |
| `test_risk_manager.py` | Risk validation: duplicate trades, daily limits |
