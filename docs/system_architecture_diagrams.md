# AlgoTrade Beta — Full System Architecture Diagrams

Six diagrams, each zooming in on one layer. Read top to bottom.

---

## Diagram 1 — Master System Overview

All major blocks and how they connect. Every arrow is a real call or data dependency in the code.

```mermaid
flowchart TD
    USER["👤 User / Operator"]

    subgraph UI["🖥️  Streamlit UI  (src/ui/)"]
        BT_PAGE["Backtest Page"]
        LIVE_PAGE["Live Monitor Page"]
        SREG_SYNC["strategy_registry_sync\n(enable/disable strategies)"]
    end

    subgraph CFG["⚙️  Config Layer  (config/settings.py)"]
        STRAT_CFG["StrategyConfig\n· EMA lengths\n· Risk:Reward\n· Session times (wait, force-exit)\n· Symbol, exchange, timeframe\n· Max trades / Max daily loss"]
        LIVE_CFG["LiveExecutionConfig\n· entry_bandwidth_points\n· software_stop_buffer_points\n· place_target_order flag\n· place_gtt_stop_backup flag\n· software_exit_only flag\n· force_exit_hour/minute\n· market_protection_percent"]
        KITE_CFG["KiteSettings\n· api_key\n· api_secret\n· access_token  (env vars only)"]
        APP_CFG["AppSettings\n· enable_live_trading gate\n· log_level"]
    end

    subgraph REG["📋  Strategy Registry  (src/strategies/registry.py)"]
        REGISTRY[("_REGISTRY dict\nkey → StrategyDefinition\n\n'daily_reset_ema_pullback'\n'daily_reset_ema_pullback_close_exit'\n'strategy_xyz'  ← add here\n...")]
        CREATE_FN["create_strategy(key, config)\n→ instantiates the class"]
    end

    subgraph STRAT["📊  Strategy Layer  (src/strategies/)"]
        BASE["BaseStrategy  (interface)\n· on_candle(candles, idx, qty) → Signal or None\n· reset()"]
        EMA_PB["DailyResetEMAPullbackStrategy\n(concrete)"]
        EMA_CE["DailyResetEMAPullbackCloseExitStrategy\n(concrete)"]
        XYZ["StrategyXYZ  (your future strategy)\n(concrete)"]
        BASE --> EMA_PB & EMA_CE & XYZ
    end

    subgraph IND["📐  Indicators  (src/indicators/)"]
        EMA_CALC["daily_reset_ema.py\ncalculate_daily_reset_ema()\n· alpha = 2/(length+1)\n· first candle of day: ema = close\n· subsequent: ema = α·close + (1-α)·prev"]
    end

    subgraph DATA["📈  Data Layer  (src/data/)"]
        MDP["MarketDataProvider  (interface)\n· get_historical_candles()\n· get_instrument_token()\n· get_live_tick()"]
        CSV_DP["CsvDataProvider\n· reads local CSV files\n· used in backtest"]
        KITE_DP["KiteDataProvider\n· calls Kite Historical API\n· 1min/3min/5min/.../day intervals\n· no 30s or 45s support"]
        WS["KiteWebSocket\n· live tick stream\n· used for chart display only\n· NOT routed into strategy execution"]
        MDP --> CSV_DP & KITE_DP
    end

    subgraph RISK["🛡️  Risk Manager  (src/engine/risk_manager.py)"]
        RISK_MGR["RiskManager\n· validate_signal(signal, date)\n· max_trades_per_day gate\n· max_daily_loss gate\n· record_trade_pnl()\n· reset_daily()"]
    end

    subgraph BT["🔄  Backtest Engine  (src/engine/backtest_engine.py)"]
        BT_ENGINE["BacktestEngine\n· loops candles[0..N]\n· calls strategy.on_candle()\n· passes signal to broker\n· enforces force-exit at configured time\n· never imports Kite"]
        BT_BROKER["BacktestBroker\n· simulates fills (no real orders)\n· CONSERVATIVE: stop wins same-candle\n· OPTIMISTIC: target wins same-candle\n· INTRABAR_UNKNOWN: marks AMBIGUOUS"]
        METRICS["Metrics / Portfolio\n· equity curve\n· drawdown\n· Sharpe, SQN\n· win rate, profit factor"]
    end

    subgraph LIVE_ENG["⚡  Live Execution  (src/engine/)"]
        LSR["LiveStrategyRunner\n· process_snapshot(candles, reconcile_time)\n· calls strategy.on_candle()\n· passes signal to executor if warmed up"]
        EXECUTOR["LiveSignalExecutor\n· execute_signal(signal)\n· entire order lifecycle lives here\n· strategy has NO visibility into this"]
        MONITOR["Software Monitor Thread\n· polls ticks every 100ms\n· checks ltp vs stop_trigger and target\n· fires exit when level hit"]
    end

    subgraph BROKER["🏦  Broker Layer  (src/brokers/)"]
        BROKER_IF["Broker  (interface)\n· place_order()\n· exit_order()\n· get_open_trades()\n· get_all_trades()"]
        BT_BRK["BacktestBroker\n(backtest only)"]
        PAPER_BRK["PaperBroker\n(paper mode)"]
        KITE_BRK["KiteBroker\n(live mode)\n· _assert_live_allowed() gate\n· ENABLE_LIVE_TRADING env var\n· config.mode == LIVE"]
        BROKER_IF --> BT_BRK & PAPER_BRK & KITE_BRK
    end

    subgraph KITE_API["🌐  Kite Connect API  (external)"]
        K_HIST["Historical API\n1min/3min/5min/15min/30min/1hr/day"]
        K_ORDERS["Order Book\n· entry LIMIT order\n· stop LIMIT order\n· target LIMIT order\n· MARKET / force-exit order"]
        K_GTT["GTT (Good Till Triggered)\nKite → Orders → GTT section\n(NOT in order book)\n· backup stop-loss safety net\n· deleted before software stop fires"]
        K_WS["WebSocket\n· tick-by-tick live prices\n· used by monitor thread"]
    end

    subgraph AUDIT["📁  Session Persistence  (data/live_sessions/DATE/SESSION_ID/)"]
        CONFIG_J["config.json\n· frozen at session start\n· strategy_key, all flags"]
        STATUS_J["status.json\n· heartbeat_at\n· last_signal_at\n· last_trade_id"]
        ORDER_J["order_state.json\n· per-trade: entry, stop, target, GTT IDs\n· deleted flag for GTT"]
        AUDIT_CSV["order_audit_DATE.csv\n· every order event with timestamps\n· trade_audit, failure_audit"]
        WORKER_LOG["worker.log\n· DEBUG-level operational log"]
    end

    subgraph WORKER["🔧  Worker Process  (scripts/run_live_session.py)"]
        WORKER_PROC["run_live_session.py  (separate OS process)\n· started by UI via subprocess\n· reads config.json\n· reconciles Kite Historical candles every minute\n· passes closed candles to LiveStrategyRunner\n· WebSocket candles used for chart only"]
    end

    %% User interactions
    USER -->|"selects strategy from dropdown\n(backtest or live)"| UI
    USER -->|"sets config knobs\n(EMA, RR, stop buffer, flags)"| UI

    %% UI → Config
    BT_PAGE -->|"builds StrategyConfig\nfrom sidebar values"| STRAT_CFG
    LIVE_PAGE -->|"builds StrategyConfig +\nLiveExecutionConfig\nfrom sidebar values"| STRAT_CFG & LIVE_CFG

    %% UI → Registry
    BT_PAGE & LIVE_PAGE -->|"reads strategy dropdown list"| REGISTRY
    SREG_SYNC -->|"enable/disable strategies\nin _REGISTRY"| REGISTRY

    %% Registry → Strategy
    REGISTRY --> CREATE_FN
    CREATE_FN -->|"instantiates"| EMA_PB & EMA_CE & XYZ

    %% Strategy uses indicators
    EMA_PB & EMA_CE & XYZ -->|"reads pre-computed\nema20, ema50 columns"| EMA_CALC

    %% Backtest path
    BT_PAGE -->|"Run clicked"| BT_ENGINE
    BT_ENGINE -->|"create_strategy(key, cfg)"| CREATE_FN
    BT_ENGINE -->|"get_historical_candles()"| CSV_DP & KITE_DP
    BT_ENGINE -->|"strategy.on_candle(candles, idx)"| EMA_PB & EMA_CE & XYZ
    BT_ENGINE -->|"validate_signal()"| RISK_MGR
    BT_ENGINE -->|"place_order(signal)"| BT_BRK
    BT_BRK -->|"fill simulation"| METRICS
    METRICS -->|"equity curve, stats"| BT_PAGE

    %% Live path
    LIVE_PAGE -->|"Start Worker button\nwrites config.json"| CONFIG_J
    CONFIG_J -->|"read at startup"| WORKER_PROC
    WORKER_PROC -->|"get_historical_candles()\nevery minute"| KITE_DP
    KITE_DP -->|"calls"| K_HIST
    WORKER_PROC -->|"WebSocket ticks"| WS
    WS -->|"tick stream"| K_WS
    WORKER_PROC -->|"closed candles"| LSR
    LSR -->|"strategy.on_candle()"| EMA_PB & EMA_CE & XYZ
    LSR -->|"validate_signal()"| RISK_MGR
    LSR -->|"execute_signal(signal)"| EXECUTOR
    EXECUTOR -->|"place_order()"| KITE_BRK
    KITE_BRK -->|"Kite API calls"| K_ORDERS & K_GTT
    MONITOR -->|"polls ticks from"| K_WS
    MONITOR -->|"exit when level hit\nplace_order(exit)"| KITE_BRK
    EXECUTOR -->|"starts"| MONITOR

    %% Persistence
    EXECUTOR -->|"writes"| ORDER_J & AUDIT_CSV
    WORKER_PROC -->|"writes"| STATUS_J & WORKER_LOG

    %% Paper path note
    PAPER_BRK -. "same flow as live\nbut no real Kite calls" .-> K_ORDERS
```

