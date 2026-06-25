"""Live Monitor sidebar using Backtest's layout with independent Live state."""
from __future__ import annotations

from datetime import date

import streamlit as st

from src.core.enums import FillPolicy, TradingMode
from src.strategies.registry import DEFAULT_STRATEGY_KEY, list_strategy_definitions
from src.ui.backtest.data import (
    OPTION_UNDERLYINGS,
    POPULAR_STOCKS,
    TIMEFRAMES,
    fetch_nfo_expiries,
    fetch_nfo_strikes,
    get_nfo_lot_size,
    raw_kite,
)
from src.ui.backtest.models import BacktestFormValues
from src.ui.backtest.strategy_controls import T1_R_STEP
from src.ui.backtest.sidebar_components import render_kite_status, sidebar_heading
from src.ui.live.models import LiveChartFormValues, LiveExecutionFormValues, LiveMonitorFormValues
from src.ui.live.state import init_live_form_defaults, live_state_values, persist_current_live_state, save_live_form_state

SOFTWARE_STOP_BUFFER_OPTIONS: list[float] = [-0.05, -0.10, -0.25, -0.5, -0.75, -1.0, -2.0, -5.0]


def render_sidebar() -> LiveMonitorFormValues:
    init_live_form_defaults()
    with st.sidebar:
        _render_panel_title()
        mode = _mode_control()
        asset_type = _asset_type_control()
        opt_underlying, opt_expiry = _option_contract_controls(asset_type)
        common = _collect_common_values(mode, asset_type, opt_underlying, opt_expiry)
        execution = _live_execution_controls(mode)
        chart = _live_chart_controls(mode)
        _persist_values(execution, chart, mode)
        return LiveMonitorFormValues(mode=mode, common=common, execution=execution, chart=chart)


def _render_panel_title() -> None:
    st.html(
        """
        <div class="sidebar-panel-title">
            <i class="fa-solid fa-satellite-dish" aria-hidden="true"></i>
            <div>
                <strong>Live Controls</strong>
                <span>Backtest / Paper / Live</span>
            </div>
        </div>
        """
    )


def _mode_control() -> TradingMode:
    sidebar_heading("Mode", "fa-toggle-on")
    selected = st.radio(
        "Trading Mode",
        [mode.value for mode in TradingMode],
        horizontal=True,
        label_visibility="collapsed",
        key="live_mode",
        on_change=persist_current_live_state,
    )
    return TradingMode(selected)


def _asset_type_control() -> str:
    asset_options = ["Stock / Index", "Option"]
    if st.session_state.get("live_asset_type") not in asset_options:
        st.session_state["live_asset_type"] = asset_options[0]
    return st.radio(
        "Asset Type",
        asset_options,
        horizontal=True,
        label_visibility="collapsed",
        key="live_asset_type",
        on_change=persist_current_live_state,
    )


def _option_contract_controls(asset_type: str) -> tuple[str, date]:
    opt_underlying = "NIFTY"
    opt_expiry = st.session_state.get("live_opt_expiry")
    if asset_type != "Option":
        return opt_underlying, opt_expiry

    sidebar_heading("Contract", "fa-file-contract")
    opt_underlying = st.selectbox(
        "Underlying",
        OPTION_UNDERLYINGS,
        label_visibility="collapsed",
        key="live_opt_underlying",
        on_change=persist_current_live_state,
    )
    expiries = fetch_nfo_expiries(opt_underlying)
    if expiries:
        saved_expiry = st.session_state.get("live_opt_expiry")
        if saved_expiry not in expiries:
            st.session_state["live_opt_expiry"] = expiries[0]
        opt_expiry = st.selectbox(
            "Expiry",
            expiries,
            format_func=lambda value: value.strftime("%d %b %Y"),
            key="live_opt_expiry",
            on_change=persist_current_live_state,
        )
    else:
        if raw_kite() is not None:
            st.warning("No expiries found. Check Kite session.")
        else:
            st.caption("Connect Kite to auto-load expiries & strikes.")
        opt_expiry = st.date_input(
            "Expiry (manual)",
            key="live_opt_expiry",
            on_change=persist_current_live_state,
        )
    return opt_underlying, opt_expiry


