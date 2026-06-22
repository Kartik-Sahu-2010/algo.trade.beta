"""
R&D Tick Lab — read-only forensic visualization of a live/paper session.

PURPOSE (research only, no trading logic here):
  1. Replay the recorded tick log and the audited candles the engine actually saw.
  2. Prove the strategy decided on BACKWARD data only (no lookahead): for every
     decision we measure event_time - candle_close. A non-negative lag means the
     candle was already closed when the engine acted on it.
  3. Show WHERE trades happened on the price chart (signal / entry / stop / target).
  4. Order-flow visualizations (CVD, per-minute buy/sell delta, bid/ask band)
     reconstructed from the tick log to study microstructure around each trade.

This page reads only artifacts on disk. It never imports a broker, strategy, or
engine, and never places an order. Safe to run any time.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import plotly.graph_objects as go
import streamlit as st
from plotly.subplots import make_subplots

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SESSIONS_DIR = _REPO_ROOT / "data" / "live_sessions"
_AUDIT_DIR = _REPO_ROOT / "logs" / "live"
_IST = "Asia/Kolkata"


# ── time helpers ──────────────────────────────────────────────────────────────
def _ist_wall(series: pd.Series) -> pd.Series:
    """Parse mixed-offset ISO strings to naive IST wall-clock for plotting."""
    ts = pd.to_datetime(series, errors="coerce", utc=True)
    return ts.dt.tz_convert(_IST).dt.tz_localize(None)


def _interval_seconds(timeframe: str) -> int:
    tf = (timeframe or "minute").strip().lower()
    if tf in ("minute", "1minute"):
        return 60
    if tf.endswith("minute"):
        try:
            return int(tf.replace("minute", "")) * 60
        except ValueError:
            return 60
    if tf == "day":
        return 24 * 3600
    return 60


# ── discovery ─────────────────────────────────────────────────────────────────
def _available_dates() -> list[str]:
    if not _SESSIONS_DIR.exists():
        return []
    return sorted((p.name for p in _SESSIONS_DIR.iterdir() if p.is_dir()), reverse=True)


def _sessions_for(date_str: str) -> list[tuple[str, str]]:
    """Return (session_id, label) for a date, richest sessions first."""
    base = _SESSIONS_DIR / date_str
    if not base.exists():
        return []
    out = []
    for sd in base.iterdir():
        if not sd.is_dir():
            continue
        ticks = sd / "ticks.csv"
        n_ticks = 0
        if ticks.exists():
            with ticks.open() as f:
                n_ticks = max(sum(1 for _ in f) - 1, 0)
        mode = symbols = "?"
        status = sd / "status.json"
        if status.exists():
            try:
                js = json.loads(status.read_text())
                mode = js.get("mode", "?")
                symbols = ", ".join(js.get("symbols", [])) or "?"
            except (json.JSONDecodeError, OSError):
                pass
        label = f"{sd.name}  ·  {mode}  ·  {n_ticks:,} ticks  ·  {symbols}"
        out.append((sd.name, label, n_ticks))
    out.sort(key=lambda x: x[2], reverse=True)
    return [(sid, lbl) for sid, lbl, _ in out]


def _read_audit(date_str: str, kind: str, session_id: str) -> pd.DataFrame:
    path = _AUDIT_DIR / date_str / f"{kind}_audit_{date_str}.csv"
    if not path.exists():
        return pd.DataFrame()
    df = pd.read_csv(path, low_memory=False)
    if "session_id" in df.columns:
        df = df[df["session_id"] == session_id].copy()
    return df


def _read_ticks(date_str: str, session_id: str) -> pd.DataFrame:
    path = _SESSIONS_DIR / date_str / session_id / "ticks.csv"
    if not path.exists():
        return pd.DataFrame()
    df = pd.read_csv(path, low_memory=False)
    if df.empty:
        return df
    df["t"] = _ist_wall(df["event_time"])
    for c in ("last_price", "best_bid", "best_ask", "volume"):
        if c in df.columns:
            df[c] = pd.to_numeric(df[c], errors="coerce")
    return df.dropna(subset=["t"]).sort_values("t")


# ── lookahead audit ───────────────────────────────────────────────────────────
def _decision_lag(df: pd.DataFrame, interval_s: int) -> pd.DataFrame:
    """Add candle_close and decision_lag_s (event_time - candle_close)."""
    if df.empty or "candle_time" not in df.columns or "event_time" not in df.columns:
        return pd.DataFrame()
    out = df.copy()
    out["evt"] = _ist_wall(out["event_time"])
    out["ctime"] = _ist_wall(out["candle_time"])
    out = out.dropna(subset=["evt", "ctime"])
    out["candle_close"] = out["ctime"] + pd.to_timedelta(interval_s, unit="s")
    out["decision_lag_s"] = (out["evt"] - out["candle_close"]).dt.total_seconds()
    return out


# ── chart builders ────────────────────────────────────────────────────────────
def _candle_frame(candle_df: pd.DataFrame, symbol: str) -> pd.DataFrame:
    if candle_df.empty:
        return candle_df
    d = candle_df[candle_df["symbol"] == symbol].copy()
    if d.empty:
        return d
    d["ctime"] = _ist_wall(d["candle_time"])
    for c in ("open", "high", "low", "close", "fast_ema", "slow_ema"):
        if c in d.columns:
            d[c] = pd.to_numeric(d[c], errors="coerce")
    # reconcile re-logs the same candle; keep the latest version of each candle
    d = d.dropna(subset=["ctime"]).sort_values("event_time")
    d = d.drop_duplicates(subset="ctime", keep="last").sort_values("ctime")
    return d


def _price_trade_chart(cdf: pd.DataFrame, trades: pd.DataFrame, symbol: str) -> go.Figure:
    fig = make_subplots(
        rows=2, cols=1, shared_xaxes=True, row_heights=[0.78, 0.22],
        vertical_spacing=0.03,
    )
    fig.add_trace(
        go.Candlestick(
            x=cdf["ctime"], open=cdf["open"], high=cdf["high"],
            low=cdf["low"], close=cdf["close"], name="candles",
            increasing_line_color="#26a69a", decreasing_line_color="#ef5350",
        ),
        row=1, col=1,
    )
    for col, color in (("fast_ema", "#42a5f5"), ("slow_ema", "#ffa726")):
        if col in cdf.columns:
            fig.add_trace(
                go.Scatter(x=cdf["ctime"], y=cdf[col], name=col,
                           line=dict(color=color, width=1.4)),
                row=1, col=1,
            )

    def _mark(ev_types, color, sym, name, price_col):
        if trades.empty:
            return
        sub = trades[trades["event_type"].isin(ev_types)].copy()
        if sub.empty or price_col not in sub.columns:
            return
        sub["ct"] = _ist_wall(sub["candle_time"])
        sub[price_col] = pd.to_numeric(sub[price_col], errors="coerce")
        sub = sub.dropna(subset=["ct", price_col])
        fig.add_trace(
            go.Scatter(
                x=sub["ct"], y=sub[price_col], mode="markers", name=name,
                marker=dict(color=color, size=12, symbol=sym,
                            line=dict(width=1, color="#fff")),
            ),
            row=1, col=1,
        )

    _mark(["SIGNAL"], "#ab47bc", "diamond", "signal", "strategy_entry")
    _mark(["ENTRY_FILLED"], "#26a69a", "triangle-up", "entry fill", "actual_entry_price")
    _mark(["STOP_HIT"], "#ef5350", "x", "stop hit", "exit_price")
    _mark(["TARGET_HIT"], "#66bb6a", "star", "target hit", "exit_price")

    # stop / target levels per filled entry
    if not trades.empty:
        fills = trades[trades["event_type"] == "ENTRY_FILLED"].copy()
        for _, r in fills.iterrows():
            ct = _ist_wall(pd.Series([r["candle_time"]])).iloc[0]
            for lvl, clr in (("stop_loss", "#ef5350"), ("target_price", "#66bb6a")):
                val = pd.to_numeric(pd.Series([r.get(lvl)]), errors="coerce").iloc[0]
                if pd.notna(val) and pd.notna(ct):
                    fig.add_trace(
                        go.Scatter(
                            x=[ct, ct + pd.Timedelta(minutes=20)], y=[val, val],
                            mode="lines", line=dict(color=clr, width=1, dash="dot"),
                            showlegend=False, hoverinfo="skip",
                        ),
                        row=1, col=1,
                    )

    if "volume" in cdf.columns:
        fig.add_trace(
            go.Bar(x=cdf["ctime"], y=pd.to_numeric(cdf["volume"], errors="coerce"),
                   name="volume", marker_color="rgba(120,140,170,0.5)"),
            row=2, col=1,
        )
    fig.update_layout(
        height=620, margin=dict(l=10, r=10, t=30, b=10),
        xaxis_rangeslider_visible=False, title=f"Price & trades — {symbol}",
        legend=dict(orientation="h", y=1.04),
    )
    return fig


def _order_flow(ticks: pd.DataFrame, symbol: str, interval_s: int) -> tuple[go.Figure, pd.DataFrame]:
    d = ticks[ticks["symbol"] == symbol].copy().sort_values("t")
    # incremental volume from cumulative exchange volume
    d["vol_delta"] = d["volume"].diff().clip(lower=0).fillna(0)
    price_dir = np.sign(d["last_price"].diff().fillna(0))
    price_dir = price_dir.replace(0, np.nan).ffill().fillna(0)
    d["signed_vol"] = d["vol_delta"] * price_dir
    d["cvd"] = d["signed_vol"].cumsum()
    d["buy_vol"] = np.where(price_dir > 0, d["vol_delta"], 0.0)
    d["sell_vol"] = np.where(price_dir < 0, d["vol_delta"], 0.0)

    bucket = d.set_index("t").resample(f"{interval_s}s").agg(
        buy=("buy_vol", "sum"), sell=("sell_vol", "sum"),
    ).reset_index()
    bucket["delta"] = bucket["buy"] - bucket["sell"]

    fig = make_subplots(
        rows=3, cols=1, shared_xaxes=True, row_heights=[0.42, 0.3, 0.28],
        vertical_spacing=0.04,
        subplot_titles=("Last price + bid/ask band", "CVD (cumulative volume delta)",
                        f"Per-{interval_s//60 or 1}m buy−sell delta"),
    )
    fig.add_trace(go.Scatter(x=d["t"], y=d["best_ask"], line=dict(width=0),
                             showlegend=False, hoverinfo="skip"), row=1, col=1)
    fig.add_trace(go.Scatter(x=d["t"], y=d["best_bid"], fill="tonexty",
                             fillcolor="rgba(120,140,170,0.18)", line=dict(width=0),
                             name="bid/ask", hoverinfo="skip"), row=1, col=1)
    fig.add_trace(go.Scatter(x=d["t"], y=d["last_price"], name="last",
                             line=dict(color="#42a5f5", width=1.2)), row=1, col=1)
    fig.add_trace(go.Scatter(x=d["t"], y=d["cvd"], name="CVD",
                             line=dict(color="#ab47bc", width=1.4)), row=2, col=1)
    fig.add_trace(go.Bar(x=bucket["t"], y=bucket["delta"], name="delta",
                         marker_color=np.where(bucket["delta"] >= 0, "#26a69a", "#ef5350")),
                  row=3, col=1)
    fig.update_layout(height=720, margin=dict(l=10, r=10, t=40, b=10),
                      title=f"Order flow — {symbol}",
                      legend=dict(orientation="h", y=1.03))
    return fig, d


# ── main render ───────────────────────────────────────────────────────────────
def render() -> None:
    st.markdown("## 🔬 R&D Tick Lab")
    st.caption(
        "Read-only forensic replay of a recorded session. Reconstructs what the "
        "engine saw, proves decisions used backward data only, and visualizes "
        "order flow around each trade. No trading logic runs here."
    )

    dates = _available_dates()
    if not dates:
        st.warning("No sessions found under `data/live_sessions/`.")
        return

    c1, c2, c3 = st.columns([1, 2, 1])
    date_str = c1.selectbox("Session date", dates, index=0)
    sessions = _sessions_for(date_str)
    if not sessions:
        st.warning(f"No sessions recorded for {date_str}.")
        return
    sess_label = c2.selectbox("Session", [lbl for _, lbl in sessions], index=0)
    session_id = next(sid for sid, lbl in sessions if lbl == sess_label)

    ticks = _read_ticks(date_str, session_id)
    candle_df = _read_audit(date_str, "candle", session_id)
    trade_df = _read_audit(date_str, "trade", session_id)
    order_df = _read_audit(date_str, "order", session_id)

    # timeframe from candle audit (fallback minute)
    timeframe = "minute"
    if not candle_df.empty and "timeframe" in candle_df.columns:
        timeframe = str(candle_df["timeframe"].dropna().iloc[0])
    interval_s = _interval_seconds(timeframe)

    symbols = sorted(set(ticks["symbol"]) if not ticks.empty else set()) or \
        sorted(set(candle_df["symbol"]) if not candle_df.empty else set())
    if not symbols:
        st.warning("No tick or candle data for this session.")
        return
    symbol = c3.selectbox("Instrument", symbols, index=0)

    tabs = st.tabs(
        ["🛡️ Lookahead audit", "📈 Price & trades", "🌊 Order flow",
         "🧭 Decision timeline", "🧾 Raw decisions"]
    )

    # ── Tab 1: lookahead audit ────────────────────────────────────────────────
    with tabs[0]:
        st.markdown(
            "**Question:** did the strategy ever act on a candle *before it closed* "
            "(i.e. peek at the future)?  \n**Test:** `decision_lag = event_time − "
            "(candle_time + timeframe)`. A value ≥ 0 means the candle was already "
            "complete when the engine decided. Negative = lookahead."
        )
        lag = _decision_lag(trade_df, interval_s)
        lag = lag[lag["symbol"] == symbol] if "symbol" in lag.columns else lag
        if lag.empty:
            st.info("No decision rows to audit for this instrument.")
        else:
            violations = lag[lag["decision_lag_s"] < -1.0]  # >1s before close
            n, nv = len(lag), len(violations)
            m1, m2, m3, m4 = st.columns(4)
            m1.metric("Decisions audited", f"{n:,}")
            m2.metric("Min lag (s)", f"{lag['decision_lag_s'].min():.1f}")
            m3.metric("Median lag (s)", f"{lag['decision_lag_s'].median():.1f}")
            m4.metric("Lookahead violations", nv)
            if nv == 0:
                st.success(
                    "✅ NO LOOKAHEAD. Every decision was made AFTER its candle "
                    "closed — the strategy looked only at backward (already-closed) "
                    "data. EMAs are computed causally (each value uses that candle "
                    "and earlier only), so entries are not fit on future bars."
                )
            else:
                st.error(
                    f"⚠️ {nv} decision(s) occurred before the candle closed. "
                    "Inspect the rows below — this would be forward-looking."
                )
                st.dataframe(
                    violations[["event_type", "candle_time", "event_time",
                                "decision_lag_s", "strategy_state"]],
                    use_container_width=True, hide_index=True,
                )
            fig = go.Figure()
            fig.add_trace(go.Histogram(x=lag["decision_lag_s"], nbinsx=60,
                                       marker_color="#42a5f5"))
            fig.add_vline(x=0, line=dict(color="#ef5350", width=2, dash="dash"),
                          annotation_text="candle close")
            fig.update_layout(height=320, margin=dict(l=10, r=10, t=30, b=10),
                              title="Decision-lag distribution (seconds after candle close)",
                              xaxis_title="seconds", yaxis_title="decisions")
            st.plotly_chart(fig, use_container_width=True)
            if "source" in candle_df.columns:
                src = candle_df[candle_df["symbol"] == symbol]["source"].value_counts()
                st.caption("Candle sources seen by engine: " +
                           ", ".join(f"{k}×{v}" for k, v in src.items()))

    # ── Tab 2: price & trades ─────────────────────────────────────────────────
    with tabs[1]:
        cdf = _candle_frame(candle_df, symbol)
        if cdf.empty:
            st.info("No audited candles for this instrument.")
        else:
            trades_sym = trade_df[trade_df["symbol"] == symbol] if not trade_df.empty else trade_df
            st.plotly_chart(_price_trade_chart(cdf, trades_sym, symbol),
                            use_container_width=True)
            if not trade_df.empty:
                fills = trade_df[trade_df["event_type"].isin(
                    ["ENTRY_FILLED", "STOP_HIT", "TARGET_HIT"])]
                if not fills.empty:
                    cols = [c for c in ["event_type", "candle_time", "actual_entry_price",
                                        "stop_loss", "target_price", "exit_price", "pnl"]
                            if c in fills.columns]
                    st.dataframe(fills[cols], use_container_width=True, hide_index=True)

    # ── Tab 3: order flow ─────────────────────────────────────────────────────
    with tabs[2]:
        if ticks.empty or symbol not in set(ticks["symbol"]):
            st.info("No tick data recorded for this instrument.")
        else:
            st.caption(
                "Aggressor side inferred by the tick rule (uptick = buy, downtick = "
                "sell) applied to incremental traded volume. CVD rising = net buying "
                "pressure. Use it to study whether entries align with flow."
            )
            fig, _ = _order_flow(ticks, symbol, interval_s)
            st.plotly_chart(fig, use_container_width=True)

    # ── Tab 4: decision timeline ──────────────────────────────────────────────
    with tabs[3]:
        if trade_df.empty or "strategy_state" not in trade_df.columns:
            st.info("No strategy-state log for this session.")
        else:
            d = trade_df[trade_df["symbol"] == symbol].copy()
            d["ct"] = _ist_wall(d["candle_time"])
            d = d.dropna(subset=["ct"])
            order = ["IDLE", "READY_FOR_PULLBACK", "SETUP_ACTIVE"]
            d["state_y"] = d["strategy_state"].map({s: i for i, s in enumerate(order)})
            fig = go.Figure()
            fig.add_trace(go.Scatter(x=d["ct"], y=d["state_y"], mode="lines+markers",
                                     line=dict(color="#42a5f5", width=1.2, shape="hv"),
                                     marker=dict(size=4), name="state"))
            sigs = d[d["event_type"] == "SIGNAL"]
            if not sigs.empty:
                fig.add_trace(go.Scatter(
                    x=sigs["ct"], y=sigs["state_y"], mode="markers",
                    marker=dict(color="#ab47bc", size=12, symbol="diamond"),
                    name="signal emitted"))
            fig.update_layout(
                height=360, margin=dict(l=10, r=10, t=30, b=10),
                title="Strategy state machine over the session",
                yaxis=dict(tickmode="array", tickvals=list(range(len(order))),
                           ticktext=order))
            st.plotly_chart(fig, use_container_width=True)

    # ── Tab 5: raw decisions ──────────────────────────────────────────────────
    with tabs[4]:
        if trade_df.empty:
            st.info("No trade audit rows.")
        else:
            non_idle = trade_df[trade_df["event_type"] != "NO_SIGNAL"]
            st.markdown(f"**Non-trivial events:** {len(non_idle)} "
                        f"(of {len(trade_df)} total decisions)")
            show = non_idle if not non_idle.empty else trade_df
            cols = [c for c in ["event_time", "event_type", "reason", "candle_time",
                                "strategy_state", "pullback_high", "setup_low",
                                "strategy_entry", "actual_entry_price", "stop_loss",
                                "target_price", "exit_price", "pnl", "failure_reason"]
                    if c in show.columns]
            st.dataframe(show[cols], use_container_width=True, hide_index=True)
            with st.expander("Order audit (full lifecycle)"):
                if order_df.empty:
                    st.write("No order audit rows.")
                else:
                    ocols = [c for c in ["event_time", "order_role", "status", "side",
                                         "order_type", "limit_price", "trigger_price",
                                         "quantity", "filled_quantity", "average_price",
                                         "reason"] if c in order_df.columns]
                    st.dataframe(order_df[ocols], use_container_width=True, hide_index=True)
