"""
Chart builders for the Streamlit dashboard.

Two chart engines are available:
  - Plotly  : build_candlestick_chart() → go.Figure  (classic, feature-rich)
  - LW       : render_lightweight_chart() → None       (TradingView look, renders inline)

Both skip weekends, non-market hours, and holidays so the x-axis is gap-free.
"""
from __future__ import annotations

from typing import Optional

import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots


# ── shared helpers ────────────────────────────────────────────────────────────

_KOLKATA_TZ = "Asia/Kolkata"


def _to_kolkata_wall_time(value: object) -> pd.Timestamp:
    timestamp = pd.Timestamp(value)
    if timestamp.tzinfo is not None:
        return timestamp.tz_convert(_KOLKATA_TZ).tz_localize(None)
    return timestamp


def _to_kolkata_wall_series(series: pd.Series) -> pd.Series:
    timestamps = pd.to_datetime(series)
    if getattr(timestamps.dt, "tz", None) is not None:
        return timestamps.dt.tz_convert(_KOLKATA_TZ).dt.tz_localize(None)
    return timestamps


def _to_lightweight_unix(value: object) -> int:
    timestamp = _to_kolkata_wall_time(value)
    return int(timestamp.value // 10**9)


def _is_intraday(df: pd.DataFrame) -> bool:
    """True if the data has multiple candles per day."""
    if df.empty or "timestamp" not in df.columns:
        return False
    dates = df["timestamp"].dt.date
    return (dates.value_counts() > 1).any()


def _market_rangebreaks(df: pd.DataFrame) -> list[dict]:
    """
    Rangebreaks that eliminate weekends, NSE non-market hours, and holidays.
    Holidays are detected by finding business days that have no data.
    """
    breaks: list[dict] = [dict(bounds=["sat", "mon"])]

    if _is_intraday(df):
        # NSE trades 9:15–15:30; break spans 15:30 → next day 9:15
        breaks.append(dict(bounds=[15.5, 9.25], pattern="hour"))

    if not df.empty:
        ts = df["timestamp"]
        biz_days = pd.bdate_range(ts.min().date(), ts.max().date())
        data_dates = set(ts.dt.date.unique())
        holidays = [str(d.date()) for d in biz_days if d.date() not in data_dates]
        if holidays:
            breaks.append(dict(values=holidays))

    return breaks


# ── Plotly candlestick ────────────────────────────────────────────────────────

def build_candlestick_chart(
    df: pd.DataFrame,
    trades_df: Optional[pd.DataFrame] = None,
    fast_col: str = "ema20",
    slow_col: str = "ema50",
    title: str = "Price Chart",
) -> go.Figure:
    """
    Plotly candlestick with EMAs, volume, and trade markers.
    X-axis is gap-free: weekends, holidays, and non-market hours are skipped.
    """
    df = df.copy()
    df["timestamp"] = _to_kolkata_wall_series(df["timestamp"])

    if trades_df is not None and not trades_df.empty:
        trades_df = trades_df.copy()
        if "entry_time" in trades_df.columns:
            trades_df["entry_time"] = _to_kolkata_wall_series(trades_df["entry_time"])
        if "exit_time" in trades_df.columns:
            trades_df["exit_time"] = _to_kolkata_wall_series(trades_df["exit_time"])

    fig = make_subplots(
        rows=2,
        cols=1,
        shared_xaxes=True,
        row_heights=[0.75, 0.25],
        vertical_spacing=0.04,
        subplot_titles=[title, "Volume"],
    )

    fig.add_trace(
        go.Candlestick(
            x=df["timestamp"],
            open=df["open"],
            high=df["high"],
            low=df["low"],
            close=df["close"],
            name="OHLC",
            increasing_line_color="#26a69a",
            decreasing_line_color="#ef5350",
        ),
        row=1, col=1,
    )

    if fast_col in df.columns:
        fig.add_trace(
            go.Scatter(
                x=df["timestamp"],
                y=df[fast_col],
                name=f"EMA {fast_col.replace('ema', '')}",
                line=dict(color="orange", width=1.5),
                hovertemplate="%{y:.2f}",
            ),
            row=1, col=1,
        )

    if slow_col in df.columns:
        fig.add_trace(
            go.Scatter(
                x=df["timestamp"],
                y=df[slow_col],
                name=f"EMA {slow_col.replace('ema', '')}",
                line=dict(color="royalblue", width=1.5),
                hovertemplate="%{y:.2f}",
            ),
            row=1, col=1,
        )

    colors = [
        "#26a69a" if c >= o else "#ef5350"
        for c, o in zip(df["close"], df["open"])
    ]
    fig.add_trace(
        go.Bar(
            x=df["timestamp"],
            y=df["volume"],
            name="Volume",
            marker_color=colors,
            opacity=0.6,
        ),
        row=2, col=1,
    )

    if trades_df is not None and not trades_df.empty:
        _add_trade_markers(fig, trades_df, df["timestamp"].max() if not df.empty else None)

    rb = _market_rangebreaks(df)
    fig.update_xaxes(rangebreaks=rb, showgrid=False)
    fig.update_layout(
        height=700,
        xaxis_rangeslider_visible=False,
        template="plotly_white",
        legend=dict(orientation="h", y=1.02, x=0),
        margin=dict(l=60, r=20, t=60, b=40),
    )
    return fig


def _add_trade_markers(fig: go.Figure, trades_df: pd.DataFrame, chart_end: object = None) -> None:
    entries = trades_df.dropna(subset=["entry_time", "entry_price"])
    exits = trades_df.dropna(subset=["exit_time", "exit_price"])

    if not entries.empty:
        fig.add_trace(
            go.Scatter(
                x=entries["entry_time"],
                y=entries["entry_price"],
                mode="markers",
                name="Entry",
                marker=dict(symbol="triangle-up", size=12, color="lime"),
                hovertemplate="Entry: %{y:.2f}<br>%{x}",
            ),
            row=1, col=1,
        )
        for _, row in entries.iterrows():
            line_end = row.get("exit_time") if pd.notna(row.get("exit_time")) else chart_end
            if pd.notna(line_end) and pd.notna(row.get("stop_loss")):
                fig.add_shape(
                    type="line",
                    x0=row["entry_time"], x1=line_end,
                    y0=row["stop_loss"], y1=row["stop_loss"],
                    line=dict(color="red", width=1, dash="dash"),
                    row=1, col=1,
                )
            if pd.notna(line_end) and pd.notna(row.get("first_target")):
                fig.add_shape(
                    type="line",
                    x0=row["entry_time"], x1=line_end,
                    y0=row["first_target"], y1=row["first_target"],
                    line=dict(color="orange", width=1, dash="dot"),
                    row=1, col=1,
                )
            if pd.notna(line_end) and pd.notna(row.get("target")):
                fig.add_shape(
                    type="line",
                    x0=row["entry_time"], x1=line_end,
                    y0=row["target"], y1=row["target"],
                    line=dict(color="green", width=1, dash="dash"),
                    row=1, col=1,
                )

    # T1 partial exit — on the candle where the R/2 lot actually filled.
    if "scaled_out" in trades_df.columns and "partial_exit_time" in trades_df.columns:
        partials = trades_df[
            trades_df["scaled_out"].fillna(False).astype(bool)
        ].dropna(subset=["partial_exit_time", "partial_exit_price"])
        if not partials.empty:
            fig.add_trace(
                go.Scatter(
                    x=partials["partial_exit_time"],
                    y=partials["partial_exit_price"],
                    mode="markers",
                    name="T1 exit (R/2)",
                    marker=dict(symbol="triangle-down", size=11, color="orange"),
                    hovertemplate="T1 exit: %{y:.2f}<br>%{x}",
                ),
                row=1, col=1,
            )

    # Time re-bracket markers (no T1 booked): stop→entry (SSL) and target→entry+buffer (STT).
    if "time_breakeven_applied" in trades_df.columns and "time_breakeven_time" in trades_df.columns:
        rebr = trades_df[trades_df["time_breakeven_applied"].fillna(False).astype(bool)]
        ssl = rebr.dropna(subset=["time_breakeven_time", "time_breakeven_stop"])
        if not ssl.empty:
            fig.add_trace(
                go.Scatter(
                    x=ssl["time_breakeven_time"],
                    y=ssl["time_breakeven_stop"],
                    mode="markers",
                    name="SSL (stop→entry)",
                    marker=dict(symbol="circle", size=10, color="magenta"),
                    hovertemplate="SSL: %{y:.2f}<br>%{x}",
                ),
                row=1, col=1,
            )
        if "time_breakeven_target" in rebr.columns:
            stt = rebr.dropna(subset=["time_breakeven_time", "time_breakeven_target"])
            if not stt.empty:
                fig.add_trace(
                    go.Scatter(
                        x=stt["time_breakeven_time"],
                        y=stt["time_breakeven_target"],
                        mode="markers",
                        name="STT (target→entry+buffer)",
                        marker=dict(symbol="circle", size=10, color="darkviolet"),
                        hovertemplate="STT: %{y:.2f}<br>%{x}",
                    ),
                    row=1, col=1,
                )

    if not exits.empty:
        # Land the final marker on the real remaining-lot price, not the blended exit.
        exits = exits.copy()
        if "final_exit_price" in exits.columns:
            exits["_exit_y"] = exits["final_exit_price"].fillna(exits["exit_price"])
        else:
            exits["_exit_y"] = exits["exit_price"]
        win_exits = exits[exits["pnl"] > 0] if "pnl" in exits.columns else exits
        loss_exits = exits[exits["pnl"] <= 0] if "pnl" in exits.columns else pd.DataFrame()

        if not win_exits.empty:
            fig.add_trace(
                go.Scatter(
                    x=win_exits["exit_time"],
                    y=win_exits["_exit_y"],
                    mode="markers",
                    name="Exit (Win)",
                    marker=dict(symbol="triangle-down", size=12, color="cyan"),
                    hovertemplate="Exit: %{y:.2f}<br>%{x}",
                ),
                row=1, col=1,
            )
        if not loss_exits.empty:
            fig.add_trace(
                go.Scatter(
                    x=loss_exits["exit_time"],
                    y=loss_exits["_exit_y"],
                    mode="markers",
                    name="Exit (Loss)",
                    marker=dict(symbol="triangle-down", size=12, color="red"),
                    hovertemplate="Exit: %{y:.2f}<br>%{x}",
                ),
                row=1, col=1,
            )


# ── TradingView lightweight-charts ────────────────────────────────────────────

def render_lightweight_chart(
    df: pd.DataFrame,
    trades_df: Optional[pd.DataFrame] = None,
    fast_col: str = "ema20",
    slow_col: str = "ema50",
    title: str = "Price Chart",
    height: int = 620,
    key: str = "lw_chart",
) -> None:
    """
    Renders a TradingView-style candlestick (white background) with
    per-indicator visibility toggles above the chart.
    """
    import streamlit as st
    from streamlit_lightweight_charts import renderLightweightCharts  # type: ignore

    # ── indicator toggles ────────────────────────────────────────────────────
    has_fast = fast_col in df.columns
    has_slow = slow_col in df.columns
    has_trades = trades_df is not None and not trades_df.empty

    toggle_cols = st.columns(6)
    with toggle_cols[0]:
        show_fast = st.checkbox(
            f"EMA {fast_col.replace('ema', '')}",
            value=True, key=f"{key}_show_fast", disabled=not has_fast,
        )
    with toggle_cols[1]:
        show_slow = st.checkbox(
            f"EMA {slow_col.replace('ema', '')}",
            value=True, key=f"{key}_show_slow", disabled=not has_slow,
        )
    with toggle_cols[2]:
        show_vol = st.checkbox("Volume", value=True, key=f"{key}_show_vol")
    with toggle_cols[3]:
        show_trades = st.checkbox(
            "Trades", value=True, key=f"{key}_show_trades", disabled=not has_trades,
        )
    with toggle_cols[4]:
        show_sl = st.checkbox(
            "Stop Loss", value=True, key=f"{key}_show_sl", disabled=not has_trades,
        )
    with toggle_cols[5]:
        show_target = st.checkbox(
            "Target", value=True, key=f"{key}_show_target", disabled=not has_trades,
        )

    # ── timestamp conversion ─────────────────────────────────────────────────
    df = df.copy()
    df["timestamp"] = _to_kolkata_wall_series(df["timestamp"])

    if trades_df is not None and not trades_df.empty:
        trades_df = trades_df.copy()
        if "entry_time" in trades_df.columns:
            trades_df["entry_time"] = _to_kolkata_wall_series(trades_df["entry_time"])
        if "exit_time" in trades_df.columns:
            trades_df["exit_time"] = _to_kolkata_wall_series(trades_df["exit_time"])
        if "partial_exit_time" in trades_df.columns:
            trades_df["partial_exit_time"] = _to_kolkata_wall_series(trades_df["partial_exit_time"])
        if "time_breakeven_time" in trades_df.columns:
            trades_df["time_breakeven_time"] = _to_kolkata_wall_series(trades_df["time_breakeven_time"])

    df["_t"] = df["timestamp"].apply(_to_lightweight_unix)

    ohlc_list = (
        df[["_t", "open", "high", "low", "close"]]
        .rename(columns={"_t": "time"})
        .to_dict("records")
    )

    vol_list = [
        {
            "time": int(r["_t"]),
            "value": float(r["volume"]),
            "color": "#26a69a55" if r["close"] >= r["open"] else "#ef535055",
        }
        for r in df[["_t", "open", "close", "volume"]].to_dict("records")
    ]

    # ── trade markers ────────────────────────────────────────────────────────
    # SL and Target are shown as small circle markers at the entry candle
    # (avoids the diagonal-line distortion caused by None→0 serialisation).
    markers: list[dict] = []
    if has_trades:
        for _, tr in trades_df.iterrows():
            entry_ok = pd.notna(tr.get("entry_time")) and pd.notna(tr.get("entry_price"))
            exit_ok  = pd.notna(tr.get("exit_time"))  and pd.notna(tr.get("exit_price"))
            sl       = tr.get("stop_loss")
            tgt      = tr.get("target")
            t1       = tr.get("first_target")
            has_t1   = pd.notna(t1)
            pnl      = tr.get("pnl", 0) or 0

            if entry_ok and show_trades:
                markers.append({
                    "time":     _to_lightweight_unix(tr["entry_time"]),
                    "position": "belowBar",
                    "color":    "#2e7d32",
                    "shape":    "arrowUp",
                    "text":     f"B {tr['entry_price']:.0f}",
                    "size":     1,
                })
            # SL dot — positioned belowBar at the same entry candle
            if entry_ok and show_sl and pd.notna(sl):
                markers.append({
                    "time":     _to_lightweight_unix(tr["entry_time"]),
                    "position": "belowBar",
                    "color":    "#e53935",
                    "shape":    "circle",
                    "text":     f"SL {sl:.0f}",
                    "size":     1,
                })
            # First target (R/2) dot — only present with dual-target scale-out
            if entry_ok and show_target and has_t1:
                markers.append({
                    "time":     _to_lightweight_unix(tr["entry_time"]),
                    "position": "aboveBar",
                    "color":    "#fb8c00",
                    "shape":    "circle",
                    "text":     f"T1 {t1:.0f}",
                    "size":     1,
                })
            # Target dot — positioned aboveBar at the same entry candle
            # (labelled T2 when a first/scale-out target is also shown)
            if entry_ok and show_target and pd.notna(tgt):
                markers.append({
                    "time":     _to_lightweight_unix(tr["entry_time"]),
                    "position": "aboveBar",
                    "color":    "#43a047",
                    "shape":    "circle",
                    "text":     f"{'T2' if has_t1 else 'T'} {tgt:.0f}",
                    "size":     1,
                })
            # T1 partial exit — drawn on the candle where the R/2 lot actually filled
            scaled_out   = bool(tr.get("scaled_out"))
            partial_time = tr.get("partial_exit_time")
            partial_px   = tr.get("partial_exit_price")
            partial_pnl  = tr.get("partial_pnl") or 0
            if (
                scaled_out and show_trades
                and pd.notna(partial_time) and pd.notna(partial_px)
            ):
                markers.append({
                    "time":     _to_lightweight_unix(partial_time),
                    "position": "aboveBar",
                    "color":    "#fb8c00",
                    "shape":    "arrowDown",
                    "text":     f"T1 exit {partial_px:.0f} ({partial_pnl:+.0f})",
                    "size":     1,
                })
            # Time re-bracket — on the candle where the time threshold crossed (no T1
            # booked): stop rises to entry (SSL) and target drops to entry + buffer (STT).
            ssl_time   = tr.get("time_breakeven_time")
            ssl_stop   = tr.get("time_breakeven_stop")
            ssl_target = tr.get("time_breakeven_target")
            rebracketed = bool(tr.get("time_breakeven_applied"))
            if show_sl and rebracketed and pd.notna(ssl_time) and pd.notna(ssl_stop):
                markers.append({
                    "time":     _to_lightweight_unix(ssl_time),
                    "position": "belowBar",
                    "color":    "#8e24aa",
                    "shape":    "circle",
                    "text":     f"SSL {ssl_stop:.0f}",
                    "size":     1,
                })
            if show_target and rebracketed and pd.notna(ssl_time) and pd.notna(ssl_target):
                markers.append({
                    "time":     _to_lightweight_unix(ssl_time),
                    "position": "aboveBar",
                    "color":    "#8e24aa",
                    "shape":    "circle",
                    "text":     f"STT {ssl_target:.0f}",
                    "size":     1,
                })
            # Final exit — the remaining lot, on its own candle at the real leg price.
            if exit_ok and show_trades:
                exit_reason = str(tr.get("exit_reason") or "")
                # The remaining lot's PnL = total minus the partial already booked,
                # so the T1 and final markers add up to the trade's total PnL.
                final_pnl = pnl - (partial_pnl if scaled_out else 0)
                final_px = tr.get("final_exit_price")
                if pd.isna(final_px):
                    final_px = tr["exit_price"]
                if exit_reason == "FORCE_EXIT":
                    label, color = "FE exit", "#ff6f00"
                elif exit_reason == "STOP_LOSS":
                    label, color = "SL exit", "#c62828"
                elif exit_reason == "BREAKEVEN":
                    label, color = "BE exit", "#fbc02d"
                elif exit_reason == "TARGET":
                    label = ("T2 exit" if has_t1 else "T exit")
                    color = "#1565c0"
                else:
                    label, color = "Exit", ("#1565c0" if final_pnl > 0 else "#c62828")
                markers.append({
                    "time":     _to_lightweight_unix(tr["exit_time"]),
                    "position": "aboveBar",
                    "color":    color,
                    "shape":    "arrowDown",
                    "text":     f"{label} {final_px:.0f} ({final_pnl:+.0f})",
                    "size":     1,
                })
        markers.sort(key=lambda m: m["time"])

    # SL / Target line series removed — replaced by circle markers above.
    sl_data: list[dict] = []
    target_data: list[dict] = []

    # ── build series ─────────────────────────────────────────────────────────
    candle_series: dict = {
        "type": "Candlestick",
        "data": ohlc_list,
        "options": {
            "upColor": "#26a69a",
            "downColor": "#ef5350",
            "borderVisible": False,
            "wickUpColor": "#26a69a",
            "wickDownColor": "#ef5350",
        },
    }
    if markers:
        candle_series["markers"] = markers

    series: list[dict] = [candle_series]

    if has_fast and show_fast:
        ema_f = (
            df[["_t", fast_col]].dropna()
            .rename(columns={"_t": "time", fast_col: "value"})
        )
        series.append({
            "type": "Line",
            "data": ema_f.to_dict("records"),
            "options": {
                "color": "#e65100",
                "lineWidth": 1,
                "priceLineVisible": False,
                "lastValueVisible": True,
                "title": f"EMA{fast_col.replace('ema', '')}",
            },
        })

    if has_slow and show_slow:
        ema_s = (
            df[["_t", slow_col]].dropna()
            .rename(columns={"_t": "time", slow_col: "value"})
        )
        series.append({
            "type": "Line",
            "data": ema_s.to_dict("records"),
            "options": {
                "color": "#1565c0",
                "lineWidth": 1,
                "priceLineVisible": False,
                "lastValueVisible": True,
                "title": f"EMA{slow_col.replace('ema', '')}",
            },
        })

    # ── chart theme (white background) ───────────────────────────────────────
    _BG     = "#ffffff"
    _TEXT   = "#333333"
    _GRID   = "rgba(0,0,0,0.06)"
    _BORDER = "rgba(0,0,0,0.15)"

    main_chart: dict = {
        "height": height,
        "layout": {
            "background": {"type": "solid", "color": _BG},
            "textColor": _TEXT,
            "fontSize": 12,
        },
        "grid": {
            "vertLines": {"color": _GRID},
            "horzLines": {"color": _GRID},
        },
        "crosshair": {"mode": 1},
        "rightPriceScale": {
            "borderColor": _BORDER,
            "scaleMargins": {"top": 0.08, "bottom": 0.05},
        },
        "timeScale": {
            "borderColor": _BORDER,
            "timeVisible": True,
            "secondsVisible": False,
            "fixLeftEdge": True,
            "fixRightEdge": True,
            "barSpacing": 6,
        },
        "watermark": {
            "visible": True,
            "fontSize": 14,
            "horzAlign": "left",
            "vertAlign": "top",
            "color": "rgba(0,0,0,0.06)",
            "text": title,
        },
    }

    charts_payload: list[dict] = [{"chart": main_chart, "series": series}]

    if show_vol:
        charts_payload.append({
            "chart": {
                "height": 110,
                "layout": {
                    "background": {"type": "solid", "color": _BG},
                    "textColor": _TEXT,
                },
                "grid": {
                    "vertLines": {"color": _GRID},
                    "horzLines": {"color": _GRID},
                },
                "timeScale": {
                    "borderColor": _BORDER,
                    "timeVisible": True,
                    "secondsVisible": False,
                },
                "rightPriceScale": {"borderColor": _BORDER},
            },
            "series": [
                {
                    "type": "Histogram",
                    "data": vol_list,
                    "options": {
                        "priceFormat": {"type": "volume"},
                        "priceScaleId": "vol",
                    },
                    "priceScale": {
                        "scaleMargins": {"top": 0.1, "bottom": 0},
                        "alignLabels": False,
                    },
                }
            ],
        })

    renderLightweightCharts(charts_payload, key=key)


# ── equity / drawdown / daily PnL ─────────────────────────────────────────────

def build_equity_curve(equity_df: pd.DataFrame, trades_df: Optional[pd.DataFrame] = None) -> go.Figure:
    fig = go.Figure()
    fig.add_trace(
        go.Scatter(
            x=equity_df["timestamp"],
            y=equity_df["equity"],
            fill="tozeroy",
            fillcolor="rgba(38,166,154,0.15)",
            line=dict(color="#26a69a", width=2),
            name="Equity",
        )
    )
    net_equity = _build_net_equity_curve(trades_df)
    if not net_equity.empty:
        fig.add_trace(
            go.Scatter(
                x=net_equity["timestamp"],
                y=net_equity["net_equity"],
                line=dict(color="#6f42c1", width=2),
                name="Net Profit After Costs",
                hovertemplate="%{x}<br>Net: ₹%{y:,.0f}<extra></extra>",
            )
        )
    fig.update_layout(
        title="Equity Curve",
        template="plotly_white",
        height=300,
        legend=dict(orientation="h", y=1.02, x=0),
        margin=dict(l=60, r=20, t=40, b=40),
    )
    return fig


def _build_net_equity_curve(trades_df: Optional[pd.DataFrame]) -> pd.DataFrame:
    required = {"entry_price", "exit_price", "quantity", "pnl", "exit_time"}
    if trades_df is None or trades_df.empty or not required.issubset(trades_df.columns):
        return pd.DataFrame(columns=["timestamp", "net_equity"])

    closed = trades_df.dropna(subset=list(required)).copy()
    if closed.empty:
        return pd.DataFrame(columns=["timestamp", "net_equity"])

    closed["timestamp"] = pd.to_datetime(closed["exit_time"])
    closed["cost"] = _estimate_trade_cost_series(closed)
    closed["net_pnl"] = closed["pnl"].astype(float) - closed["cost"]
    closed = closed.sort_values("timestamp")
    closed["net_equity"] = closed["net_pnl"].cumsum()
    return closed[["timestamp", "net_equity"]]


def _estimate_trade_cost_series(trades_df: pd.DataFrame) -> pd.Series:
    entry_turnover = trades_df["entry_price"].astype(float) * trades_df["quantity"].astype(float)
    exit_turnover = trades_df["exit_price"].astype(float) * trades_df["quantity"].astype(float)
    turnover = entry_turnover + exit_turnover

    brokerage = 40.0
    stt = exit_turnover * 0.001
    transaction_charges = turnover * 0.0003503
    sebi = turnover * 0.000001
    stamp = entry_turnover * 0.00003
    gst = 0.18 * (brokerage + transaction_charges + sebi)
    return brokerage + stt + transaction_charges + sebi + stamp + gst


def build_drawdown_chart(drawdown_df: pd.DataFrame) -> go.Figure:
    fig = go.Figure()
    fig.add_trace(
        go.Scatter(
            x=drawdown_df["timestamp"],
            y=-drawdown_df["drawdown"],
            fill="tozeroy",
            fillcolor="rgba(239,83,80,0.2)",
            line=dict(color="#ef5350", width=2),
            name="Drawdown",
        )
    )
    fig.update_layout(
        title="Drawdown",
        template="plotly_white",
        height=250,
        margin=dict(l=60, r=20, t=40, b=40),
    )
    return fig


def build_daily_pnl_chart(
    daily_pnl_df: pd.DataFrame,
    trades_df: Optional[pd.DataFrame] = None,
) -> go.Figure:
    plot_df = daily_pnl_df.copy()
    plot_df["date"] = plot_df["date"].astype(str)
    plot_df["pnl"] = plot_df["pnl"].astype(float)

    net_daily = _build_daily_net_pnl(trades_df)
    if not net_daily.empty:
        plot_df = plot_df.merge(net_daily, on="date", how="outer").fillna(0.0)
        plot_df = plot_df.sort_values("date")

    gross_colors = ["#26a69a" if pnl >= 0 else "#ef5350" for pnl in plot_df["pnl"]]
    fig = go.Figure()
    fig.add_trace(
        go.Bar(
            x=plot_df["date"],
            y=plot_df["pnl"],
            marker_color=gross_colors,
            name="Daily P&L",
            hovertemplate="%{x}<br>Gross: ₹%{y:,.0f}<extra></extra>",
        )
    )
    if "net_pnl" in plot_df.columns:
        net_colors = ["#6f42c1" if pnl >= 0 else "#b42318" for pnl in plot_df["net_pnl"]]
        fig.add_trace(
            go.Bar(
                x=plot_df["date"],
                y=plot_df["net_pnl"],
                marker_color=net_colors,
                name="Daily Net P&L",
                hovertemplate="%{x}<br>Net: ₹%{y:,.0f}<extra></extra>",
            )
        )
    fig.update_layout(
        title="Daily P&L",
        template="plotly_white",
        height=250,
        barmode="group",
        legend=dict(orientation="h", y=1.02, x=0),
        margin=dict(l=60, r=20, t=40, b=40),
    )
    return fig


def _build_daily_net_pnl(trades_df: Optional[pd.DataFrame]) -> pd.DataFrame:
    required = {"entry_price", "exit_price", "quantity", "pnl", "exit_time"}
    if trades_df is None or trades_df.empty or not required.issubset(trades_df.columns):
        return pd.DataFrame(columns=["date", "net_pnl"])

    closed = trades_df.dropna(subset=list(required)).copy()
    if closed.empty:
        return pd.DataFrame(columns=["date", "net_pnl"])

    closed["exit_time"] = _to_kolkata_wall_series(closed["exit_time"])
    closed["date"] = closed["exit_time"].dt.date.astype(str)
    closed["cost"] = _estimate_trade_cost_series(closed)
    closed["net_pnl"] = closed["pnl"].astype(float) - closed["cost"]
    return closed.groupby("date", as_index=False)["net_pnl"].sum()


def build_daily_points_chart(trades_df: pd.DataFrame) -> go.Figure:
    if trades_df.empty:
        return go.Figure()

    required = {"entry_price", "exit_price", "exit_time"}
    if not required.issubset(trades_df.columns):
        return go.Figure()

    df = trades_df.dropna(subset=["entry_price", "exit_price", "exit_time"]).copy()
    if df.empty:
        return go.Figure()

    df["date"] = pd.to_datetime(df["exit_time"]).dt.date.astype(str)

    if "side" in df.columns:
        side_text = df["side"].astype(str).str.upper()
        sell_mask = side_text.str.contains("SELL", na=False)
    else:
        sell_mask = pd.Series(False, index=df.index)

    buy_points = df["exit_price"].astype(float) - df["entry_price"].astype(float)
    sell_points = df["entry_price"].astype(float) - df["exit_price"].astype(float)
    df["points"] = buy_points.where(~sell_mask, sell_points)
    df["positive_points"] = df["points"].clip(lower=0)
    df["negative_points"] = df["points"].clip(upper=0)
    daily = df.groupby("date", as_index=False)[["positive_points", "negative_points"]].sum()

    fig = go.Figure()
    fig.add_trace(
        go.Bar(
            x=daily["date"],
            y=daily["positive_points"],
            marker_color="#28a745",
            name="Positive Points",
            hovertemplate="%{x}<br>Positive: %{y:.2f} pts<extra></extra>",
        )
    )
    fig.add_trace(
        go.Bar(
            x=daily["date"],
            y=daily["negative_points"],
            marker_color="#dc3545",
            name="Negative Points",
            hovertemplate="%{x}<br>Negative: %{y:.2f} pts<extra></extra>",
        )
    )
    fig.update_layout(
        title="Daily Trade Points Movement",
        template="plotly_white",
        height=250,
        margin=dict(l=60, r=20, t=40, b=40),
        barmode="relative",
        yaxis_title="Points",
    )
    return fig


def build_daily_trade_count_chart(trades_df: pd.DataFrame) -> go.Figure:
    required = {"exit_time", "pnl"}
    if trades_df.empty or not required.issubset(trades_df.columns):
        return go.Figure()

    df = trades_df.dropna(subset=["exit_time", "pnl"]).copy()
    if df.empty:
        return go.Figure()

    df["date"] = _to_kolkata_wall_series(df["exit_time"]).dt.date.astype(str)
    df["pnl"] = df["pnl"].astype(float)
    df["wins"] = (df["pnl"] > 0).astype(int)
    df["losses"] = (df["pnl"] < 0).astype(int)
    df["flat"] = (df["pnl"] == 0).astype(int)
    daily = (
        df.groupby("date", as_index=False)
        .agg(wins=("wins", "sum"), losses=("losses", "sum"), flat=("flat", "sum"))
    )
    daily["total"] = daily["wins"] + daily["losses"] + daily["flat"]

    fig = go.Figure()
    fig.add_trace(
        go.Bar(
            x=daily["date"],
            y=daily["wins"],
            marker_color="#28a745",
            name="Wins",
            hovertemplate="%{x}<br>Wins: %{y}<extra></extra>",
        )
    )
    fig.add_trace(
        go.Bar(
            x=daily["date"],
            y=daily["losses"],
            marker_color="#dc3545",
            name="Losses",
            hovertemplate="%{x}<br>Losses: %{y}<extra></extra>",
        )
    )
    if daily["flat"].sum() > 0:
        fig.add_trace(
            go.Bar(
                x=daily["date"],
                y=daily["flat"],
                marker_color="#667085",
                name="Flat",
                hovertemplate="%{x}<br>Flat: %{y}<extra></extra>",
            )
        )
    fig.add_trace(
        go.Scatter(
            x=daily["date"],
            y=daily["total"],
            mode="lines+markers+text",
            line=dict(color="#6f42c1", width=2),
            marker=dict(size=7),
            text=daily["total"],
            textposition="top center",
            name="Total Trades",
            hovertemplate="%{x}<br>Total trades: %{y}<extra></extra>",
        )
    )
    fig.update_layout(
        title="Daily Trades: Total, Wins & Losses",
        template="plotly_white",
        height=250,
        margin=dict(l=60, r=20, t=40, b=40),
        barmode="stack",
        yaxis_title="Trades",
    )
    return fig


def build_hourly_pnl_heatmap(trades_df: pd.DataFrame) -> go.Figure:
    required = {"exit_time", "pnl"}
    if trades_df.empty or not required.issubset(trades_df.columns):
        return go.Figure()

    df = trades_df.dropna(subset=["exit_time", "pnl"]).copy()
    if df.empty:
        return go.Figure()

    exit_time = _to_kolkata_wall_series(df["exit_time"])
    df["date"] = exit_time.dt.date.astype(str)
    df["hour"] = exit_time.dt.hour.map(lambda hour: f"{hour:02d}:00")
    df["pnl"] = df["pnl"].astype(float)

    heatmap = (
        df.pivot_table(index="date", columns="hour", values="pnl", aggfunc="sum", fill_value=0.0)
        .sort_index()
        .sort_index(axis=1)
    )

    fig = go.Figure(
        go.Heatmap(
            x=heatmap.columns,
            y=heatmap.index,
            z=heatmap.values,
            colorscale=[[0, "#dc3545"], [0.5, "#ffffff"], [1, "#28a745"]],
            zmid=0,
            colorbar=dict(title="P&L"),
            hovertemplate="%{y}<br>%{x}<br>P&L: ₹%{z:,.0f}<extra></extra>",
        )
    )
    fig.update_layout(
        title="Hourly P&L Heatmap",
        template="plotly_white",
        height=300,
        margin=dict(l=70, r=20, t=40, b=40),
        xaxis_title="Kolkata Hour",
        yaxis_title="Trading Day",
    )
    return fig