---

## Diagram 2 — Strategy Layer Detail

How strategies are registered, discovered, and instantiated. What happens when you add Strategy XYZ.

```mermaid
flowchart TD
    subgraph FILES["src/strategies/ files on disk"]
        F1["daily_reset_ema_pullback.py"]
        F2["daily_reset_ema_pullback_close_exit.py"]
        F3["strategy_xyz.py  ← you create this"]
        FBASE["base.py  (BaseStrategy abstract class)"]
        FREG["registry.py  (StrategyDefinition + _REGISTRY dict)"]
    end

    subgraph BASE_IF["BaseStrategy Interface (abstract)"]
        OCANDLE["on_candle(candles: DataFrame, current_idx: int, position_size: int)\n→ Optional[Signal]\n\nMUST ONLY access candles.iloc[0..current_idx]\nNO lookahead bias allowed\nNO broker imports\nNO order logic"]
        RESET["reset()\n→ called at start of each new trading day"]
    end

    subgraph STRAT1["DailyResetEMAPullbackStrategy"]
        S1_STATE["Internal State Machine\n· IDLE\n· READY_FOR_PULLBACK\n· SETUP_ACTIVE"]
        S1_LOGIC["Entry Logic\n1. ema20 > ema50  (uptrend)\n2. candle fully above ema20  (clean)\n3. pullback: low < ema20, low > ema50\n4. close > pullback_high  (breakout)\n→ emit Signal"]
        S1_EXIT["Exit Resets\n· new day\n· ema20 ≤ ema50\n· low ≤ ema50\n· outside trade window\n(does NOT exit open trade on crossover)"]
        S1_STATE --> S1_LOGIC --> S1_EXIT
    end

    subgraph STRAT2["DailyResetEMAPullbackCloseExitStrategy"]
        S2_DIFF["Same entry logic as above PLUS:\n· close < ema50 → TREND_INVALID exit\n· exits OPEN trades on bearish crossover\n· no fixed stop-loss fill\n  (uses close-below-EMA50 as exit)"]
    end

    subgraph STRATXYZ["StrategyXYZ  (your new strategy)"]
        XYZ_IMPL["You implement:\n· on_candle() → Signal or None\n· reset()\n\nYou do NOT implement:\n· order placement\n· GTT\n· stop monitoring\n· retry logic\n· audit logging"]
    end

    subgraph SIGNAL_OBJ["Signal object returned by any strategy"]
        SIG["Signal(\n  symbol: str,\n  timestamp: datetime,\n  side: Side.BUY,\n  signal_type: SignalType.ENTRY,\n  entry_price: float,    ← close of signal candle\n  stop_loss: float,      ← setup_low\n  target: float,         ← entry + risk × RR\n)\n\nstrategy.risk = entry_price - stop_loss"]
    end

    subgraph REGISTRY_DETAIL["_REGISTRY  dict  (in-memory)"]
        RD["key: str  →  StrategyDefinition(\n  key='daily_reset_ema_pullback',\n  name='Daily Reset EMA Pullback',\n  factory=DailyResetEMAPullbackStrategy,\n  details=StrategyDetails(summary, entry_rules, states...)\n)"]
        RD2["key: str  →  StrategyDefinition(\n  key='daily_reset_ema_pullback_close_exit',\n  name='Daily Reset EMA Pullback - Close Exit',\n  factory=DailyResetEMAPullbackCloseExitStrategy,\n  ...\n)"]
        RD3["key: str  →  StrategyDefinition(\n  key='strategy_xyz',\n  name='Strategy XYZ',\n  factory=XYZStrategy,\n  ...\n)  ← one register_strategy() call adds this"]
    end

    subgraph FACTORY["create_strategy(key, config)"]
        CF["1. _REGISTRY[key]  → StrategyDefinition\n2. definition.factory(config)  → strategy instance\n3. returns BaseStrategy object\n\nThis is the ONLY place\nconcrete classes are instantiated.\nEverything else sees BaseStrategy only."]
    end

    subgraph DROPDOWN["UI Dropdown (both backtest + live sidebars)"]
        DD["strategy_keys() → ['daily_reset_ema_pullback',\n                      'daily_reset_ema_pullback_close_exit',\n                      'strategy_xyz']\n\nAdding to registry → instantly appears in both dropdowns.\nNo UI code change needed."]
    end

    FBASE --> BASE_IF
    F1 --> STRAT1
    F2 --> STRAT2
    F3 --> STRATXYZ
    FREG --> REGISTRY_DETAIL

    STRAT1 & STRAT2 & STRATXYZ -->|"subclass"| BASE_IF
    STRAT1 & STRAT2 & STRATXYZ -->|"return"| SIGNAL_OBJ

    REGISTRY_DETAIL --> FACTORY
    FACTORY -->|"called by BacktestEngine\nand LiveStrategyRunner"| BASE_IF

    REGISTRY_DETAIL -->|"keys listed"| DROPDOWN
```