def _collect_common_values(
    mode: TradingMode,
    asset_type: str,
    opt_underlying: str,
    opt_expiry: date,
) -> BacktestFormValues:
    symbol, exchange, timeframe, opt_strike, opt_type, lot_size = _instrument_controls(
        asset_type,
        opt_underlying,
        opt_expiry,
    )
    with st.expander("\uf073  Date Range Settings", expanded=False):
        from_date = st.date_input(
            "From",
            key="live_from_date",
            on_change=persist_current_live_state,
        )
        to_date = st.date_input(
            "To",
            key="live_to_date",
            on_change=persist_current_live_state,
        )

    (
        strategy_key,
        fast_ema,
        slow_ema,
        rr,
        max_stop_loss_points,
        dual_target,
        dual_target_t1_r,
        dual_target_breakeven,
        breakeven_buffer_r,
        time_breakeven_enabled,
        time_breakeven_minutes,
        dual_target_risk_cap_enabled,
        dual_target_max_risk_points,
    ) = _strategy_controls()
    wait_min, force_exit_h, force_exit_m, order_qty, effective_qty, max_trades, max_daily_loss, max_capital, fill_policy = (
        _session_execution_controls(asset_type, lot_size)
    )
    data_source, csv_path = _data_source_controls(mode)

    return BacktestFormValues(
        strategy_key=strategy_key,
        asset_type=asset_type,
        symbol=symbol,
        exchange=exchange,
        timeframe=timeframe,
        opt_underlying=opt_underlying,
        opt_expiry=opt_expiry,
        opt_strike=opt_strike,
        opt_type=opt_type,
        fast_ema=fast_ema,
        slow_ema=slow_ema,
        rr=rr,
        max_stop_loss_points=max_stop_loss_points,
        dual_target=dual_target,
        dual_target_t1_r=dual_target_t1_r,
        dual_target_breakeven=dual_target_breakeven,
        breakeven_buffer_r=breakeven_buffer_r,
        time_breakeven_enabled=time_breakeven_enabled,
        time_breakeven_minutes=time_breakeven_minutes,
        dual_target_risk_cap_enabled=dual_target_risk_cap_enabled,
        dual_target_max_risk_points=dual_target_max_risk_points,
        from_date=from_date,
        to_date=to_date,
        wait_min=wait_min,
        force_exit_h=force_exit_h,
        force_exit_m=force_exit_m,
        qty=order_qty,
        effective_qty=effective_qty,
        max_trades=max_trades,
        max_daily_loss=max_daily_loss,
        max_capital=max_capital,
        fill_policy=fill_policy,
        data_source=data_source,
        csv_path=csv_path,
        run_requested=False,
    )


def _instrument_controls(
    asset_type: str,
    opt_underlying: str,
    opt_expiry: date,
) -> tuple[str, str, str, int | float, str, int]:
    sidebar_heading("Instrument", "fa-chart-simple")
    if asset_type == "Stock / Index":
        symbol, exchange, timeframe = _stock_controls()
        return symbol, exchange, timeframe, 0, "CE", 1

    symbol, timeframe, opt_strike, opt_type = _option_controls(opt_underlying, opt_expiry)
    lot_size = get_nfo_lot_size(opt_underlying, opt_expiry)
    return symbol, "NFO", timeframe, opt_strike, opt_type, lot_size


def _stock_controls() -> tuple[str, str, str]:
    if st.session_state.get("live_symbol") not in POPULAR_STOCKS:
        st.session_state["live_symbol"] = "NIFTY"
    if st.session_state.get("live_exchange") not in {"NSE", "BSE"}:
        st.session_state["live_exchange"] = "NSE"
    symbol = st.selectbox(
        "Symbol",
        POPULAR_STOCKS,
        help="Type to search the list",
        key="live_symbol",
        on_change=persist_current_live_state,
    )
    exchange_col, timeframe_col = st.columns(2)
    with exchange_col:
        exchange = st.selectbox(
            "Exchange",
            ["NSE", "BSE"],
            key="live_exchange",
            on_change=persist_current_live_state,
        )
    with timeframe_col:
        timeframe = _timeframe_selectbox()
    return symbol, exchange, timeframe


def _option_controls(opt_underlying: str, opt_expiry: date) -> tuple[str, str, int | float, str]:
    available_strikes = fetch_nfo_strikes(opt_underlying, opt_expiry)
    strike_col, type_col = st.columns(2)
    with strike_col:
        opt_strike = _strike_control(available_strikes)
    with type_col:
        opt_type = st.radio(
            "Type",
            ["CE", "PE", "BOTH"],
            horizontal=True,
            key="live_opt_type",
            on_change=persist_current_live_state,
        )
    return f"{opt_underlying} {int(opt_strike)} {opt_type}", _timeframe_selectbox(), opt_strike, opt_type


