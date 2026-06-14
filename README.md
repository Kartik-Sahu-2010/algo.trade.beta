# Algo Trade Beta — Daily-Reset EMA Pullback Strategy

> ⚠️ **Disclaimer**: This software is for research and educational purposes only.  
> It is NOT financial advice. Trading involves substantial risk of loss.  
> Live trading is **disabled by default**. The authors accept no liability for losses.

---

## What This Is

A production-quality Python implementation of a Pine Script EMA pullback strategy with:

- **Daily-reset EMA** (EMA20 and EMA50 reset each trading day, exactly like Pine Script)
- **Streamlit visual dashboard** with candlestick chart, trade markers, equity curve, drawdown
- **Kite Connect integration** for historical data download and (optional) live trading
- **Paper trading mode** to validate before going live
- **Modular SOLID architecture** — strategy, broker, data, risk are all separate

---

## Strategy Logic

1. **Uptrend required**: EMA20 (daily reset) > EMA50 (daily reset)
2. **Clean candle**: candle low > EMA20 → marks start of pullback watch
3. **Valid pullback**: candle low < EMA20 AND candle low > EMA50
4. **Entry**: next candle where `close > pullback candle high` (not same bar)
5. **Stop loss**: lowest low of the pullback setup
6. **Target**: `entry + risk × RR` (default RR=4)
7. **Force exit**: all positions closed at 15:10 IST
8. **Session**: trades only between 10:05 AM and 3:10 PM IST (configurable)

---

## Quick Start

### 1. Install dependencies

```bash
pip install -r requirements.txt
```

### 2. Configure environment

```bash
cp .env.example .env
# Edit .env — fill in Kite credentials if you want live data
# Leave ENABLE_LIVE_TRADING=false (default)
```

### 3. Prepare data

**Option A — Use a CSV file** (recommended for first run):

Your CSV needs columns: `timestamp, open, high, low, close, volume`  
Timestamp can be in any parseable format. The system auto-detects IST.

**Option B — Download from Kite Connect**:

```bash
# Requires valid KITE_API_KEY and KITE_ACCESS_TOKEN in .env
python scripts/download_kite_data.py \
  --symbol NIFTY \
  --from 2025-01-01 \
  --to 2025-06-30 \
  --output data/NIFTY_5min.csv
```

### 4. Run the Streamlit dashboard

```bash
streamlit run src/ui/app.py
```

Navigate to `http://localhost:8501`  
Go to **📈 Backtest** → enter your CSV path → click **Run Backtest**.

### 5. Run CLI backtest (no UI)

```bash
python scripts/run_backtest.py \
  --csv data/NIFTY_5min.csv \
  --symbol NIFTY \
  --from 2025-01-01 \
  --to 2025-06-30 \
  --rr 4 \
  --output-csv trades.csv
```

---

## Run Tests

```bash
pytest                          # all tests
pytest -v                       # verbose output
pytest tests/test_daily_reset_ema.py -v  # EMA unit tests
pytest tests/test_strategy_logic.py -v   # state machine tests
pytest tests/test_backtest_engine.py -v  # integration tests
pytest tests/test_risk_manager.py -v     # risk validation tests
pytest --cov=src --cov-report=html       # coverage report
```

---

## Environment Variables

| Variable | Default | Description |
|---|---|---|
| `KITE_API_KEY` | _(empty)_ | Kite Connect API key |
| `KITE_API_SECRET` | _(empty)_ | Kite Connect API secret |
| `KITE_ACCESS_TOKEN` | _(empty)_ | Daily access token |
| `ENABLE_LIVE_TRADING` | `false` | **Safety gate** — must be `true` for live orders |
| `DEFAULT_MODE` | `BACKTEST` | Default mode: BACKTEST / PAPER / LIVE |
| `LOG_LEVEL` | `INFO` | Log verbosity |
| `DATA_CACHE_DIR` | `data/cache` | Local parquet cache directory |

---

## Adding a New Strategy

1. Create `src/strategies/my_strategy.py`
2. Subclass `BaseStrategy` from `src/strategies/base.py`
3. Implement `on_candle(candles, current_idx, position_size) -> Optional[Signal]`
4. **Never** access `candles.iloc[current_idx + n]` (lookahead bias)
5. Add tests in `tests/test_my_strategy.py`
6. Add to sidebar in `src/ui/pages/backtest.py`

---

## Enabling Paper Trading

Paper trading simulates order execution on live ticks without real orders.

```env
DEFAULT_MODE=PAPER
KITE_API_KEY=your_key
KITE_ACCESS_TOKEN=your_token
```

In the Live Monitor page, select **PAPER** mode. No further gates are required for paper trading.

---

## Enabling Live Trading

> ⛔ Do this only after extensive backtest and paper trading validation.

1. Set in `.env`:
   ```env
   ENABLE_LIVE_TRADING=true
   KITE_API_KEY=your_key
   KITE_ACCESS_TOKEN=your_token
   ```
2. In the Streamlit Live Monitor, select **LIVE** mode
3. Check the confirmation checkbox
4. The `KiteBroker` will now place real orders

Both gates must be open simultaneously. Closing either gate immediately blocks all live orders.

---

## Project Structure

```
config/
  settings.py           — Pydantic settings (StrategyConfig, KiteSettings, AppSettings)
  instruments.yaml      — Default symbols and tokens
  strategy_defaults.yaml

src/
  core/
    enums.py            — TradingMode, Side, ExitReason, StrategyState, FillPolicy
    models.py           — Candle, Signal, Trade, BacktestResult dataclasses
    exceptions.py       — Custom exceptions (RiskViolationError, LiveTradingNotEnabledError)
    time_utils.py       — IST timezone utilities
    validation.py       — DataFrame and price validators

  indicators/
    daily_reset_ema.py  — KEY FILE: daily-reset EMA matching Pine Script
    ema.py              — Standard continuous EMA (for reference)

  data/
    base.py             — MarketDataProvider interface
    csv_data_provider.py
    kite_data_provider.py
    cache.py            — Parquet-based local cache
    resampler.py        — OHLCV timeframe resampling

  strategies/
    base.py             — BaseStrategy interface
    daily_reset_ema_pullback.py  — Pine Script port (state machine)

  brokers/
    base.py             — Broker interface
    backtest_broker.py  — Simulated fills (no real orders)
    paper_broker.py     — Real ticks, simulated orders
    kite_broker.py      — Live order routing (safety-gated)

  engine/
    backtest_engine.py  — Main orchestrator for backtesting
    signal_engine.py    — Rolling candle → signal for live mode
    execution_engine.py — Live/paper candle → order loop
    risk_manager.py     — Pre-trade risk validation
    portfolio.py        — Capital and trade tracking
    trade_manager.py    — Coordinator for live trading
    metrics.py          — Performance metrics calculation

  ui/
    app.py              — Streamlit multi-page entry point
    pages/
      backtest.py       — Backtest configuration and results
      strategy_config.py
      trade_journal.py
      live_monitor.py   — Live/paper monitor with safety gates
    components/
      charts.py         — Plotly candlestick + EMA + trade markers
      metrics_cards.py  — KPI cards
      tables.py         — Trade journal table + CSV download

tests/
  test_daily_reset_ema.py
  test_strategy_logic.py
  test_backtest_engine.py
  test_risk_manager.py

scripts/
  run_backtest.py
  download_kite_data.py
```
