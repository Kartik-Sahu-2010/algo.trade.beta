# Live Mode Execution Plan

This document defines the planned Paper and Live execution design for AlgoTrade Beta.
It is a design plan only. Implementation should happen after review and approval.

## Current Implementation Status

- Streamlit Live Monitor can start/stop a separate `scripts/run_live_session.py` KiteTicker worker.
- If Streamlit is unavailable, `make live-stop` terminates the tracked worker process group, including the macOS `caffeinate` wrapper.
- Each worker writes a frozen `config.json`, `status.json`, `worker.log`, and `ticks.csv` under `data/live_sessions/YYYY-MM-DD/<session_id>/`.
- The worker reconciles closed Kite historical candles every 180 seconds by default and writes the latest snapshot to `candles.csv` beside `ticks.csv`.
- After startup warmup, the worker calculates daily-reset EMAs on reconciled closed candles, calls the selected strategy, validates risk, and routes new signals to the live executor.
- **Strategy execution runs only on official Kite reconciled candles by default.** WebSocket-built candles drive the live chart and, when one closes, pull the next official reconcile forward (`socket_reconcile_settle_seconds`, default 3s, selectable 2–30s in the left panel) so entries act on the same OHLC the backtest sees rather than tick-derived OHLC. The periodic reconcile interval is derived automatically from the timeframe.
- **`execute_instant` flag (left-panel checkbox, default off).** When ON, orders execute the moment a WebSocket candle closes using tick-built OHLC — lowest latency, but the entry can diverge slightly from the backtest. Periodic reconciliation still runs to correct candles/EMAs. When OFF, the settle-then-official-reconcile path above applies. All of these (including the settle seconds and the flag) persist to SQLite (`live_form` setting).
- **The exit monitor enforces the 15:10 force-exit (square-off) in Paper and Live**, matching the backtest. At/after the configured force-exit time an open trade is squared off at market after cancelling its resting target/stop; PnL is recorded and `active_trade` is cleared. This runs ahead of broker intraday auto-square-off.
- **Live entry slippage is bounded relative to trade risk**, not by a fixed point band (see Entry Bandwidth Rule).
- **Opposite/stale exit cancellations are verified.** A resting order that fills while being cancelled is detected and reused instead of placing a duplicate market order, and a CRITICAL failure row is written if a double sell is suspected.
- PAPER mode uses real Kite ticks/candles with fake in-process orders; LIVE mode uses `KiteOrderClient` and remains blocked unless live gates are open.
- Option `BOTH` subscribes to both CE and PE tokens in the WebSocket worker.

## Scope

- Strategy: original `Daily Reset EMA Pullback` strategy.
- Entry: completed candle close breakout signal from the original strategy.
- Stop loss: setup low from the strategy signal.
- Target: `entry + risk * risk_reward` from the strategy signal.
- Exits: target, stop loss, force exit, or kill switch.
- Live candles: hybrid WebSocket ticks plus periodic Kite historical candle reconciliation.
- Modes: Backtest, Paper, Live.

The newer close-below-slow-EMA strategy is not part of this live-mode plan.

## Key Principle

Streamlit is the control panel. The trading loop must run as a separate long-running process or worker.

The UI can start, monitor, and stop a session, but the actual Paper or Live execution loop should keep running independently of Streamlit page reruns.

## Live Mode Caveats

- No software can guarantee zero slippage in real markets.
- The system will control adverse slippage using limit prices, bandwidth checks, order polling, and timeouts.
- If the Mac display sleeps or screensaver starts, the process can continue only if the Mac itself remains awake.
- On macOS, local live sessions should be launched with `caffeinate` so system sleep is prevented while the trading process is active.
- For production reliability, a VPS or always-on server is safer than a laptop.

## Dashboard Parameters

The left panel should be shared across Backtest, Paper, and Live modes, with additional execution controls for Paper and Live.

### Core Controls

