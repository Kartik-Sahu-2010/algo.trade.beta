# Live / Paper Execution — Timing & Retry Knobs

This explains the six timing knobs that govern **how the live/paper worker watches
the price and chases an order once it is placed**. They all live on
`LiveExecutionConfig` (`config/settings.py`) and **every one ships with a default**,
so the worker runs safely even if nothing is configured.

Running example used throughout: you are **long the NIFTY 24100 CE**, target
**168.55**, stop trigger **119.20**, stop sell-limit **119.10**.

There are two separate jobs:

- **(A) Watching the price** — deciding *when* to exit → knobs #1 and #6.
- **(B) Managing the order** — once an order is placed, *how persistently* it is
  chased → knobs #2, #3, #4, #5.

---

## Defaults at a glance

| # | Knob | Default | One-line role |
|---|------|---------|---------------|
| 1 | `price_check_interval_ms` | **75 ms** | how often the tick monitor looks for a level-crossing tick |
| 2 | `order_checks_per_second` | **2.0** (→ every 0.5 s) | order-status poll rate after an order is placed |
| 3 | `exit_timeout_seconds` | **2.0 s** | how long to wait for one exit order to reach a final state |
| 4 | `exit_retry_delay_seconds` | **0.25 s** | pause between exit retry attempts |
| 5 | `force_exit_max_attempts` | **3** | bounded retries for the 15:15 market square-off |
| 6 | `max_tick_age_seconds` | **2.0 s** | ignore quotes older than this (stale-feed guard) |
| 7 | `stop_limit_retries_before_market` | **2** | unfilled software stop-limit retries before escalating to a MARKET sell |

> These are **not** editable from the Live sidebar (they were removed from the
> panel to declutter it), but they **are persisted**: every Live/Paper session
> writes them into its `config.json` `execution` block (sourced from
> `LiveExecutionConfig` defaults), so a session reloads exactly what it ran with.
> They can be overridden via `LIVE_*` environment variables or by editing that
> `config.json`.

---

## 1. `price_check_interval_ms = 75 ms` — *watching the price*

**What:** how often the worker looks at the latest quote to see if price has
touched your target or stop.
**Analogy:** glancing at the screen **~13 times a second**.
**Example:** price slides toward your stop; the worker peeks every ~75 ms and the
instant it sees `LTP ≤ 119.20` it reacts (within ~75 ms). Smaller = faster
reaction, more CPU; larger = slower reaction.

## 2. `order_checks_per_second = 2.0` (→ every 0.5 s) — *managing the order*

**What:** after a sell order is **placed**, how often it asks Kite "is it filled
yet?" (`poll_interval = 1 / rate`).
**Analogy:** you handed the order to your broker and **phone them every half-second**.
**Example:** you placed the stop SELL at 119.10; the worker checks its status at
0.5 s, 1.0 s, 1.5 s, … looking for COMPLETE / REJECTED.

## 3. `exit_timeout_seconds = 2.0 s` — *how long to wait on one order*

**What:** total time to wait for **one** exit order to reach a final state
(filled / rejected / cancelled) before declaring that attempt a failure.
**Analogy:** "I'll keep phoning for **2 seconds**; no answer → treat this order as a dud."
**Example:** placed the stop sell; it polls every 0.5 s (knob #2) for up to 2 s
(~4 checks). Still not filled at 2 s → this attempt **failed** → retry.

## 4. `exit_retry_delay_seconds = 0.25 s` — *pause before trying again*

**What:** after a failed exit attempt, how long to wait before placing the next one.
**Analogy:** the line was busy — **wait a quarter-second, then redial.**
**Example:** the 3 s wait expired with no fill → pause 0.25 s → place the exit again
(idempotently, so no duplicate sell). Stops it from spamming Kite back-to-back.

## 5. `force_exit_max_attempts = 3` — *the 15:15 square-off limit*

**What:** at the 15:15 force-exit, how many times to try the **market** sell before
escalating to a human.
**Analogy:** "Closing time — sell at market; I'll try **3 times**, else sound the alarm."
**Example:** 15:15 arrives with the position open → MARKET sell. If it rejects, try
again (2nd), then (3rd). After the 3rd failure → status `ERROR`, halt, CRITICAL
alert: *"manual square-off required."*
**Note:** this is the **only** capped loop. Target/stop retries *before* 15:15 are
**uncapped** — they keep retrying until filled or the cutoff arrives.

## 6. `max_tick_age_seconds = 2.0 s` — *don't trust stale prices*

**What:** if the newest quote is older than this, ignore it for any decision
(entry or exit) until a fresh one arrives.
**Analogy:** "If this price is **more than 2 seconds old**, don't act on a frozen screen."
**Example:** the WebSocket hiccups and the last tick is 3 s old → the worker will
**not** trigger an entry/exit off it; it waits for a fresh tick. Protects against
acting on a price that has already moved.

## 7. `stop_limit_retries_before_market = 2` — *don't get stuck on an unfillable stop*

**What:** a software stop first rests a tight SELL LIMIT at `stop + buffer`. That
fixed limit **cannot fill in a fast gap-down** (the bid is below it), and every
retry re-places the *same* price. After this many unfilled retries the stop
**escalates to a protected MARKET sell** so the position actually exits near the
real price instead of resting until the 15:15 force-exit.
**Analogy:** "Try the nice price twice; if no one's buying there, just **sell at market.**"
**Example (stop 119, buffer −0.05 → trigger 119.05, sell-limit 118.95; price crashes to 115):**
```
t=0      stop triggers → SELL LIMIT 118.95 (attempt 1) → bid 115 < 118.95 → no fill (2s) → count=1
t≈2.25   SELL LIMIT 118.95 (attempt 2)               → no fill (2s) → count=2
t≈4.5    count ≥ 2 → MARKET sell → fills ≈115  ✅ exit guaranteed
```
A *normal* stop (price hovering at 119) fills on the first tight limit — no change.
`0` = go straight to market on the first stop hit.

> Only the software **stop** escalates this way. The **target** rests a broker
> limit and already falls back to MARKET, so it is not part of this loop.

---

## How they work together — stop hits, fill is slow

```
price falls → worker glances every 75 ms (#1) → sees LTP 119.20 ≤ trigger
   (acted on only because the tick is < 2 s old — #6)
→ cancel the resting target, place stop SELL 119.10
→ poll Kite every 0.5 s (#2) for up to 2 s (#3) … still not filled → attempt failed
→ wait 0.25 s (#4) → place again (idempotent — no duplicate sell)
→ after 2 unfilled limit retries (#7) → escalate to MARKET sell (fills ≈115)
→ otherwise repeat until filled  (UNCAPPED before 15:15)
→ if it is already 15:15: MARKET sell, max 3 tries (#5), else CRITICAL alarm
```

- **#1 + #6** decide *when* to fire.
- **#2 + #3 + #4 + #5 + #7** govern *how persistently* the order is chased, and
  when a stuck stop-limit flips to a guaranteed market exit.

See also: `src/engine/live_execution.py`
(`monitor_trade_until_exit`, `_wait_for_terminal_order`, `_resolve_exit_order`,
`_force_exit_trade`) and the exit-safety controls in
[live-mode-execution-plan.md](live-mode-execution-plan.md).