def _strike_control(available_strikes: list[int]) -> int | float:
    if available_strikes:
        saved_strike = st.session_state.get("live_opt_strike")
        if saved_strike not in available_strikes:
            st.session_state["live_opt_strike"] = available_strikes[len(available_strikes) // 2]
        return st.selectbox(
            "Strike",
            available_strikes,
            key="live_opt_strike",
            on_change=persist_current_live_state,
        )
    return st.number_input(
        "Strike",
        step=50,
        min_value=1,
        key="live_opt_strike",
        on_change=persist_current_live_state,
    )


def _timeframe_selectbox() -> str:
    if st.session_state.get("live_timeframe") not in TIMEFRAMES:
        st.session_state["live_timeframe"] = "5minute"
    return st.selectbox(
        "Interval",
        TIMEFRAMES,
        key="live_timeframe",
        on_change=persist_current_live_state,
    )


def _strategy_controls() -> tuple[str, int, int, float, float, bool, bool, float]:
    definitions = [d for d in list_strategy_definitions() if d.supports_live]
    definition_by_key = {definition.key: definition for definition in definitions}
    keys = list(definition_by_key)
    if st.session_state.get("live_strategy_key") not in keys:
        st.session_state["live_strategy_key"] = DEFAULT_STRATEGY_KEY

    with st.expander("\uf1de  Strategy Settings", expanded=False):
        strategy_key = st.selectbox(
            "Strategy",
            keys,
            format_func=lambda key: definition_by_key[key].name,
            key="live_strategy_key",
            on_change=persist_current_live_state,
        )
        st.caption(definition_by_key[strategy_key].details.summary)
        fast_ema, slow_ema = _ema_controls()
        rr = st.slider(
            "Risk : Reward",
            min_value=1.0,
            max_value=10.0,
            step=0.5,
            key="live_rr",
            on_change=persist_current_live_state,
        )
        max_stop_loss_points = st.number_input(
            "Max Stop Loss (points, 0 = off)",
            min_value=0.0,
            max_value=500.0,
            step=0.5,
            key="live_max_stop_loss_points",
            on_change=persist_current_live_state,
            help=(
                "Cap on stop distance (entry - stop). When the setup-low risk is wider "
                "than this, the stop is tightened to entry - cap while the target stays "
                "where the full risk put it, improving the realised reward:risk. "
                "0 disables the cap."
            ),
        )
        dual_target = st.checkbox(
            "Dual target (2 lots, scale out at T1)",
            key="live_dual_target",
            on_change=persist_current_live_state,
            help=(
                "Take each entry with two lots sharing one stop: the first lot exits at "
                "the first-target R multiple (T1, default R/2) and the runner lot rides to "
                "the full target. Live rests two target limits (T1, T2 at full) and books "
                "the first lot as a partial."
            ),
        )
        dual_target_risk_cap_enabled = st.checkbox(
            "Single lot when risk too wide",
            key="live_dual_target_risk_cap_enabled",
            on_change=persist_current_live_state,
            disabled=not dual_target,
            help=(
                "When a trade's risk (entry - stop, in points) is greater than the "
                "threshold below, skip the two-lot scale-out and take a single lot "
                "instead — so the entry quantity and the resting target always match. "
                "Trades at or below the threshold still use dual target. Requires Dual target."
            ),
        )
        dual_target_max_risk_points = st.number_input(
            "Max risk for dual target (points)",
            min_value=0.0,
            max_value=2000.0,
            step=1.0,
            key="live_dual_target_max_risk_points",
            on_change=persist_current_live_state,
            disabled=not (dual_target and dual_target_risk_cap_enabled),
            help=(
                "Risk threshold in points. If entry - stop exceeds this, the entry is "
                "taken as a single lot (no dual target). 0 leaves dual target unchanged."
            ),
        )
        _live_t1_max_r = float(rr)
        _live_t1_cur = float(st.session_state.get("live_dual_target_t1_r", round(rr / 2.0, 1)) or round(rr / 2.0, 1))
        if _live_t1_cur > _live_t1_max_r:
            st.session_state["live_dual_target_t1_r"] = _live_t1_max_r
        dual_target_t1_r = st.slider(
            "First target (T1) — R multiple",
            min_value=0.5,
            max_value=_live_t1_max_r,
            step=T1_R_STEP,
            key="live_dual_target_t1_r",
            format="%.2f R",
            on_change=persist_current_live_state,
            disabled=not dual_target,
            help="Where the first lot (T1) books, as an R multiple. Default RR/2.",
        )
        dual_target_breakeven = st.checkbox(
            "Dual target break-even",
            key="live_dual_target_breakeven",
            on_change=persist_current_live_state,
            disabled=not dual_target,
            help=(
                "When the first lot's R/2 target fills, move the remaining lot's stop "
                "to entry plus the buffer below. Requires Dual target."
            ),
        )
        be_max_r = round(float(rr) / 2.0, 2)
        current_be_r = float(st.session_state.get("live_breakeven_buffer_r", 0.0) or 0.0)
        if current_be_r > be_max_r:
            st.session_state["live_breakeven_buffer_r"] = be_max_r
        breakeven_buffer_r = st.slider(
            "Break-even buffer (R, 0 = no buffer)",
            min_value=0.0,
            max_value=be_max_r,
            step=0.1,
            key="live_breakeven_buffer_r",
            format="%.1f R",
            on_change=persist_current_live_state,
            disabled=not ((dual_target and dual_target_breakeven) or time_breakeven_enabled_preview()),
            help=(
                "R multiple added above entry when the stop moves to break-even (shared by "
                "dual-target break-even and the time-based re-bracket). The live executor "
                "converts this using the actual filled entry and stop risk."
            ),
        )
        time_breakeven_enabled = st.checkbox(
            "Time-based re-bracket",
            key="live_time_breakeven_enabled",
            on_change=persist_current_live_state,
            help=(
                "Once a trade has been live for the minutes below without booking T1, "
                "re-bracket it: target drops to entry + buffer and stop rises to entry. "
                "Live modifies the resting target limit and moves the software/GTT stop."
            ),
        )
        time_breakeven_minutes = st.number_input(
            "Re-bracket after (minutes)",
            min_value=1.0,
            max_value=375.0,
            step=1.0,
            key="live_time_breakeven_minutes",
            on_change=persist_current_live_state,
            disabled=not time_breakeven_enabled,
            help="Minutes since entry after which the trade is re-bracketed (target->entry+buffer, stop->entry).",
        )
    return (
        strategy_key, fast_ema, slow_ema, rr, max_stop_loss_points,
        dual_target, dual_target_t1_r, dual_target_breakeven, breakeven_buffer_r,
        time_breakeven_enabled, time_breakeven_minutes,
        dual_target_risk_cap_enabled, dual_target_max_risk_points,
    )


def time_breakeven_enabled_preview() -> bool:
    return bool(st.session_state.get("live_time_breakeven_enabled", False))


def _ema_controls() -> tuple[int, int]:
    fast_col, slow_col = st.columns(2)
    with fast_col:
        fast_ema = st.number_input(
            "EMA Fast",
            min_value=1,
            max_value=200,
            step=1,
            key="live_fast_ema",
            on_change=persist_current_live_state,
        )
    with slow_col:
        slow_ema = st.number_input(
            "EMA Slow",
            min_value=2,
            max_value=500,
            step=1,
            key="live_slow_ema",
            on_change=persist_current_live_state,
        )
    return fast_ema, slow_ema


def _session_execution_controls(asset_type: str, lot_size: int):
    with st.expander("\uf017  Session & Execution"):
        wait_min = st.number_input(
            "Wait min after open",
            min_value=0,
            max_value=375,
            key="live_wait_min",
            on_change=persist_current_live_state,
        )
        force_exit_h, force_exit_m = _force_exit_controls()
        st.divider()
        order_qty, effective_qty, max_trades = _quantity_controls(asset_type, lot_size)
        max_daily_loss, max_capital = _risk_controls()
        fill_options = [policy.value for policy in FillPolicy]
        if st.session_state.get("live_fill_policy") not in fill_options:
            st.session_state["live_fill_policy"] = FillPolicy.CONSERVATIVE.value
        fill_policy = st.selectbox(
            "Fill policy",
            fill_options,
            key="live_fill_policy",
            on_change=persist_current_live_state,
        )
    return wait_min, force_exit_h, force_exit_m, order_qty, effective_qty, max_trades, max_daily_loss, max_capital, fill_policy


def _force_exit_controls() -> tuple[int, int]:
    exit_hour_col, exit_min_col = st.columns(2)
    with exit_hour_col:
        force_exit_h = st.number_input(
            "Exit hr",
            min_value=9,
            max_value=15,
            key="live_force_exit_h",
            on_change=persist_current_live_state,
        )
    with exit_min_col:
        force_exit_m = st.number_input(
            "Exit min",
            min_value=0,
            max_value=59,
            key="live_force_exit_m",
            on_change=persist_current_live_state,
        )
    return force_exit_h, force_exit_m


def _quantity_controls(asset_type: str, lot_size: int) -> tuple[int, int, int]:
    quantity_col, trades_col = st.columns(2)
    if asset_type == "Stock / Index":
        with quantity_col:
            order_qty = st.number_input(
                "Qty (shares)",
                min_value=1,
                key="live_stock_qty",
                on_change=persist_current_live_state,
            )
        effective_qty = order_qty
    else:
        with quantity_col:
            order_qty = st.number_input(
                "Lots",
                min_value=1,
                step=1,
                key="live_option_lots",
                on_change=persist_current_live_state,
            )
        effective_qty = order_qty * lot_size
        st.caption(f"Lot size: **{lot_size}** - Effective qty: **{effective_qty}**")
    with trades_col:
        max_trades = _max_trades_control()
    st.session_state["live_effective_qty"] = int(effective_qty)
    return order_qty, effective_qty, max_trades


def _max_trades_control() -> int:
    return st.number_input(
        "Max trades/day",
        min_value=1,
        max_value=20,
        key="live_max_trades",
        on_change=persist_current_live_state,
    )


def _risk_controls() -> tuple[float, float]:
    loss_col, capital_col = st.columns(2)
    with loss_col:
        max_daily_loss = st.number_input(
            "Max daily loss Rs",
            min_value=100,
            step=500,
            key="live_max_daily_loss",
            on_change=persist_current_live_state,
        )
    with capital_col:
        max_capital = st.number_input(
            "Max capital/trade Rs",
            min_value=1000,
            step=5000,
            key="live_max_capital",
            on_change=persist_current_live_state,
        )
    return max_daily_loss, max_capital


def _data_source_controls(mode: TradingMode) -> tuple[str, str | None]:
    if mode == TradingMode.BACKTEST:
        sidebar_heading("Data Source", "fa-database")
        data_options = ["Kite Connect", "CSV File"]
        if st.session_state.get("live_data_source") not in data_options:
            st.session_state["live_data_source"] = "Kite Connect"
        data_source = st.radio(
            "src",
            data_options,
            horizontal=True,
            label_visibility="collapsed",
            key="live_data_source",
            on_change=persist_current_live_state,
        )
        csv_path = None
        if data_source == "CSV File":
            csv_path = st.text_input(
                "CSV path",
                placeholder="data/NIFTY_5min.csv",
                key="live_csv_path",
                on_change=persist_current_live_state,
            )
        render_kite_status(data_source)
        return data_source, csv_path

    sidebar_heading("Data Source", "fa-database")
    st.info("Paper/Live uses Kite WebSocket + Kite historical reconciliation.")
    st.session_state["live_data_source"] = "Kite Connect"
    render_kite_status("Kite Connect")
    return "Kite Connect", None


def _live_execution_controls(mode: TradingMode) -> LiveExecutionFormValues:
    disabled = mode == TradingMode.BACKTEST
    with st.expander("\uf1de  Paper / Live Execution", expanded=mode != TradingMode.BACKTEST):
        ss = st.session_state
        entry_col, slippage_col = st.columns(2)
        with entry_col:
            entry_bandwidth = st.number_input(
                "Entry bandwidth pts",
                min_value=0.0,
                step=0.25,
                key="live_entry_bandwidth_points",
                disabled=disabled,
                on_change=persist_current_live_state,
                help="Headroom added above the live ask so the entry limit stays marketable through tick-to-fill latency.",
            )
        with slippage_col:
            max_entry_slippage_points = st.number_input(
                "Max slippage pts",
                min_value=0.0,
                step=0.25,
                key="live_max_entry_slippage_points",
                disabled=disabled,
                on_change=persist_current_live_state,
                help=(
                    "Hard ceiling above the breakout. Live limit = min(ask + bandwidth, "
                    "breakout + this); if price already ran past it the order rests "
                    "unfilled and the trade is skipped (never chase a degraded R:R)."
                ),
            )
        entry_order_timeout = st.number_input(
            "Entry fill timeout sec",
            min_value=0.1,
            step=0.5,
            key="live_entry_order_timeout_seconds",
            disabled=disabled,
            on_change=persist_current_live_state,
            help="How long the entry limit rests before it is cancelled and the trade skipped.",
        )
        software_stop_buffer = st.selectbox(
            "Software stop buffer pts",
            options=SOFTWARE_STOP_BUFFER_OPTIONS,
            format_func=lambda x: f"{x} pts",
            key="live_software_stop_buffer_points",
            disabled=disabled,
            on_change=persist_current_live_state,
            help="When software exits are ON, trigger = stop + abs(buffer) and limit = stop + buffer. Choose from: -0.25, -0.5, -0.75, -1.0, -2.0, -5.0 pts.",
        )

        software_exit_only = st.checkbox(
            "Software OCO exits",
            key="live_software_exit_only",
            disabled=disabled,
            on_change=persist_current_live_state,
            help="Monitor both target and stop in the worker, then place exactly one broker sell order when either level is hit. Prevents two independent Kite sell orders.",
        )
        stop_loss_market_exit = st.checkbox(
            "Stop-loss MARKET exit",
            key="live_stop_loss_market_exit",
            disabled=disabled or not software_exit_only,
            on_change=persist_current_live_state,
            help=(
                "Fire a protected MARKET sell the instant the software stop triggers "
                "(at stop + buffer) instead of resting a LIMIT at the stop price. A limit "
                "can't fill in a fast gap-down, so the limit-retry path slips further before "
                "escalating to market. Turn this on to exit immediately and minimise stop "
                "slippage. Greys out the limit-retry count."
            ),
        )
        stop_limit_retries = st.number_input(
            "Stop limit retries before market",
            min_value=0,
            max_value=10,
            step=1,
            key="live_stop_limit_retries_before_market",
            disabled=disabled or not software_exit_only or stop_loss_market_exit,
            on_change=persist_current_live_state,
            help=(
                "How many times the software stop rests a LIMIT at stop+buffer before "
                "escalating to a protected MARKET order. 0 = straight to market. Disabled "
                "when 'Stop-loss MARKET exit' is on (which forces 0)."
            ),
        )
        place_gtt_stop_backup = st.checkbox(
            "GTT stop backup",
            key="live_place_gtt_stop_backup",
            disabled=disabled or not software_exit_only,
            on_change=persist_current_live_state,
            help="After entry fill, place a single-leg GTT stop backup so broker-side stop protection remains if the worker disconnects.",
        )

        target_col, stop_col = st.columns(2)
        with target_col:
            place_target = st.checkbox(
                "Target order",
                key="live_place_target_order",
                disabled=disabled,
                on_change=persist_current_live_state,
            )
        with stop_col:
            place_stop = st.checkbox(
                "Protective stop",
                key="live_place_protective_stop",
                disabled=disabled or software_exit_only,
                on_change=persist_current_live_state,
            )
        use_stop_market = st.checkbox(
            "Use SL-M stop",
            key="live_use_stop_market",
            disabled=disabled or software_exit_only or not place_stop,
            on_change=persist_current_live_state,
        )

    return LiveExecutionFormValues(
        entry_bandwidth_points=float(entry_bandwidth),
        max_entry_slippage_points=float(max_entry_slippage_points),
        # Hidden/internal knobs — sourced from persisted defaults, not the panel.
        max_entry_slippage_risk_fraction=float(ss.get("live_max_entry_slippage_risk_fraction", 0.25) or 0.25),
        entry_wait_timeout_seconds=float(ss.get("live_entry_wait_timeout_seconds", 10.0) or 10.0),
        price_check_interval_ms=int(ss.get("live_price_check_interval_ms", 75) or 75),
        order_checks_per_second=float(ss.get("live_order_checks_per_second", 2.0) or 2.0),
        entry_order_timeout_seconds=float(entry_order_timeout),
        exit_timeout_seconds=float(ss.get("live_exit_timeout_seconds", 2.0) or 2.0),
        exit_retry_delay_seconds=float(ss.get("live_exit_retry_delay_seconds", 0.25) or 0.25),
        stop_limit_retries_before_market=0 if stop_loss_market_exit else int(stop_limit_retries or 0),
        tick_buffer_points=float(ss.get("live_tick_buffer_points", 0.0) or 0.0),
        software_stop_buffer_points=float(software_stop_buffer),
        max_tick_age_seconds=float(ss.get("live_max_tick_age_seconds", 2.0) or 2.0),
        audit_log_dir=str(ss.get("live_audit_log_dir", "logs/live") or "logs/live"),
        software_exit_only=bool(software_exit_only),
        place_gtt_stop_backup=bool(place_gtt_stop_backup) if software_exit_only else False,
        place_target_order=bool(place_target),
        place_protective_stop=False if software_exit_only else bool(place_stop),
        use_stop_market=bool(use_stop_market),
    )


def _live_chart_controls(mode: TradingMode) -> LiveChartFormValues:
    disabled = mode == TradingMode.BACKTEST
    previous_day_options = [0, 1, 2, 3, 4, 5]
    refresh_options = [15, 30, 60]
    socket_settle_options = [2, 3, 4, 5, 6, 10, 15, 20, 30]
    if st.session_state.get("live_chart_previous_days") not in previous_day_options:
        st.session_state["live_chart_previous_days"] = 0
    if st.session_state.get("live_chart_refresh_seconds") not in refresh_options:
        st.session_state["live_chart_refresh_seconds"] = 30
    if st.session_state.get("live_socket_reconcile_settle_seconds") not in socket_settle_options:
        st.session_state["live_socket_reconcile_settle_seconds"] = 3

    with st.expander("\uf201 Live Chart & Reconciliation", expanded=mode != TradingMode.BACKTEST):
        previous_days = st.selectbox(
            "Chart window",
            previous_day_options,
            format_func=lambda days: "Today" if days == 0 else f"Today + last {days} day{'s' if days > 1 else ''}",
            key="live_chart_previous_days",
            disabled=disabled,
            on_change=persist_current_live_state,
        )
        refresh_seconds = st.selectbox(
            "Chart refresh clock",
            refresh_options,
            format_func=lambda seconds: f"Every {seconds}s",
            key="live_chart_refresh_seconds",
            disabled=disabled,
            on_change=persist_current_live_state,
            help="The chart section refreshes on clock boundaries: 15/30/45/59 for 15s, 30/59 for 30s, and 59 for 60s.",
        )
        execute_instant = st.checkbox(
            "Execute instantly on socket candle",
            key="live_execute_instant",
            disabled=disabled,
            on_change=persist_current_live_state,
            help=(
                "ON: place orders the moment a WebSocket candle closes, using tick-built OHLC "
                "(lowest latency, but the entry can differ slightly from the backtest). "
                "OFF: wait the settle delay below and execute on the official Kite candle (backtest-faithful). "
                "Periodic reconciliation keeps refreshing candles either way."
            ),
        )
        socket_settle = st.selectbox(
            "Socket reconcile settle sec",
            socket_settle_options,
            format_func=lambda seconds: f"{seconds}s",
            key="live_socket_reconcile_settle_seconds",
            disabled=disabled or bool(execute_instant),
            on_change=persist_current_live_state,
            help=(
                "Used only when 'Execute instantly' is OFF. After a WebSocket candle closes, wait this "
                "long before the official Kite reconcile that drives execution (lets the historical API "
                "publish the just-closed candle). The periodic reconcile interval is derived from the timeframe."
            ),
        )
        if disabled:
            st.caption("Backtest mode uses the selected historical date range.")
        else:
            st.caption("Instant/settle/window apply to the next worker start; refresh timing applies to this chart section.")
    return LiveChartFormValues(
        previous_days=int(previous_days),
        refresh_seconds=int(refresh_seconds),
        socket_reconcile_settle_seconds=int(socket_settle),
        execute_instant=bool(execute_instant),
    )


def _persist_values(execution: LiveExecutionFormValues, chart: LiveChartFormValues, mode: TradingMode) -> None:
    live_payload = live_state_values()
    live_payload.update(
        {
            "mode": mode.value,
            **execution.__dict__,
            "chart_previous_days": chart.previous_days,
            "chart_refresh_seconds": chart.refresh_seconds,
            "socket_reconcile_settle_seconds": chart.socket_reconcile_settle_seconds,
            "execute_instant": chart.execute_instant,
        }
    )
    save_live_form_state(live_payload)