---

## Diagram 3 — Backtest Execution Flow

Every step from clicking Run to seeing results in the UI.

```mermaid
flowchart TD
    subgraph BT_UI["Backtest Sidebar (src/ui/backtest/)"]
        BT_STRAT["Strategy dropdown\nbt_strategy_key = 'daily_reset_ema_pullback'"]
        BT_EMA["EMA fast=20  slow=50"]
        BT_RR["Risk:Reward = 4.0"]
        BT_SESSION["Session: wait_min=50\nforce_exit=15:10"]
        BT_DATES["Date range filter\nfrom_date / to_date"]
        BT_FILL["Fill Policy\nCONSERVATIVE / OPTIMISTIC / INTRABAR_UNKNOWN"]
        BT_QTY["Quantity, Max Trades\nMax Daily Loss"]
        BT_RUN["▶ Run Backtest button"]
    end

    subgraph BT_RUNNER["runner.py"]
        RUNNER["1. get_strategy_definition(key) → validate key exists\n2. build StrategyConfig from sidebar values\n3. build BacktestEngine(strategy, broker, risk_mgr)\n4. engine.run(candles_df)"]
    end

    subgraph DATA_LOAD["Data Loading"]
        CSV_OR_KITE["CsvDataProvider or KiteDataProvider\n→ load full OHLCV DataFrame"]
        EMA_PRE["Pre-compute EMA columns\ncalculate_daily_reset_ema(df, fast_len)\ncalculate_daily_reset_ema(df, slow_len)\n→ adds ema20, ema50 columns to df\n(no lookahead: loop is sequential)"]
        DATE_FILTER["Apply date range filter\ndf = df[from_date : to_date]"]
    end

    subgraph BT_LOOP["BacktestEngine main loop (candle by candle)"]
        LOOP_START["for idx in range(len(df)):"]

        subgraph WINDOW_CHECK["Trading Window Check"]
            W1["ts = df.iloc[idx].timestamp"]
            W2["is new day? → reset strategy + risk_manager"]
            W3["ts within session_start + wait_minutes?"]
            W4["ts < force_exit_time?"]
        end

        subgraph STRAT_CALL["Strategy Call"]
            SC["strategy.on_candle(df, idx, position_size)\n→ reads df.iloc[0..idx] only (no lookahead)\n→ returns Signal or None"]
        end

        subgraph RISK_CHECK["Risk Check"]
            RC["risk_manager.validate_signal(signal, date)\n· trades_today < max_trades_per_day?\n· daily_pnl > -max_daily_loss?"]
        end

        subgraph ORDER["Order to Broker"]
            ORD["broker.place_order(signal)\n→ creates Trade object\n  entry_price = signal.entry_price  (close of signal candle)\n  stop_loss   = signal.stop_loss\n  target      = signal.target\n  quantity    = config.quantity"]
        end

        subgraph EXIT_CHECK["Exit Check (next candles after entry)"]
            EX1["on each subsequent candle:"]
            EX2["is_force_exit?  ts >= force_exit_time\n→ close at candle.close, reason=FORCE_EXIT"]
            EX3["stop hit?  candle.low ≤ stop_loss\n→ close at stop_loss, reason=STOP_LOSS"]
            EX4["target hit?  candle.high ≥ target\n→ close at target, reason=TARGET"]
            EX5["same candle: both stop + target triggered\n→ CONSERVATIVE: stop wins\n→ OPTIMISTIC: target wins\n→ INTRABAR_UNKNOWN: AMBIGUOUS"]
            EX1 --> EX2 & EX3 & EX4 --> EX5
        end

        LOOP_START --> WINDOW_CHECK --> STRAT_CALL --> RISK_CHECK --> ORDER --> EXIT_CHECK
    end

    subgraph RESULTS["Results & Charts (src/ui/backtest/results.py)"]
        R1["Trade list with entry/exit/reason/pnl"]
        R2["Equity curve chart"]
        R3["Drawdown chart"]
        R4["Daily PnL chart"]
        R5["Heatmap by hour/day"]
        R6["Metrics: Sharpe, SQN, profit factor, win%, avg RR"]
        R7["Chart markers:\n🟢 B entry  🔵/🔴 SL/T exit  🟠 FE force-exit"]
    end

    subgraph EXTRA_ANALYSIS["Extra Analysis Tabs"]
        ROB["Robustness: walk-forward, parameter sweep"]
        QUANT["Quant Tests: Monte Carlo, t-test, autocorr"]
        INSIGHTS["Strategy Insights: state-machine replay per day"]
        SWEEP["Rolling ATM Sweep: per-strike breakdown table"]
    end

    BT_UI --> BT_RUN --> BT_RUNNER
    BT_RUNNER --> CSV_OR_KITE --> EMA_PRE --> DATE_FILTER --> BT_LOOP
    BT_LOOP --> RESULTS
    RESULTS --> EXTRA_ANALYSIS
```

