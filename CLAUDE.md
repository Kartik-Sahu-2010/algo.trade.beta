# CLAUDE.md — Algo Trade Beta (EMA Pullback Strategy)

> **Read this entire file before modifying any code.**  
> It documents the architecture rules, strategy logic, and safety invariants that every Claude Code session must follow.

---

## Project Purpose

A Python algo-trading system that faithfully ports a Pine Script daily-reset EMA pullback strategy.
Supports historical backtesting, Streamlit dashboard, Kite Connect data integration, paper trading,
and (with explicit configuration) live trading.

This is **not financial advice software**. The system defaults to backtest mode.
Live trading requires explicit, multi-level authorization.

---

## Repository Map

```
config/           — Pydantic settings, YAML instrument/strategy defaults
src/core/         — Domain models (Candle, Signal, Trade), enums, exceptions, time utils
src/indicators/   — EMA calculation; daily_reset_ema.py is the key file
src/data/         — MarketDataProvider interface + CSV and Kite implementations
src/strategies/   — BaseStrategy interface + DailyResetEMAPullbackStrategy
src/brokers/      — Broker interface + BacktestBroker, PaperBroker, KiteBroker
src/engine/       — BacktestEngine, RiskManager, Metrics, Portfolio, TradeManager
src/ui/           — Streamlit app (app.py) + pages/ + components/
tests/            — pytest unit and integration tests
scripts/          — CLI: run_backtest.py, download_kite_data.py
```

---

## Architecture Rules (SOLID)

### Single Responsibility
| Class/Module | ONLY does |
|---|---|
| `DailyResetEMAPullbackStrategy` | Generates signals — no orders, no data fetching |
| `BacktestBroker` / `KiteBroker` | Executes orders — no strategy logic |
| `CsvDataProvider` / `KiteDataProvider` | Fetches data — no strategy logic |
| `RiskManager` | Validates risk — no orders, no data |
| `BacktestEngine` | Orchestrates — calls each component through interfaces |
| Streamlit pages | Display and collect input — no business logic |

### Open/Closed
- Add a new strategy by subclassing `BaseStrategy` and implementing `on_candle()`.
- Add a new broker by subclassing `Broker` and implementing `place_order()`, `exit_order()`, `get_open_trades()`, `get_all_trades()`.
- Never modify `BacktestEngine` to accommodate a specific strategy or broker.

### Liskov Substitution
- `BacktestBroker`, `PaperBroker`, and `KiteBroker` are fully substitutable through the `Broker` interface.
- `CsvDataProvider` and `KiteDataProvider` are substitutable through `MarketDataProvider`.

### Interface Segregation
- `MarketDataProvider`: get_historical_candles, get_instrument_token, get_live_tick
- `Broker`: place_order, exit_order, get_open_trades, get_all_trades
- `BaseStrategy`: on_candle, reset
- `RiskManager`: validate_signal, record_trade_pnl, reset_daily

### Dependency Inversion
- `BacktestEngine.__init__` accepts `BaseStrategy`, `Broker`, `RiskManager` — never concrete classes.
- Never import `KiteConnect` inside `BacktestEngine` or any strategy file.

---

## Strategy Logic (Pine Script → Python)

### Indicator: Daily-Reset EMA

**Critical:** Do NOT use `pandas.ewm()` across multiple days. Pine Script resets EMA every day.

```
alpha = 2 / (length + 1)
first candle of day: ema = close
subsequent candles:  ema = alpha * close + (1 - alpha) * prev_ema
```

Implementation: `src/indicators/daily_reset_ema.py:calculate_daily_reset_ema()`

### State Machine

```
IDLE
  ↓ uptrend (EMA20 > EMA50) AND clean candle (low > EMA20) AND can_trade AND no_open_trade
READY_FOR_PULLBACK
  ↓ valid pullback: low < EMA20 AND low > EMA50
SETUP_ACTIVE  [stores pullback_high, setup_low, pullback_bar_index]
  ↓ close > pullback_high AND bar_index > pullback_bar_index
EMIT BUY SIGNAL → engine opens trade

Any state → IDLE when:
  - new trading day
  - EMA20 ≤ EMA50 (trend invalid)
  - low ≤ EMA50 (touches EMA50)
  - outside trade window
  - open position exists
```

### Trade Rules
- **Entry**: `close` of the signal candle (process_orders_on_close=true)
- **Stop loss**: `setup_low` (lowest low of the setup candle sequence)
- **Target**: `entry + risk × RR`
- **Risk**: `entry - setup_low`  — must be > 0
- **Force exit**: At or after 15:10 IST, close position at that candle's close

### Backtest Fill Policy
- `CONSERVATIVE` (default): if stop and target both triggered in the same candle, stop wins
- `OPTIMISTIC`: target wins in same-candle conflict
- `INTRABAR_UNKNOWN`: mark trade as AMBIGUOUS

### Live / Paper Execution Parity

The live executor (`src/engine/live_execution.py`) and worker (`scripts/run_live_session.py`)
mirror the backtest trade rules above, with these real-market adaptations. Keep them aligned:

- **Force exit (15:10)**: `LiveSignalExecutor.monitor_trade_until_exit` squares off any open trade
  at/after `force_exit_hour:force_exit_minute` — cancels the resting target/stop, exits at market,
  records PnL, and clears `active_trade`. Do **not** rely on broker intraday auto-square-off. The
  injectable `now` clock on the executor exists so this is testable; never replace it with wall-clock
  reads inside the monitor.
