# Feature: Fast EMA < Slow EMA Exit Condition

## What it does

When a trade is open and the fast EMA (EMA20) crosses below the slow EMA (EMA50),
the strategy considers the uptrend invalidated and exits the trade.

The exit is deferred by one candle:
- **Detection candle**: fast EMA < slow EMA is observed → flag set, no exit yet
- **Next candle**: exit at that candle's close price, reason = TREND_INVALID

## Priority order (this is the last check)

1. Force exit at 15:10 IST
2. Same-candle conflict (stop AND target both hit)
3. Stop loss hit
4. Target hit
5. **Fast EMA < Slow EMA → exit at close of next candle**

## Architecture decision

This logic belongs in `daily_reset_ema_pullback.py` (the strategy), NOT in the broker or engine.

Reasons:
- The strategy already owns the buy signal generation
- The strategy already resets its setup state when fast EMA < slow EMA (same condition, before entry)
- The broker must remain strategy-agnostic — other strategies may have no EMA at all
- A real broker (Kite) cannot place an "exit if EMA20 < EMA50" order; it must be software-monitored
- Consistent with how live/paper trading works — strategy emits signals, executor acts on them

## Files to change

### 1. `src/strategies/daily_reset_ema_pullback.py`
- Add `_pending_trend_exit: bool = False` to `__init__`
- Add `self._pending_trend_exit = False` to `reset()`
- In `on_candle()`, at the top after computing indicator values:
  - If `_pending_trend_exit` is True and position is open → emit `Signal(signal_type=EXIT, side=SELL, entry_price=candle_close)`; always clear the flag
- In `on_candle()`, in the open-trade guard block (`if not no_open_trade`):
  - If `trend_invalid` → set `_pending_trend_exit = True`

### 2. `src/engine/backtest_engine.py`
- After calling `strategy.on_candle()`, handle EXIT signal:
  ```python
  if signal and signal.is_exit:
      for trade in list(self.broker.get_open_trades()):
          trade.exit_time = ts
          self.broker.exit_order(trade, float(row["close"]), ExitReason.TREND_INVALID)
          self.risk.record_trade_pnl(trade_date, trade.pnl)
  elif signal and signal.is_entry:
      ...
  ```

### 3. `src/engine/live_strategy_runner.py` (NOT YET DONE)
- Line 144 currently: `if not signal or not signal.is_entry` → treats EXIT signal as "no signal"
- Needs to detect `signal.is_exit` and call a new exit method on the executor

### 4. `src/engine/live_execution.py` (NOT YET DONE)
- Needs a new public method `execute_exit_signal(signal, token)` 
- Internally reuses `_force_exit_trade()` logic: cancel resting stop/target orders, place market exit
- Exit reason = TREND_INVALID (not FORCE_EXIT)

## Test cases (in `tests/test_backtest_engine.py`)

| Test | Scenario |
|---|---|
| `test_trend_exit_fires_on_next_candle_after_ema_cross` | EMA cross candle 3 → exits at close of candle 4 |
| `test_trend_exit_does_not_exit_on_cross_candle_itself` | No exit on cross candle — deferred by one |
| `test_stop_loss_takes_priority_over_ema_cross` | SL fires on same candle as cross → SL wins |
| `test_target_takes_priority_over_ema_cross` | Target fires on same candle as cross → target wins |
| `test_force_exit_takes_priority_over_pending_trend_exit` | Pending flag set; next candle is 15:10 → FORCE_EXIT wins |
| `test_no_trend_exit_when_fast_ema_above_slow_ema` | Fast EMA stays above slow EMA → no trend exit |

## Current status

- Backtest implementation: **done and reverted** (pending live implementation before re-applying)
- Live / paper implementation: **not done**
- Tests written: **done and reverted** (ready to re-add)