---

## Diagram 4 — Live Trading Execution Flow

Every step from clicking Start Worker to an order being filled in Kite.

```mermaid
flowchart TD
    subgraph LIVE_UI["Live Monitor Sidebar (src/ui/live/)"]
        L_STRAT["Strategy dropdown (same registry)"]
        L_QTY["Quantity, Max Trades"]
        L_WAIT["Wait min after open = 50"]
        L_FE["Force exit = 15:10"]
        L_SB["Software stop buffer = -0.25 pts"]
        L_FLAGS["Flags:\nplace_target_order ✓\nplace_gtt_stop_backup ✓\nsoftware_exit_only ✓"]
        L_MODE["Mode: PAPER / LIVE"]
        L_CONFIRM["Live: checkbox confirmation gate"]
        L_START["▶ Start Worker button"]
    end

    subgraph WORKER_START["Worker Launch (worker_control.py)"]
        WS1["Write config.json to data/live_sessions/DATE/SESSION_ID/\n· strategy_key (frozen)\n· all sidebar values (frozen)\n· instrument list"]
        WS2["subprocess.Popen(['python', 'run_live_session.py', '--session-id', ...])\n→ separate OS process, independent of UI"]
    end

    subgraph WORKER_INIT["run_live_session.py — Startup"]
        WI1["Read config.json"]
        WI2["create_strategy(strategy_key, config)\n→ same factory as backtest"]
        WI3["KiteDataProvider.connect() + WebSocket.start()"]
        WI4["Download warmup candles (historical)\nuntil strategy has enough history for EMA"]
        WI5["Build LiveStrategyRunner with strategy + executor + risk_mgr"]
    end

    subgraph RECONCILE_LOOP["Worker Main Loop (every ~60s)"]
        RL1["get_historical_candles(symbol, '1minute', last_N)\n→ official OHLCV from Kite Historical API"]
        RL2["Pre-compute EMA columns on candles"]
        RL3["strategy_runner.process_snapshot(candles, reconcile_time)"]
        RL4["Write status.json heartbeat"]
    end

    subgraph SNAPSHOT["LiveStrategyRunner.process_snapshot()"]
        SN1["for each NEW closed candle in snapshot:"]
        SN2["check warmed_up flag\n(enough candles for EMA to stabilise)"]
        SN3["position_size = count of open trades"]
        SN4["signal = strategy.on_candle(df, idx, position_size)\n→ strategy is IDENTICAL to backtest version\n→ returns Signal or None"]
        SN5["if signal and warmed_up:\n  risk_manager.validate_signal()\n  executor.execute_signal(signal)"]
        SN1 --> SN2 --> SN3 --> SN4 --> SN5
    end

    subgraph EXEC["LiveSignalExecutor.execute_signal(signal)"]
        direction TB
        E1["1. ENTRY CAP CHECK\nentry_cap = entry + max(bandwidth_pts, slippage_fraction × risk)\nif live fill > entry_cap → reject entry"]

        E2["2. WAIT FOR PRICE\nwait up to entry_wait_timeout_seconds\nfor LTP ≤ entry_cap (via WebSocket tick)"]

        E3["3. PLACE ENTRY LIMIT ORDER\nKite: BUY LIMIT at min(LTP, entry_cap)\nrounded down to tick size\norder_variety=regular, product=MIS, validity=DAY"]

        E4["4. POLL ENTRY FILL\npoll every 500ms for entry_order_timeout_seconds\nif COMPLETE → record actual_entry_price"]

        subgraph GTT_PLACE["5. GTT STOP BACKUP (if place_gtt_stop_backup=True)"]
            G1["Place GTT on Kite:\n  trigger_price = stop_loss\n  limit_price   = stop_loss - 1.0\nVisible: Kite → Orders → GTT\nNOT in regular order book"]
            G2["Write GTT ID to order_state.json"]
        end

        subgraph TGT_PLACE["6. TARGET ORDER (if place_target_order=True)"]
            T1["Place LIMIT SELL at target\nrounded to nearest tick\nresting in Kite order book"]
        end

        subgraph MONITOR_THREAD["7. SOFTWARE MONITOR THREAD (background)"]
            M1["Loop every price_check_interval_ms (100ms)"]
            M2["Read latest WebSocket tick LTP"]
            M3{"LTP ≥ target?"}
            M4{"LTP ≤ stop_trigger?\n(stop + abs(buffer))\ne.g. stop=116 buffer=-0.25\ntrigger=116.25)"}
            M5["TARGET EXIT:\n1. Cancel GTT stop backup\n2. If place_target_order: cancel resting LIMIT (if not already filled)\n3. If target LIMIT already filled → use that fill\n4. Else: place MARKET SELL\n5. reason=TARGET"]
            M6["STOP EXIT:\n1. Cancel resting target LIMIT order\n2. Delete GTT stop backup\n3. Place LIMIT SELL at stop+buffer\n   (e.g. 116 + (-0.25) = 115.75)\n4. reason=STOP_LOSS"]
            M7["FORCE EXIT (15:10):\n1. Cancel target order\n2. Delete GTT\n3. Place MARKET SELL\n4. reason=FORCE_EXIT"]
            M1 --> M2 --> M3
            M3 -->|Yes| M5
            M3 -->|No| M4
            M4 -->|Yes| M6
            M4 -->|No| M7
        end

        E1 --> E2 --> E3 --> E4 --> GTT_PLACE --> TGT_PLACE --> MONITOR_THREAD
    end

    subgraph EXIT_SETTLE["Exit Settlement"]
        ES1["_cancel_order_verified():\n  cancel → re-poll → if filled during cancel:\n  reuse that fill (no double-sell)\n  log CRITICAL if double-sell suspected"]
        ES2["Record exit_price, exit_reason, pnl in Trade"]
        ES3["risk_manager.record_trade_pnl(pnl)"]
        ES4["Write to order_audit CSV\nWrite to order_state.json"]
        ES5["Clear active_trade\n→ strategy is free to generate next signal"]
        ES1 --> ES2 --> ES3 --> ES4 --> ES5
    end

    subgraph PAPER_DIFF["Paper Mode Differences"]
        PD["PaperBroker substituted instead of KiteBroker\n· All order logic identical\n· Kite API is NOT called\n· Fills simulated at last known tick price\n· GTT not placed\n· Audit CSV still written\n· Useful for strategy dry-run without capital risk"]
    end

    LIVE_UI --> L_START --> WORKER_START
    WORKER_START --> WS1 & WS2
    WS2 --> WORKER_INIT
    WORKER_INIT --> WI1 --> WI2 --> WI3 --> WI4 --> WI5
    WI5 --> RECONCILE_LOOP
    RECONCILE_LOOP --> RL1 --> RL2 --> RL3 --> SNAPSHOT
    SNAPSHOT --> EXEC
    EXEC --> EXIT_SETTLE
    EXIT_SETTLE -->|"loop continues"| RECONCILE_LOOP
```