- **Strategy runs on official candles only**: signals are executed from `KITE_HISTORICAL_RECONCILE`
  candles, not WebSocket-built ones. A closed socket candle only updates the chart and pulls the next
  reconcile forward (`socket_reconcile_settle_seconds`). Never route socket-built OHLC into
  `process_snapshot` for execution.
- **Entry cap is risk-relative**: `entry_cap = entry + max(entry_bandwidth_points,
  max_entry_slippage_risk_fraction × risk)`. Live fills at the candle close are unattainable, so the
  cap bounds adverse slippage relative to the trade's own risk. Backtest remains the idealised
  benchmark; expect (and accept) fewer/different live entries than backtest.
- **Exit cancellation is verified (no native OCO)**: target and stop rest simultaneously. Always
  cancel-then-re-check; if a resting order filled during the cancel, reuse that fill instead of
  sending another market order, and emit a CRITICAL failure if a double sell is suspected. Use
  `_cancel_order_verified` for any exit-order cancellation.
- **All priced orders are rounded to the instrument tick size** (`round_to_tick`, tick captured into
  `LiveInstrument` at resolution) or Kite rejects them as "Invalid price". BUY entry limit rounds
  **down** (never exceed the cap); target and stop round to **nearest**. Exit levels are rounded once
  in `_open_trade` so the resting orders, the tick monitor, and PnL accounting share the same prices.
  MARKET/force-exit orders carry no price and are always tick-safe.

---

## Adding a New Strategy

1. Create `src/strategies/my_strategy.py`
2. Subclass `BaseStrategy` and implement `on_candle(candles, current_idx, position_size) -> Optional[Signal]`
3. Never access `candles.iloc[current_idx + n]` (lookahead)
4. Never import KiteConnect or any broker inside the strategy
5. Add unit tests in `tests/test_my_strategy.py`
6. Add the strategy to the Streamlit sidebar dropdown in `src/ui/pages/backtest.py`

---

## Adding a New Broker

1. Create `src/brokers/my_broker.py`
2. Subclass `Broker` and implement `place_order`, `exit_order`, `get_open_trades`, `get_all_trades`
3. Add safety gate if the broker places real orders (see `KiteBroker._assert_live_allowed()`)
4. Wire into the UI in `src/ui/pages/live_monitor.py`

---

## How to Run

### Streamlit Dashboard
```bash
pip install -r requirements.txt
streamlit run src/ui/app.py
```

### CLI Backtest (no UI)
```bash
python scripts/run_backtest.py --csv data/NIFTY_5min.csv --symbol NIFTY --rr 4 --from 2025-01-01 --to 2025-06-30
```

### Download Kite Data
```bash
cp .env.example .env  # fill in KITE_API_KEY and KITE_ACCESS_TOKEN
python scripts/download_kite_data.py --symbol NIFTY --from 2025-01-01 --to 2025-12-31
```

### Run Tests
```bash
pytest -v
pytest tests/test_daily_reset_ema.py -v  # EMA unit tests only
pytest tests/test_strategy_logic.py -v   # strategy state machine tests
```

---

## Kite Credentials

**Never hardcode credentials.** Always use environment variables.

```
KITE_API_KEY=your_key
KITE_API_SECRET=your_secret
KITE_ACCESS_TOKEN=your_daily_token
```

Access tokens expire every day. Refresh them via the Kite login flow.
`KiteDataProvider` and `KiteBroker` read these from environment automatically.

---

## Live Trading Safety Protocol

**Live trading is OFF by default.** Two gates must both be open:

1. `ENABLE_LIVE_TRADING=true` in `.env`
2. `config.mode == TradingMode.LIVE`

`KiteBroker._assert_live_allowed()` enforces this before every order.
The Streamlit Live Monitor page adds a third gate: an explicit confirmation checkbox.

**Never bypass these gates.** Never set `ENABLE_LIVE_TRADING=true` in shared or CI environments.

---

## Lookahead Bias Rules

These must NEVER be violated:

1. `BacktestEngine` passes `current_idx` to `strategy.on_candle()` — the strategy must only access `candles.iloc[0..current_idx]`.
2. `calculate_daily_reset_ema()` processes rows sequentially with a simple loop — never uses future values.
3. Indicator columns are pre-computed over the full DataFrame before the loop starts — this is safe because the EMA formula only uses past data. If you add a new indicator, verify it has no future dependency.
4. Entry fills happen at `close` of the signal candle — the candle is already complete.
5. Exit checks happen on the *next* candle after entry.

Any new code that accesses `iloc[current_idx + n]` for n > 0 introduces lookahead bias and must be removed.

---

## Coding Standards

- Python 3.11+
- Typed with `from __future__ import annotations` and type hints on all functions
- Pydantic for all config/settings models
- `loguru` or standard `logging` (not `print()`) for all operational messages
- No global mutable state except Pydantic settings singletons in `config/settings.py`
- No comments explaining WHAT code does — only WHY if non-obvious
- All secrets through environment variables only
- `pathlib.Path` for all filesystem operations

---

## Disclaimer

This software is provided for research and educational purposes.
It is NOT financial advice. Trading involves risk of loss.
The authors accept no liability for trading losses resulting from use of this software.
