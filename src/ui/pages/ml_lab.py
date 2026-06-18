"""
ML Lab — a self-contained machine-learning research page.

This page is fully independent of the Backtest / Live / Strategy pages and does
not change any existing behaviour. It trains a panel of classifiers to predict,
from scratch, whether a long setup on a NIFTY option contract will hit its 1:3
target before its stop, then reports out-of-sample accuracy and trading metrics
(P&L, win rate, Sharpe, drawdown) for each model.

All model logic lives in ``src/ml`` — this file only collects input and renders.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

import numpy as np
import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from src.ml.contracts import discover_option_contracts, load_contract_frame
from src.ml.dataset import LabelParams, build_dataset
from src.ml.models import MODEL_CATALOG, SplitConfig, ModelResult, run_models
from src.ml import trade_sim
from src.data.resampler import resample_ohlcv
from src.ui.components.charts import _to_kolkata_wall_series

_STATE_KEY = "ml_lab_run"


# ──────────────────────────────────────────────────────────────────────────────
# Helpers
# ──────────────────────────────────────────────────────────────────────────────
def _money(points: float, lot: int, qty: int) -> float:
    return float(points) * lot * qty


def _fmt_money(value: float) -> str:
    sign = "-" if value < 0 else ""
    return f"{sign}₹{abs(value):,.0f}"


def _hero() -> None:
    st.html(
        """
        <div class="backtest-hero">
          <span class="backtest-hero-icon"><i class="fa-solid fa-robot"></i></span>
          <div>
            <h1>ML Lab</h1>
            <p>From-scratch ML on NIFTY options — predict which 1:3 long setups
            win, out-of-sample. Pick from 8 paper-backed models.</p>
          </div>
        </div>
        """
    )


def _disclaimer() -> None:
    st.warning(
        "**Research only — not a profit guarantee.** Every number below the "
        "leaderboard is **out-of-sample** (a held-out test period the models "
        "never saw during training or threshold tuning). A large *train − test* "
        "gap means the model is overfitting; trust the **test** column, not the "
        "train column. Options decay fast and this cache spans a short window, "
        "so treat results as a methodology demo, retrained as you gather data.",
        icon="🔬",
    )


# ──────────────────────────────────────────────────────────────────────────────
# Sidebar controls
# ──────────────────────────────────────────────────────────────────────────────
def _sidebar() -> dict:
    st.sidebar.html(
        """
        <div class="sidebar-panel-title">
          <i class="fa-solid fa-robot"></i>
          <div><strong>ML Lab</strong><span>Model Training</span></div>
        </div>
        """
    )

    with st.sidebar:
        timeframe_label = st.radio(
            "Timeframe", ["1 minute", "3 minute"], index=0, horizontal=True,
            help="3-minute candles are resampled from the 1-minute cache.",
        )
        timeframe = "minute" if timeframe_label == "1 minute" else "3minute"

        entry_filter = st.selectbox(
            "Entry candidates", ["breakout", "momentum", "all"], index=0,
            help="breakout = new N-bar high (best signal); momentum = bullish "
            "candle above fast EMA; all = every candle (noisy).",
        )

        rr = st.number_input("Risk:Reward (1:R)", min_value=1.0, max_value=10.0, value=3.0, step=0.5)

        with st.expander("Setup & labelling"):
            swing_window = st.slider("Stop swing window (bars)", 2, 20, 5)
            breakout_lookback = st.slider("Breakout lookback (bars)", 3, 30, 10)
            force_h = st.slider("Force-exit hour", 9, 15, 15)
            force_m = st.slider("Force-exit minute", 0, 59, 15)

        with st.expander("Data & split"):
            max_contracts = st.slider("Max contracts", 5, 120, 60, step=5)
            train_frac = st.slider("Train fraction", 0.4, 0.8, 0.6, step=0.05)
            val_frac = st.slider("Validation fraction", 0.1, 0.4, 0.2, step=0.05)

        with st.expander("Position sizing (₹)"):
            lot = st.number_input("Lot size", min_value=1, max_value=10000, value=75)
            qty = st.number_input("Lots", min_value=1, max_value=100, value=1)

        st.markdown("**Models**")
        core = [k for k, s in MODEL_CATALOG.items() if s.category == "Core ML"]
        trad = [k for k, s in MODEL_CATALOG.items() if s.category == "Famous Trading"]
        selected: list[str] = []
        st.caption("Core ML")
        for k in core:
            if st.checkbox(MODEL_CATALOG[k].name, value=True, key=f"ml_sel_{k}"):
                selected.append(k)
        st.caption("Famous Trading Models")
        for k in trad:
            if st.checkbox(MODEL_CATALOG[k].name, value=True, key=f"ml_sel_{k}"):
                selected.append(k)

        run = st.button("Train models", type="primary", use_container_width=True)

    return {
        "timeframe": timeframe, "entry_filter": entry_filter, "rr": rr,
        "swing_window": swing_window, "breakout_lookback": breakout_lookback,
        "force_h": force_h, "force_m": force_m, "max_contracts": max_contracts,
        "train_frac": train_frac, "val_frac": val_frac,
        "lot": int(lot), "qty": int(qty), "models": selected, "run": run,
    }


# ──────────────────────────────────────────────────────────────────────────────
# Training
# ──────────────────────────────────────────────────────────────────────────────
def _train(cfg: dict) -> None:
    if not cfg["models"]:
        st.error("Select at least one model.")
        return

    params = LabelParams(
        timeframe=cfg["timeframe"], rr=cfg["rr"], swing_window=cfg["swing_window"],
        force_exit_hour=cfg["force_h"], force_exit_minute=cfg["force_m"],
        entry_filter=cfg["entry_filter"], breakout_lookback=cfg["breakout_lookback"],
    )

    with st.status("Training pipeline…", expanded=True) as status:
        st.write("Discovering cached NIFTY option contracts…")
        contracts = discover_option_contracts(underlying="NIFTY")
        if not contracts:
            status.update(label="No option contracts found", state="error")
            st.error("No cached NIFTY option contracts found in data/cache.")
            return
        contracts = contracts[: cfg["max_contracts"]]
        st.write(f"Using **{len(contracts)}** contracts.")

        prog = st.progress(0.0, text="Building features & labels…")
        build_dataset_cb = lambda done, total: prog.progress(done / total, text=f"Features & labels… {done}/{total}")
        ds = build_dataset(contracts, params, progress_cb=build_dataset_cb)
        if ds.empty or ds["date"].nunique() < 3:
            status.update(label="Not enough data", state="error")
            st.error("Not enough labelled data to form a 3-way time split. Widen entry candidates or add data.")
            return
        st.write(f"Dataset: **{len(ds):,}** samples across **{ds['date'].nunique()}** trading days "
                 f"(base win-rate {ds['y'].mean():.1%}).")

        mprog = st.progress(0.0, text="Training models…")
        def model_cb(done, total, name):
            mprog.progress(done / total, text=f"Training {name} ({done}/{total})…")
        results, splits = run_models(
            ds, cfg["models"], SplitConfig(cfg["train_frac"], cfg["val_frac"]), progress_cb=model_cb
        )
        status.update(label=f"Trained {len(results)} models", state="complete")

    st.session_state[_STATE_KEY] = {
        "results": results, "splits": splits, "params": params,
        "contracts": {c.token: c for c in contracts},
        "lot": cfg["lot"], "qty": cfg["qty"],
        "dataset_summary": {
            "samples": len(ds), "days": int(ds["date"].nunique()),
            "contracts": int(ds["token"].nunique()), "base_wr": float(ds["y"].mean()),
            "train": len(splits["train"]), "val": len(splits["val"]), "test": len(splits["test"]),
            "test_days": int(splits["test"]["date"].nunique()),
        },
    }


# ──────────────────────────────────────────────────────────────────────────────
# Leaderboard
# ──────────────────────────────────────────────────────────────────────────────
def _leaderboard_df(results: dict[str, ModelResult], lot: int, qty: int) -> pd.DataFrame:
    rows = []
    for r in results.values():
        te_c, te_t = r.classification["test"], r.trading["test"]
        val_t = r.trading["val"]
        rows.append({
            "key": r.key, "Model": r.name, "Group": r.category, "Paper": r.paper,
            "Test AUC": te_c["auc"], "Test Acc": te_c["accuracy"],
            "Overfit gap": r.overfit_gap,
            "Val expectancy": val_t["expectancy"],
            "Test trades": te_t["n_trades"],
            "Test P&L": _money(te_t["total_points"], lot, qty),
            "Test win%": te_t["win_rate"] * 100,
            "Sharpe": te_t["sharpe"],
            "Max DD": _money(te_t["max_drawdown_points"], lot, qty),
            "PF": te_t["profit_factor"],
        })
    df = pd.DataFrame(rows)
    # Rank the "top 4" by validation expectancy (selection never uses test).
    df = df.sort_values("Val expectancy", ascending=False).reset_index(drop=True)
    df["Top 4"] = ["⭐" if i < 4 else "" for i in range(len(df))]
    return df


def _render_leaderboard(state: dict) -> None:
    results, lot, qty = state["results"], state["lot"], state["qty"]
    df = _leaderboard_df(results, lot, qty)

    s = state["dataset_summary"]
    c = st.columns(5)
    c[0].metric("Samples", f"{s['samples']:,}")
    c[1].metric("Contracts", s["contracts"])
    c[2].metric("Trading days", s["days"])
    c[3].metric("Base win-rate", f"{s['base_wr']:.1%}")
    c[4].metric("Test days", s["test_days"])
    st.caption(
        f"Chronological split (whole days, no leakage) — train {s['train']:,} · "
        f"val {s['val']:,} · test {s['test']:,} samples. ⭐ = top 4 by validation expectancy."
    )

    show = df[[
        "Top 4", "Model", "Group", "Test AUC", "Test Acc", "Overfit gap",
        "Test trades", "Test P&L", "Test win%", "Sharpe", "Max DD", "PF", "Paper",
    ]]
    st.dataframe(
        show, hide_index=True, use_container_width=True,
        column_config={
            "Test AUC": st.column_config.NumberColumn(format="%.3f"),
            "Test Acc": st.column_config.NumberColumn(format="%.3f"),
            "Overfit gap": st.column_config.NumberColumn(format="%+.3f", help="train AUC − test AUC; smaller is better"),
            "Test P&L": st.column_config.NumberColumn(format="₹%.0f"),
            "Test win%": st.column_config.NumberColumn(format="%.1f%%"),
            "Sharpe": st.column_config.NumberColumn(format="%.2f"),
            "Max DD": st.column_config.NumberColumn(format="₹%.0f"),
            "PF": st.column_config.NumberColumn(format="%.2f"),
        },
    )
    return df


# ──────────────────────────────────────────────────────────────────────────────
# Model detail
# ──────────────────────────────────────────────────────────────────────────────
def _render_model_detail(state: dict, leaderboard: pd.DataFrame) -> None:
    results, lot, qty = state["results"], state["lot"], state["qty"]

    order = leaderboard["key"].tolist()
    chosen = st.selectbox(
        "Inspect model", order,
        format_func=lambda k: f"{'⭐ ' if k in order[:4] else ''}{results[k].name}",
    )
    r = results[chosen]

    st.markdown(f"#### {r.name} &nbsp; <span class='badge-ok'>{r.category}</span>", unsafe_allow_html=True)
    st.caption(f"Reference: {r.paper} · decision threshold {r.threshold:.2f} · trained in {r.train_seconds:.1f}s")

    te = r.trading["test"]
    cards = st.columns(6)
    cards[0].metric("Test accuracy", f"{r.classification['test']['accuracy']:.1%}")
    cards[1].metric("Test P&L", _fmt_money(_money(te["total_points"], lot, qty)))
    cards[2].metric("Win rate", f"{te['win_rate']:.1%}")
    cards[3].metric("Sharpe", f"{te['sharpe']:.2f}")
    cards[4].metric("Max drawdown", _fmt_money(_money(te["max_drawdown_points"], lot, qty)))
    pf = te["profit_factor"]
    cards[5].metric("Profit factor", "∞" if pf == float("inf") else f"{pf:.2f}")

    # Overfit panel: train vs val vs test
    st.markdown("**Generalisation (accuracy / AUC across splits)**")
    gen_rows = []
    for split in ("train", "val", "test"):
        cc = r.classification[split]
        gen_rows.append({"Split": split.title(), "Accuracy": cc["accuracy"], "AUC": cc["auc"],
                         "Precision": cc["precision"], "Recall": cc["recall"]})
    st.dataframe(
        pd.DataFrame(gen_rows), hide_index=True, use_container_width=True,
        column_config={c: st.column_config.NumberColumn(format="%.3f")
                       for c in ("Accuracy", "AUC", "Precision", "Recall")},
    )

    left, right = st.columns([3, 2])
    with left:
        _render_equity(r, lot, qty)
    with right:
        _render_importances(r)

    _render_trade_chart(state, r)


def _render_equity(r: ModelResult, lot: int, qty: int) -> None:
    trades = r.test_trades
    if trades.empty:
        st.info("No test trades taken at the tuned threshold.")
        return
    eq = trades.sort_values("timestamp").copy()
    eq["equity"] = eq["pnl_per_unit"].cumsum() * lot * qty
    eq["peak"] = eq["equity"].cummax()
    eq["dd"] = eq["equity"] - eq["peak"]
    x = _to_kolkata_wall_series(eq["timestamp"])

    fig = go.Figure()
    fig.add_trace(go.Scatter(x=x, y=eq["equity"], fill="tozeroy",
                             fillcolor="rgba(38,166,154,0.15)", line=dict(color="#26a69a", width=2),
                             name="Equity (₹)"))
    fig.add_trace(go.Scatter(x=x, y=eq["dd"], line=dict(color="#ef5350", width=1),
                             name="Drawdown (₹)", yaxis="y2"))
    fig.update_layout(
        title="Test equity & drawdown", template="plotly_white", height=320,
        margin=dict(l=50, r=50, t=40, b=30), legend=dict(orientation="h", y=1.02, x=0),
        yaxis2=dict(overlaying="y", side="right", showgrid=False),
    )
    st.plotly_chart(fig, use_container_width=True)


def _render_importances(r: ModelResult) -> None:
    if r.importances is None or r.importances.empty:
        st.info("This model does not expose feature importances.")
        return
    imp = r.importances.head(10)[::-1]
    fig = go.Figure(go.Bar(x=imp.values, y=imp.index, orientation="h", marker_color="#6f42c1"))
    fig.update_layout(title="Top features", template="plotly_white", height=320,
                      margin=dict(l=10, r=10, t=40, b=30))
    st.plotly_chart(fig, use_container_width=True)


# ──────────────────────────────────────────────────────────────────────────────
# Candle chart of one approved trade (entry / stop / target @ 1:3)
# ──────────────────────────────────────────────────────────────────────────────
def _render_trade_chart(state: dict, r: ModelResult) -> None:
    trades = r.test_trades
    st.markdown("**Trade chart — entry / stop / target (1:R)**")
    if trades.empty:
        st.info("No approved test trades to chart.")
        return

    labels = [
        f"{i+1}. {row.contract} @ {pd.Timestamp(row.timestamp).tz_convert('Asia/Kolkata'):%d-%b %H:%M}"
        f"  ({row.exit_reason}, {row.pnl_per_unit:+.1f} pts)"
        for i, row in trades.reset_index(drop=True).iterrows()
    ]
    pick = st.selectbox("Approved trade", range(len(labels)), format_func=lambda i: labels[i])
    trade = trades.reset_index(drop=True).iloc[pick]

    contract = state["contracts"].get(int(trade["token"]))
    if contract is None:
        st.warning("Contract price data unavailable for this trade.")
        return

    frame = load_contract_frame(contract)
    if state["params"].timeframe != "minute":
        frame = resample_ohlcv(frame, state["params"].timeframe)

    day = pd.Timestamp(trade["timestamp"]).tz_convert("Asia/Kolkata").date()
    local_ts = frame["timestamp"].dt.tz_convert("Asia/Kolkata")
    day_df = frame[local_ts.dt.date == day].copy()
    if day_df.empty:
        st.warning("No candles for this trade's day.")
        return

    fig = _trade_figure(day_df, trade, state["lot"], state["qty"])
    st.plotly_chart(fig, use_container_width=True)


def _trade_figure(day_df: pd.DataFrame, trade: pd.Series, lot: int, qty: int) -> go.Figure:
    x = _to_kolkata_wall_series(day_df["timestamp"])
    entry = float(trade["entry"]); stop = float(trade["stop"]); target = float(trade["target"])
    entry_x = _to_kolkata_wall_series(pd.Series([trade["timestamp"]])).iloc[0]
    exit_x = _to_kolkata_wall_series(pd.Series([trade["exit_time"]])).iloc[0]

    fig = go.Figure()
    fig.add_trace(go.Candlestick(
        x=x, open=day_df["open"], high=day_df["high"], low=day_df["low"], close=day_df["close"],
        name="OHLC", increasing_line_color="#26a69a", decreasing_line_color="#ef5350",
    ))

    x0, x1 = x.min(), x.max()
    # Reward zone (entry → target) green, risk zone (entry → stop) red.
    fig.add_shape(type="rect", x0=x0, x1=x1, y0=entry, y1=target, line_width=0,
                  fillcolor="rgba(38,166,154,0.12)", layer="below")
    fig.add_shape(type="rect", x0=x0, x1=x1, y0=stop, y1=entry, line_width=0,
                  fillcolor="rgba(239,83,80,0.12)", layer="below")
    for y, color, label in ((entry, "#1565c0", "Entry"), (stop, "#e53935", "Stop"),
                            (target, "#2e7d32", "Target")):
        fig.add_hline(y=y, line=dict(color=color, width=1.5, dash="dash"),
                      annotation_text=f"{label} {y:.1f}", annotation_position="right")

    fig.add_trace(go.Scatter(x=[entry_x], y=[entry], mode="markers", name="Entry",
                             marker=dict(symbol="triangle-up", size=14, color="#1565c0")))
    won = trade["pnl_per_unit"] > 0
    fig.add_trace(go.Scatter(x=[exit_x], y=[float(trade["exit_price"])], mode="markers", name="Exit",
                             marker=dict(symbol="triangle-down", size=14,
                                         color="#2e7d32" if won else "#c62828")))

    risk = entry - stop
    pnl_money = _money(trade["pnl_per_unit"], lot, qty)
    fig.update_layout(
        title=(f"{trade['contract']} — {trade['exit_reason']} · risk {risk:.1f} pts · "
               f"R:R 1:{(target-entry)/risk:.1f} · P&L {_fmt_money(pnl_money)}"),
        template="plotly_white", height=460, xaxis_rangeslider_visible=False,
        margin=dict(l=50, r=80, t=50, b=30), legend=dict(orientation="h", y=1.02, x=0),
    )
    return fig


# ──────────────────────────────────────────────────────────────────────────────
# Entry point
# ──────────────────────────────────────────────────────────────────────────────
def render() -> None:
    _hero()
    cfg = _sidebar()
    if cfg["run"]:
        _train(cfg)

    state = st.session_state.get(_STATE_KEY)
    if not state:
        st.info("Configure the panel on the left and click **Train models** to begin.")
        with st.expander("What this page does"):
            st.markdown(
                "- Builds a labelled dataset from cached **NIFTY option** contracts (CE & PE).\n"
                "- For each candidate candle: long entry at close, stop at the recent swing low, "
                "target at **1:R** (default 1:3); the label is win/loss via forward triple-barrier.\n"
                "- Trains 8 regularised models (4 core ML + 4 famous trading models) with a strict "
                "chronological **train / validation / test** split.\n"
                "- Reports out-of-sample accuracy, P&L, win rate, Sharpe and drawdown, and charts "
                "any approved trade with its entry / stop / target."
            )
        return

    _disclaimer()
    leaderboard = _render_leaderboard(state)
    st.divider()
    _render_model_detail(state, leaderboard)


if __name__ == "__main__":  # pragma: no cover
    render()