---

## Diagram 5 — Order Lifecycle Detail

Every state an order goes through from signal to closed trade. Includes all safety checks.

```mermaid
stateDiagram-v2
    [*] --> SIGNAL_EMITTED : strategy.on_candle() returns Signal

    SIGNAL_EMITTED --> RISK_VALIDATED : risk_manager.validate_signal() passes
    SIGNAL_EMITTED --> SIGNAL_REJECTED : max_trades or max_loss breached

    RISK_VALIDATED --> WAITING_FOR_PRICE : wait for LTP ≤ entry_cap
    WAITING_FOR_PRICE --> ENTRY_SKIPPED : timeout or LTP never reached cap
    WAITING_FOR_PRICE --> ENTRY_PLACED : LIMIT BUY order sent to Kite

    ENTRY_PLACED --> ENTRY_PENDING : Kite accepted, status=OPEN
    ENTRY_PENDING --> ENTRY_FILLED : status=COMPLETE, actual_entry_price recorded
    ENTRY_PENDING --> ENTRY_TIMEOUT : fill not received within timeout
    ENTRY_TIMEOUT --> ENTRY_CANCELLED : cancel order, skip trade

    ENTRY_FILLED --> GTT_PLACED : GTT stop backup created on Kite
    GTT_PLACED --> TARGET_PLACED : resting LIMIT SELL at target placed
    TARGET_PLACED --> MONITORING : software monitor thread running

    MONITORING --> TARGET_HIT : LTP ≥ target price
    MONITORING --> STOP_HIT : LTP ≤ stop_trigger (stop + abs(buffer))
    MONITORING --> FORCE_EXIT : timestamp ≥ force_exit_time (15:10)

    TARGET_HIT --> CANCEL_GTT_STOP : cancel GTT backup first
    CANCEL_GTT_STOP --> CHECK_TARGET_FILL : did resting LIMIT already fill?
    CHECK_TARGET_FILL --> REUSE_TARGET_FILL : yes → use that fill price
    CHECK_TARGET_FILL --> MARKET_SELL_TARGET : no → place MARKET SELL
    REUSE_TARGET_FILL --> TRADE_CLOSED_WIN
    MARKET_SELL_TARGET --> TRADE_CLOSED_WIN

    STOP_HIT --> CANCEL_TARGET_ORDER : cancel resting target LIMIT first
    CANCEL_TARGET_ORDER --> CHECK_TARGET_RACE : did target fill during cancel?
    CHECK_TARGET_RACE --> TRADE_CLOSED_WIN : yes → treat as target hit
    CHECK_TARGET_RACE --> DELETE_GTT_STOP : no → continue stop exit
    DELETE_GTT_STOP --> PLACE_STOP_LIMIT : LIMIT SELL at stop + buffer (e.g. 115.75)
    PLACE_STOP_LIMIT --> TRADE_CLOSED_LOSS

    FORCE_EXIT --> CANCEL_ALL_ORDERS : cancel target + delete GTT
    CANCEL_ALL_ORDERS --> MARKET_SELL_FORCE : MARKET SELL (guaranteed fill)
    MARKET_SELL_FORCE --> TRADE_CLOSED_FE

    TRADE_CLOSED_WIN --> AUDIT_WRITE : exit_reason=TARGET, pnl recorded
    TRADE_CLOSED_LOSS --> AUDIT_WRITE : exit_reason=STOP_LOSS, pnl recorded
    TRADE_CLOSED_FE --> AUDIT_WRITE : exit_reason=FORCE_EXIT, pnl recorded
    AUDIT_WRITE --> [*] : trade cleared, ready for next signal
```

