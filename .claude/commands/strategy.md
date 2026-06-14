# /strategy — Explain or debug the current strategy state

Answer questions about the EMA pullback strategy logic, debug a specific backtest result, or trace why a trade was or wasn't taken.

## What to do

### If the user asks "why was no trade taken on DATE?"

1. Read `data/last_backtest_trades.csv` to check if there were any trades that day.
2. Read the last backtest log filtered to that date:
   ```bash
   grep "DATE" logs/algo_trade.log | head -50
   ```
3. Read the strategy source to trace the state machine:
   - [src/strategies/daily_reset_ema_pullback.py](src/strategies/daily_reset_ema_pullback.py)
4. Explain which condition failed:
   - Was the market in uptrend? (EMA20 > EMA50)
   - Was there a clean candle above EMA20?
   - Was there a valid pullback?
   - Did close ever break pullback_high?
   - Was the time outside the trade window (before 10:05 or after 15:10)?

### If the user asks "explain the strategy"

Explain these points clearly:

**Setup:**
- Both EMAs (20 and 50) reset to the first candle's close every morning
- Trade window: 50 min after 9:15 AM = 10:05 AM, until 3:10 PM

**State machine:**
```
IDLE
  → clean candle (low > EMA20) in uptrend (EMA20 > EMA50) → READY_FOR_PULLBACK
  → pullback (low < EMA20 AND low > EMA50) → SETUP_ACTIVE [stores pullback_high, setup_low]
  → close > pullback_high on a LATER bar → BUY SIGNAL
```

**Trade:**
- Entry: close of signal candle
- Stop: setup_low (lowest low of setup)
- Target: entry + risk × RR (default 4)
- Force exit: 15:10 IST

**Resets that cancel setup:**
- New trading day
- EMA20 ≤ EMA50 (trend gone)
- Any candle low ≤ EMA50 (deep pullback)
- Trade window closes
- Already in a trade

### If the user asks "add a condition to the strategy"

1. Read [src/strategies/daily_reset_ema_pullback.py](src/strategies/daily_reset_ema_pullback.py)
2. Read [src/strategies/base.py](src/strategies/base.py)
3. Identify where in the state machine to add the condition
4. Propose the change and ask the user to confirm before editing
5. Add a unit test in [tests/test_strategy_logic.py](tests/test_strategy_logic.py) for the new condition