| Parameter | Applies To | Notes |
|---|---:|---|
| Mode | Backtest, Paper, Live | Selects execution mode. |
| Strategy | All | Use `Daily Reset EMA Pullback` for current live plan. |
| Asset Type | All | Stock or Option. Live plan starts with Option. |
| Underlying | Option | NIFTY, BANKNIFTY, etc. |
| Expiry | Option | NFO expiry. |
| Strike | Option | Selected strike. |
| Type | Option | CE, PE, or BOTH. BOTH subscribes to CE and PE WebSocket ticks; orders are still placed only for the side whose strategy signal triggers. |
| Interval | All | `minute`, `3minute`, `5minute`, etc. |
| EMA Fast | All | Original strategy parameter. |
| EMA Slow | All | Original strategy parameter. |
| Risk : Reward | All | Target multiple. |
| Wait min after open | All | Blocks entries after market open. |
| Force exit time | All | Example: 15:10 IST. |
| Quantity / Lots | All | Locked once session starts. |
| Max trades per day | All | Risk guard. |
| Max daily loss | All | Risk guard. |
| Max capital per trade | All | Risk guard. |

### Paper and Live Execution Controls

| Parameter | Default | Notes |
|---|---:|---|
| Entry bandwidth points | `1.5` | Floor of the adverse buy-price band above strategy entry, in points. |
| Max entry slippage (× risk) | `0.25` | Adverse slippage cap as a fraction of trade risk (entry − stop). Effective cap = entry + max(bandwidth pts, fraction × risk). Scales across instruments and bounds R:R degradation vs backtest. |
| Entry wait timeout seconds | `10` | If price is above the entry cap, wait this long for it to return into range. |
| Tick watchdog interval ms | `100` (fixed) | No longer a left-panel control; the worker uses a fixed 100 ms. WebSocket ticks are still evaluated immediately — this is only the no-new-tick timeout wakeup. |
| Order checks per second | `2` | Poll Kite order status twice per second by default; separate from WebSocket tick handling. |
| Entry order timeout seconds | `5` | How long a placed entry limit order can remain pending. |
| Stale quote limit seconds | `2` | Ignore the latest WebSocket quote if it is older than this, so entries/exits do not act on stale prices when ticks pause. |
| Exit slippage points | configurable | Used for non-target emergency exits. |
| Exit timeout seconds | `2` to `5` | Shorter than entry timeout. Exits are safety critical. |
| Emergency market exit | `true` | Convert or place market exit after exit timeout when required. |
| Historical reconcile interval seconds | auto | Derived from the timeframe (e.g. 60s for `minute`, 180s for `3minute`); no longer a left-panel control. |
| Execute instantly on socket candle | `false` | Left-panel checkbox. ON: execute orders the instant a WebSocket candle closes (tick-built OHLC, lowest latency, may differ slightly from backtest). OFF: wait the settle delay and execute on the official Kite candle (backtest-faithful). Periodic reconciliation keeps running either way. |
| Socket reconcile settle seconds | `3` | Left-panel selectbox (2/3/4/5/6/10/15/20/30). Used only when 'Execute instantly' is OFF. After a WebSocket candle closes, delay this long before the prompt official reconcile that drives execution (lets Kite's historical API populate the just-closed candle). |
| No tick warning seconds | configurable | Warn if WebSocket heartbeat stops. |
| Prevent system sleep | `true` on macOS | Launch runner through `caffeinate`. |

## Performance And Monitoring Cadence

The Paper/Live runner should use an event-driven loop around WebSocket ticks, not a slow Streamlit rerun loop and not a blind price polling loop.

Latency targets:

| Task | Target | Notes |
|---|---:|---|
| Entry price gate | Immediate on tick | Every WebSocket tick updates best ask/LTP and wakes the waiting entry gate. |
| Target reach check | Immediate on tick | Every WebSocket tick checks whether LTP reaches/crosses target. |
| Stop loss reach check | Immediate on tick | Every WebSocket tick checks whether LTP reaches/crosses stop. |
| No-new-tick watchdog | `<= 100 ms` | Wake periodically only to enforce timeout, stale-tick, reconnect, and kill-switch checks. |
| Kite order status polling | Configurable, default `2/sec` | Do not confuse broker polling with WebSocket tick handling. |

Dashboard parameters must be wired end to end:

1. UI widget value.
2. Frozen session config snapshot.
3. Runner process configuration.
4. Execution manager behavior.
5. CSV audit log value.

For example, changing `Order poll/sec` in the dashboard changes how often the runner polls Kite order status. It must not delay reaction to a real incoming tick.

## Developer Mock Run

Before enabling live mode, run the fake live executor. It uses the same entry wait, order abstraction, target/stop monitor, opposite-order cancellation, and CSV audit path, but it never connects to Kite and never places real orders.

```bash
make live-mock ARGS='--scenario skip'
make live-mock ARGS='--scenario entry'
make live-mock ARGS='--scenario target'
make live-mock ARGS='--scenario stop'
```

Inspect the generated dated CSV files under:

```text
logs/live_mock/YYYY-MM-DD/
```

For code-level checks, run:

```bash
.venv/bin/pytest tests/test_live_execution.py -v
.venv/bin/pytest -v
```

The fake tests verify:

- Entry is skipped when price stays above `entry + bandwidth`.
- Entry is allowed when price returns into range during the wait window.
- Favorable price below strategy entry is allowed.
- Target and stop checks close the trade.
- Opposite exit order is cancelled after target/stop.
- Dated CSV audit rows are created.
- Kite order client blocks orders when live gates are closed.

## Parameter Locking

When Paper or Live is started:

1. All dashboard parameters are copied into a session config snapshot.
2. The snapshot is written to SQLite.
3. UI inputs become disabled/read-only.
4. Only monitoring controls remain active.
5. Kill Switch remains active.

No parameter editing should be allowed during an active Paper or Live session.

## Entry Bandwidth Rule

For a BUY signal from the original strategy:

```text
strategy_entry = signal.entry_price
risk          = strategy_entry - signal.stop_loss            # entry to setup low
entry_cap     = strategy_entry + max(entry_bandwidth_points,
                                     max_entry_slippage_risk_fraction * risk)
```

The entry cap is an adverse slippage cap only. A fixed point band is meaningless
across instruments of different price scales, so the allowance scales with the
trade's own risk; `entry_bandwidth_points` stays as a floor for tiny-risk setups.
Because the strategy stop and target are fixed price levels, capping the entry
this way keeps the realised R:R bounded versus the backtest (which fills at the
unattainable candle close).

If the market is below the strategy entry, that is favorable for a BUY and should not be rejected.

### Rule

```text
Allow BUY entry if current_executable_buy_price <= entry_cap
If current_executable_buy_price > entry_cap,
wait up to entry_wait_timeout_seconds for price to return into range.
Skip BUY entry only if timeout expires while price is still above the cap.
```

There is no lower-bound rejection.

### Example

```text
Strategy entry = 155
Stop loss      = 145   ->  risk = 10
Entry bandwidth = 1.5
Max slippage   = 0.25 * 10 = 2.5   ->  cap allowance = max(1.5, 2.5) = 2.5
Entry cap      = 157.5
```

| Current market buy price | Decision | Reason |
|---:|---|---|
| 152.00 | Buy allowed | Favorable price. |
| 155.00 | Buy allowed | At strategy entry. |
| 156.50 | Buy allowed | Within risk-relative band. |
| 157.50 | Buy allowed | At cap. |
| 157.55 | Wait up to 10 seconds | Above cap; enter only if it returns to 157.5 or lower. |
| 160.00 | Wait up to 10 seconds | Above cap; skip if timeout expires. |

If price returns into range during the wait window, entry is allowed immediately.
If price does not return into range within `10` seconds by default, the trade is skipped.
During the wait window, every incoming WebSocket tick must immediately re-evaluate the executable buy price. The watchdog interval only wakes the loop if no tick arrives.

### Executable Buy Price Source

Preferred source order:

1. Best ask from WebSocket full tick depth, if available.
2. LTP from WebSocket tick, if best ask is unavailable.
3. Last reconciled quote fallback only if fresh enough.

The entry gate should use the best available executable buy estimate.

### Limit Price Selection

After the price passes the gate:

```text
limit_price = round_down_to_tick(min(entry_cap, current_executable_buy_price + tick_buffer))
```

The goal is to buy as close as possible to the current favorable price without allowing the order to fill above the configured cap.

If tick buffer is `0`, the system places the limit exactly at the current executable price.
If tick buffer is one tick, the order has a slightly better chance of filling while still respecting the cap.

**Tick rounding (required, or Kite rejects "Invalid price").** Every priced order is snapped to the
instrument's tick size (captured into `LiveInstrument` from `kite.instruments()`): the BUY entry limit
rounds **down** (never above the cap), and the target limit and stop trigger round to the **nearest**
tick. Target/stop are rounded once in `_open_trade` so the resting orders, the tick monitor, and PnL
accounting all use the same broker-acceptable price. Market and force-exit orders carry no price and
need no rounding.

## Entry Flow

Entry is evaluated only after a completed candle closes.

1. Live candle closes.
2. Historical reconciliation may update closed candle values.
3. Daily-reset EMA is calculated from completed candles.
4. Original strategy receives the completed candle.
5. If strategy emits BUY signal, risk manager validates it.
6. Live engine checks entry bandwidth against current executable buy price.
7. If price is above cap, wait up to `entry_wait_timeout_seconds` for it to return into range.
8. During this wait, re-evaluate price immediately on every WebSocket tick; use the watchdog only when no tick arrives.
9. If price stays above cap until timeout, skip the trade and log the discard reason.
10. After a skipped trade, clear pending signal state and start looking for the next completed-candle signal.
11. If price is at or below cap during the wait window, place controlled BUY LIMIT order.
12. Poll order status at configured rate.
13. If filled, create open trade state.
14. Immediately place target and protective stop orders.

## Exit Flow

For the original strategy, target and stop loss are known at entry signal time.

After entry order is filled:

1. Store actual filled quantity and average fill price.
2. Store strategy entry, actual entry, stop loss, target, and risk.
3. Place target SELL LIMIT order at target price.
4. Place protective SELL SL or SL-M order at stop loss.
5. Monitor both order IDs continuously.
6. If target fills, cancel stop order and close trade record.
7. If stop fills, cancel target order and close trade record.
8. If force exit time arrives, cancel pending exit orders and exit open quantity.
9. If Kill Switch is pressed, cancel pending orders and exit open quantity immediately.

## Target Tracking

Target is tracked in two layers.

### Layer 1: Broker-Side Target Order

After entry fill, the system places a SELL LIMIT target order at the strategy target price.

This is important because the target can still be present at Kite even if the UI crashes.

### Layer 2: App-Side Monitor

The live runner also watches ticks and polls orders.

If LTP reaches or crosses target:

1. Check target order status.
2. If target order is open, continue monitoring.
3. If target order is missing, rejected, or cancelled unexpectedly, place or retry target exit.
4. Once filled, cancel stop order.
5. Persist closed trade state to SQLite.
6. Write the target-hit event and final trade row to the dated CSV audit log.
7. Clear open trade state and start looking for the next completed-candle signal.

The target check must run immediately on every WebSocket tick. Kite order polling is separate and remains configurable.

## Stop Loss Tracking

Stop loss is the setup low from the original strategy signal.

After entry fill:

1. Place SELL SL or SL-M protective order if supported for the selected instrument.
2. Store stop order ID.
3. Monitor stop order status at configured polling rate.
4. If LTP reaches or crosses stop and stop order is missing/rejected, place emergency exit.
5. Once stop fills, cancel target order.
6. Persist closed trade state to SQLite.
7. Write the stop-hit event and final trade row to the dated CSV audit log.
8. Clear open trade state and start looking for the next completed-candle signal.

The stop check must run immediately on every WebSocket tick. Kite order polling is separate and remains configurable.

## Live Candle Design

Live candles are hybrid:

1. Historical API bootstrap.
2. WebSocket tick aggregation.
3. Historical API reconciliation every 3 minutes.
4. SQLite checkpointing for crash resume.

### Session Start or Resume

At Paper or Live start:

1. Load frozen session config from UI.
2. Resolve instrument token.
3. Fetch same-day historical candles from Kite.
4. Calculate daily-reset EMA on completed historical candles.
5. Load previous session checkpoint from SQLite, if resuming.
6. Reconcile broker positions and orders.
7. Set `last_processed_candle_ts`.
8. Connect Kite WebSocket.
9. Start tick aggregation.

### WebSocket Candle Builder

For each incoming tick:

1. Convert tick timestamp to IST.
2. Determine candle bucket from selected interval.
3. If bucket is new, finalize previous candle.
4. Update current candle open, high, low, close.
5. Update current candle volume if volume is available.
6. Save heartbeat timestamp.

The strategy only receives finalized candles.

### Historical Reconciliation Every 3 Minutes

Every 180 seconds:

1. Fetch current-day historical candles from Kite for selected interval.
2. Replace completed local candles with Kite official candle values.
3. Keep current in-progress WebSocket candle unless Kite has closed that interval.
4. Recalculate daily-reset EMA from reconciled candles.
5. Update dashboard candles and metrics.
6. Do not re-fire already processed signals.

The checkpoint `last_processed_candle_ts` prevents duplicate signals.

## Crash Recovery

If the app or worker crashes:

1. Restart live worker.
2. Load latest active session snapshot from SQLite.
3. Fetch same-day historical candles first.
4. Rebuild daily-reset EMA.
5. Load open trade and order IDs from SQLite.
6. Query Kite for positions and order statuses.
7. Reconcile local state with broker state.
8. Resume WebSocket tick aggregation.
9. Continue only from candles after `last_processed_candle_ts`.

No old signal should be fired again during recovery.

## Kill Switch

Kill Switch must always be enabled during Paper or Live.

When clicked:

1. Mark session as stopping.
2. Disable new entries immediately.
3. Cancel pending entry order, if any.
4. Cancel pending target and stop orders, if any.
5. If position is open, place emergency exit order.
6. Poll exit order status at configured rate.
7. If exit does not fill within timeout and emergency market exit is enabled, place market exit.
8. Disconnect WebSocket.
9. Mark session stopped.
10. Unlock dashboard parameters.

## Data Persistence

SQLite should persist only enough state to recover safely. Detailed trade verification should go to dated CSV audit logs, not the database.

## Dated CSV Audit Logs

Create a date-based folder for every trading day:

```text
logs/live/YYYY-MM-DD/
```

Write append-only CSV files inside that folder:

```text
logs/live/YYYY-MM-DD/trade_audit_YYYY-MM-DD.csv
logs/live/YYYY-MM-DD/order_audit_YYYY-MM-DD.csv
logs/live/YYYY-MM-DD/candle_audit_YYYY-MM-DD.csv
logs/live/YYYY-MM-DD/failure_audit_YYYY-MM-DD.csv
```

These CSVs are for human verification. They should include every signal, skipped entry, order placement, fill, target hit, stop hit, force exit, kill switch event, and failure.

### Trade Audit CSV Columns

Minimum columns for `trade_audit_YYYY-MM-DD.csv`:

| Column | Meaning |
|---|---|
| `event_time` | When the event was logged. |
| `session_id` | Paper/live session ID. |
| `mode` | Paper or Live. |
| `event_type` | `SIGNAL`, `ENTRY_WAIT`, `ENTRY_SKIPPED`, `ENTRY_PLACED`, `ENTRY_FILLED`, `TARGET_HIT`, `STOP_HIT`, `FORCE_EXIT`, `KILL_EXIT`, `TRADE_CLOSED`. |
| `reason` | Human-readable decision reason. |
| `failure_reason` | Error/rejection/timeout reason, if any. |
| `symbol` | Trading symbol/ticker. |
| `instrument_token` | Kite instrument token. |
| `strategy_key` | Strategy used. |
| `timeframe` | Candle interval. |
| `candle_time` | Completed candle timestamp used for decision. |
| `open` | Candle open. |
| `high` | Candle high. |
| `low` | Candle low. |
| `close` | Candle close. |
| `fast_ema` | Fast EMA value on decision candle. |
| `slow_ema` | Slow EMA value on decision candle. |
| `pullback_high` | Pullback high used by strategy, if available. |
| `setup_low` | Setup low / stop-loss reference. |
| `strategy_entry` | Entry from signal candle close. |
| `entry_bandwidth` | Dashboard configured bandwidth. |
| `entry_cap` | `strategy_entry + entry_bandwidth`. |
| `live_buy_price` | Best ask/LTP used for entry decision. |
| `actual_entry_price` | Average fill price after entry fill. |
| `stop_loss` | Stop-loss price. |
| `target_price` | Target price. |
| `ltp` | Latest tick price at event time. |
| `quantity` | Intended or filled quantity. |
| `filled_quantity` | Filled quantity, if any. |
| `entry_order_id` | Kite/paper entry order ID. |
| `target_order_id` | Kite/paper target order ID. |
| `stop_order_id` | Kite/paper stop order ID. |
| `exit_order_id` | Exit order ID for force/kill/emergency exits. |
| `exit_price` | Actual exit price, if closed. |
| `exit_reason` | `TARGET`, `STOP_LOSS`, `FORCE_EXIT`, `KILL_SWITCH`, etc. |
| `pnl` | Realized P&L, if closed. |
| `price_check_interval_ms` | Configured no-new-tick watchdog interval. |
| `order_checks_per_second` | Configured order polling rate. |
| `historical_reconcile_ts` | Last historical reconciliation time. |

### Order Audit CSV Columns

Minimum columns for `order_audit_YYYY-MM-DD.csv`:

| Column | Meaning |
|---|---|
| `event_time` | Log time. |
| `order_role` | `ENTRY`, `TARGET`, `STOP`, `FORCE_EXIT`, `KILL_EXIT`. |
| `order_id` | Kite/paper order ID. |
| `status` | Order status. |
| `side` | BUY or SELL. |
| `order_type` | LIMIT, MARKET, SL, SL-M. |
| `limit_price` | Limit price. |
| `trigger_price` | Trigger price, if stop order. |
| `quantity` | Order quantity. |
| `filled_quantity` | Filled quantity. |
| `average_price` | Average fill price. |
| `reason` | Why order was placed/modified/cancelled. |
| `failure_reason` | Broker rejection or failure. |

### Candle Audit CSV Columns

Minimum columns for `candle_audit_YYYY-MM-DD.csv`:

| Column | Meaning |
|---|---|
| `event_time` | Log time. |
| `candle_time` | Candle timestamp. |
| `source` | `WEBSOCKET`, `HISTORICAL_RECONCILE`, `FINAL`. |
| `open` | Candle open. |
| `high` | Candle high. |
| `low` | Candle low. |
| `close` | Candle close. |
| `volume` | Candle volume. |
| `fast_ema` | Fast EMA after update. |
| `slow_ema` | Slow EMA after update. |
| `drift_open` | Difference from prior local candle, if reconciled. |
| `drift_high` | Difference from prior local candle, if reconciled. |
| `drift_low` | Difference from prior local candle, if reconciled. |
| `drift_close` | Difference from prior local candle, if reconciled. |

### Failure Audit CSV Columns

Minimum columns for `failure_audit_YYYY-MM-DD.csv`:

| Column | Meaning |
|---|---|
| `event_time` | Log time. |
| `component` | `WEBSOCKET`, `HISTORICAL_API`, `ORDER_MANAGER`, `STRATEGY`, `RISK`, `CSV_LOGGER`. |
| `severity` | `INFO`, `WARNING`, `ERROR`, `CRITICAL`. |
| `reason` | What failed. |
| `exception_type` | Exception class, if any. |
| `message` | Full error message. |
| `recovery_action` | Retry, skip, reconnect, kill switch, manual check, etc. |

CSV logging must be non-blocking for the trading loop. If direct file writes risk slowing WebSocket tick handling, use an in-memory queue and a separate CSV writer thread/process. If CSV writing fails, log to `failure_audit` and standard logs without blocking order safety logic.

### Suggested Tables

| Table | Purpose |
|---|---|
| `live_sessions` | Session config snapshot, mode, status, heartbeat, start/stop timestamps. |
| `live_trades` | Open/closed trade state, strategy entry, actual entry, stop, target, P&L. |
| `live_orders` | Kite order IDs, order type, side, status, filled quantity, average price. |
| `live_candles` | Reconciled candle state for the current session. |
| `live_events` | Append-only audit log of decisions and broker events. |

### Important Checkpoints

- `session_id`
- `mode`
- `strategy_key`
- `instrument_token`
- `symbol`
- `timeframe`
- `last_processed_candle_ts`
- `last_reconcile_ts`
- `last_tick_ts`
- `open_trade_id`
- `entry_order_id`
- `target_order_id`
- `stop_order_id`
- `kill_switch_state`

## Mermaid Diagrams

### High-Level Architecture

```mermaid
flowchart TD
    UI[Streamlit Control Panel] --> Snapshot[Freeze Config Snapshot]
    Snapshot --> DB[(SQLite State)]
    UI --> Start[Start Paper or Live]
    Start --> Worker[Long Running Trading Worker]
    Worker --> Caffeinate[caffeinate on macOS]
    Worker --> KiteHist[Kite Historical API]
    Worker --> KiteWS[Kite WebSocket]
    Worker --> FastLoop[Event-driven Tick Monitor]
    Worker --> Broker[Kite Orders or Paper Broker]
    Worker --> CSV[Dated CSV Audit Logs]
    KiteHist --> Candles[Reconciled Candle Store]
    KiteWS --> Candles
    KiteWS --> FastLoop
    Candles --> Strategy[Original EMA Pullback Strategy]
    Strategy --> Orders[Order Manager]
    FastLoop --> Orders
    Orders --> Broker
    Orders --> DB
    Orders --> CSV
    Candles --> CSV
    Worker --> UIStatus[Status, Heartbeat, Logs]
    UIStatus --> UI
    UI --> Kill[Kill Switch]
    Kill --> Worker
```

### Session Start and Resume

```mermaid
flowchart TD
    A[User clicks Start] --> B[Freeze dashboard parameters]
    B --> C[Save session snapshot to SQLite]
    C --> D[Resolve instrument token]
    D --> E[Fetch same-day historical candles]
    E --> F[Calculate daily-reset EMA]
    F --> G{Existing active session?}
    G -- Yes --> H[Load checkpoints and open orders]
    H --> I[Reconcile with Kite positions and orders]
    G -- No --> J[Create fresh session state]
    I --> K[Set last processed candle timestamp]
    J --> K
    K --> L[Connect WebSocket]
    L --> M[Start live candle builder]
    M --> N[Start order monitor]
```

### Live Candle Formation and Reconciliation

```mermaid
flowchart TD
    Tick[WebSocket tick] --> Bucket[Map tick to interval bucket]
    Bucket --> Same{Same candle bucket?}
    Same -- Yes --> Update[Update OHLC and volume]
    Same -- No --> Finalize[Finalize previous candle]
    Finalize --> StrategyReady[Send completed candle to strategy path]
    Finalize --> New[Start new candle bucket]
    New --> Update
    Timer[Every 3 minutes] --> Hist[Fetch same-day historical candles]
    Hist --> Replace[Replace completed candles with Kite official values]
    Replace --> ReEMA[Recalculate daily-reset EMA]
    ReEMA --> Checkpoint[Update SQLite checkpoint]
    StrategyReady --> Checkpoint
```

### Entry Decision for Original Strategy

```mermaid
flowchart TD
    Candle[Completed reconciled candle] --> Strategy[Original EMA Pullback Strategy]
    Strategy --> Signal{BUY signal?}
    Signal -- No --> Wait[Wait for next candle]
    Signal -- Yes --> Risk[Risk manager validation]
    Risk --> RiskOK{Risk valid?}
    RiskOK -- No --> Reject[Reject signal and log reason]
    RiskOK -- Yes --> Quote[Read best ask or LTP]
    Quote --> Cap[entry cap = signal entry + bandwidth]
    Cap --> Gate{Quote <= entry cap?}
    Gate -- No --> WaitBand[Wait up to 10 seconds]
    WaitBand --> Requote[Recheck best ask or LTP on every tick]
    Requote --> Returned{Quote <= entry cap?}
    Returned -- No --> WaitExpired{Wait timeout expired?}
    WaitExpired -- No --> Requote
    WaitExpired -- Yes --> Skip[Skip trade and write CSV reason]
    Returned -- Yes --> Limit
    Gate -- Yes --> Limit[Place BUY LIMIT near quote but not above cap]
    Limit --> Poll[Poll order status at configured rate]
    Poll --> Filled{Filled?}
    Filled -- No --> Pending{Entry order timeout?}
    Pending -- No --> Poll
    Pending -- Yes --> Cancel[Cancel entry and log timeout]
    Filled -- Yes --> Open[Create open trade]
    Open --> Bracket[Place target and stop orders]
    Bracket --> Audit[Write trade/order CSV rows]
```

### Target and Stop Tracking

```mermaid
flowchart TD
    Open[Entry filled] --> Target[Place SELL LIMIT target]
    Open --> Stop[Place SELL SL or SL-M stop]
    Target --> Monitor[Monitor every tick and poll orders]
    Stop --> Monitor
    Monitor --> TargetFilled{Target filled?}
    Monitor --> StopFilled{Stop filled?}
    TargetFilled -- Yes --> CancelStop[Cancel stop order]
    CancelStop --> CloseWin[Close trade as target exit]
    CloseWin --> AuditWin[Write target-hit CSV row]
    StopFilled -- Yes --> CancelTarget[Cancel target order]
    CancelTarget --> CloseLoss[Close trade as stop exit]
    CloseLoss --> AuditLoss[Write stop-hit CSV row]
    TargetFilled -- No --> Force{Force exit or kill switch?}
    StopFilled -- No --> Force
    Force -- No --> Monitor
    Force -- Yes --> Emergency[Cancel pending orders and exit open quantity]
    Emergency --> CloseForced[Close trade as forced exit]
    CloseForced --> AuditForced[Write forced-exit CSV row]
```

### Kill Switch

```mermaid
flowchart TD
    Kill[Kill Switch clicked] --> StopEntries[Disable new entries]
    StopEntries --> CancelEntry[Cancel pending entry]
    CancelEntry --> CancelExits[Cancel target and stop orders]
    CancelExits --> Position{Open position?}
    Position -- No --> Disconnect[Disconnect WebSocket]
    Position -- Yes --> Exit[Place emergency exit]
    Exit --> PollExit[Poll exit status]
    PollExit --> ExitFilled{Exit filled?}
    ExitFilled -- No --> Timeout{Exit timeout?}
    Timeout -- No --> PollExit
    Timeout -- Yes --> Market[Emergency market exit if enabled]
    Market --> Disconnect
    ExitFilled -- Yes --> Disconnect
    Disconnect --> Stopped[Mark session stopped and unlock parameters]
```

## Implementation Phases

### Phase 1: UI and Config Snapshot

- Add Backtest, Paper, Live mode selector.
- Share left-panel parameters across modes.
- Add Paper/Live execution controls.
- Freeze parameters after Start.
- Add Kill Switch.
- Persist session config snapshot to SQLite.

### Phase 2: Live Candle Engine

- Build WebSocket tick aggregator.
- Bootstrap with same-day historical API.
- Reconcile historical candles every 3 minutes.
- Maintain daily-reset EMA.
- Persist `last_processed_candle_ts`.

### Phase 3: Paper Trading Worker

- Run original strategy from live candles.
- Simulate entry bandwidth rule.
- Simulate target and stop orders.
- Validate dashboard and logs.

### Phase 4: Live Order Manager

- Place controlled entry BUY LIMIT orders.
- Poll order status at configured rate.
- Place target and stop orders after entry fill.
- Cancel opposite order when one exit fills.
- Handle partial fills.
- Handle force exit and kill switch.

### Phase 5: Crash Recovery

- Resume active session from SQLite.
- Reconcile Kite positions and orders.
- Rebuild same-day candles from historical API.
- Continue WebSocket processing without duplicate signals.

## Acceptance Criteria

- Starting Paper or Live freezes all parameters.
- Kill Switch remains active at all times.
- Dashboard Paper/Live parameters are wired into the frozen config snapshot, runner, order manager, and CSV audit rows.
- Entry price gate reacts immediately on every WebSocket tick during the 10-second wait window.
- Entry waits up to 10 seconds if executable buy price is above `entry + bandwidth`.
- Entry is skipped only if price is still above `entry + bandwidth` after the wait timeout.
- Entry is allowed if executable buy price is below strategy entry.
- Target and stop checks react immediately on every WebSocket tick while a trade is open.
- After a trade is skipped, target hit, stop hit, force exit, or kill switch close, the runner clears active trade/signal state and starts looking for the next completed-candle signal.
- No duplicate signal after historical reconciliation.
- Same-day historical API runs at startup and every 3 minutes.
- Crash resume begins from historical candles, then WebSocket continues.
- Target and stop order IDs are persisted.
- Opposite exit order is cancelled after target or stop fills.
- Detailed verification logs are written to dated CSV files under `logs/live/YYYY-MM-DD/`.
- CSV audit rows include event time, reason, failure reason, ticker, candle OHLC, fast EMA, slow EMA, entry, bandwidth, live buy price, stop loss, target, order IDs, exit reason, and P&L where applicable.