---

## Diagram 6 — Multi-Strategy Decision Map

How the system behaves when you have 5+ strategies registered. Every decision point.

```mermaid
flowchart TD
    subgraph STARTUP["Session Startup"]
        A["Python process starts\n(backtest UI reload OR live worker launch)"]
        A --> B["registry.py module imported\nregister_strategy() calls execute\n_REGISTRY populated with ALL registered strategies\n(always includes every registered one)"]
    end

    subgraph SELECTION["Strategy Selection — happens ONCE per session"]
        B --> C{"Who is selecting?"}
        C -->|"Backtest run"| D["bt_strategy_key from session state\n(user's sidebar dropdown choice)\ne.g. 'daily_reset_ema_pullback'"]
        C -->|"Live/Paper worker start"| E["strategy_key written to config.json\n(frozen at worker launch)\ne.g. 'strategy_xyz'"]
        D --> F["create_strategy('daily_reset_ema_pullback', StrategyConfig)\n→ DailyResetEMAPullbackStrategy instance"]
        E --> G["create_strategy('strategy_xyz', StrategyConfig)\n→ XYZStrategy instance"]
    end

    subgraph ISOLATION["Strategy Isolation — each strategy is independent"]
        F --> H["BacktestEngine holds ONE strategy object"]
        G --> I["LiveStrategyRunner holds ONE strategy object per instrument"]
        H & I --> J["Each strategy maintains its OWN internal state\n(state machine, pullback_high, setup_low, etc.)\nStrategies do NOT share state with each other"]
    end

    subgraph MULTI_INSTRUMENT["Running Multiple Strategies Simultaneously (Live)"]
        K["config.json: subscriptions list\ne.g. [\n  {symbol: NIFTY_CE, strategy_key: daily_reset_ema_pullback},\n  {symbol: NIFTY_PE, strategy_key: strategy_xyz}\n]"]
        K --> L["One LiveInstrumentRuntime per instrument\nEach runtime has its own:\n· strategy instance\n· executor instance\n· open trade tracking\n· EMA history\n· audit rows"]
    end

    subgraph SIGNAL_ISOLATION["Signal → Order Isolation"]
        M["strategy.on_candle() returns Signal (or None)"]
        M --> N["Signal contains ONLY prices:\nentry, stop_loss, target, symbol"]
        N --> O["LiveSignalExecutor.execute_signal(signal)\norders, GTT, retries, monitor thread\ncompletely strategy-agnostic"]
        O --> P["If you swap strategy_xyz for strategy_abc\nin config.json:\nzero changes to execute_signal()\nzero changes to KiteBroker\nzero changes to GTT logic\nzero changes to audit CSV"]
    end

    subgraph ADD_NEW["Adding Strategy N+1 — checklist"]
        Q["1. src/strategies/strategy_n.py\n   class StrategyN(BaseStrategy):\n     def on_candle(...) → Optional[Signal]\n     def reset()"]
        Q --> R["2. src/strategies/registry.py\n   register_strategy(StrategyDefinition(\n     key='strategy_n',\n     name='Strategy N',\n     factory=StrategyN,\n     details=StrategyDetails(...)\n   ))"]
        R --> S["3. Done.\n\nAutomatically appears in:\n✓ Backtest sidebar dropdown\n✓ Live Monitor sidebar dropdown\n✓ Paper trading dropdown\n\nNo changes needed in:\n✗ BacktestEngine\n✗ LiveSignalExecutor\n✗ KiteBroker / BacktestBroker / PaperBroker\n✗ RiskManager\n✗ GTT logic\n✗ Audit CSV\n✗ any UI page other than optional details section"]
    end

    subgraph BACKTEST_INDEPENDENT["Each Backtest Run is Fully Independent"]
        T["User switches strategy dropdown\n→ new create_strategy() call\n→ new engine instance\n→ completely fresh state\nPrevious run results stay visible until replaced"]
    end

    STARTUP --> SELECTION --> ISOLATION
    ISOLATION --> MULTI_INSTRUMENT
    MULTI_INSTRUMENT --> SIGNAL_ISOLATION
    SIGNAL_ISOLATION --> ADD_NEW
    ADD_NEW --> BACKTEST_INDEPENDENT
```

---

## Quick Reference — What Each Layer Owns

| Layer | File(s) | Owns | Does NOT own |
|---|---|---|---|
| **Strategy** | `src/strategies/*.py` | Signal generation, state machine, entry/exit conditions | Orders, GTT, retries, Kite API |
| **Registry** | `src/strategies/registry.py` | Mapping key → class, dropdown list | Strategy logic, order logic |
| **Indicator** | `src/indicators/daily_reset_ema.py` | EMA calculation with daily reset | Any trading decision |
| **Risk Manager** | `src/engine/risk_manager.py` | Max trades/loss gates per day | Orders, signals, data |
| **Backtest Engine** | `src/engine/backtest_engine.py` | Candle loop, force-exit, calling strategy + broker | Strategy logic, real orders |
| **Backtest Broker** | `src/brokers/backtest_broker.py` | Fill simulation, fill policy | Strategy logic, Kite |
| **Live Executor** | `src/engine/live_execution.py` | All order placement, GTT, OCO, monitor thread | Strategy logic, candle fetching |
| **Live Runner** | `src/engine/live_strategy_runner.py` | Bridge: calls strategy → passes signal to executor | Order placement, GTT |
| **Kite Broker** | `src/brokers/kite_broker.py` | Kite API wrapper + live trading gate | Strategy logic, signal generation |
| **Data Provider** | `src/data/*.py` | Candle fetching from CSV or Kite API | Strategy logic, orders |
| **Config** | `config/settings.py` | All knobs, Pydantic validated, env-var backed | Any runtime logic |
| **UI** | `src/ui/**` | Display + collect input | Business logic, order placement |
| **Worker** | `scripts/run_live_session.py` | Process lifecycle, reconcile loop | Strategy logic, order logic |
