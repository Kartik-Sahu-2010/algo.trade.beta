"""Live Execution Simulation page.

One-click harness that drives the *real* live components (socket candle builder,
closed-candle filter, strategy runner, signal executor) across many randomized
breakout scenarios and proves the trade is taken at the close of the breakout
candle — comparing the default "settle" path against "instant" execution.
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import plotly.graph_objects as go
import streamlit as st

_REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_REPO_ROOT))
sys.path.insert(0, str(_REPO_ROOT / "scripts"))

import simulate_live_breakout as sim  # noqa: E402
import simulate_entry_reliability as esim  # noqa: E402

_MODE_COLOR = {
    sim.MODE_SETTLE: "#2563eb",
    sim.MODE_SETTLE_BATCHED: "#7c3aed",
    sim.MODE_INSTANT: "#15803d",
}
_MODE_SHORT = {
    sim.MODE_SETTLE: "Settle (official candle)",
    sim.MODE_SETTLE_BATCHED: "Settle + late reconcile",
    sim.MODE_INSTANT: "Instant (socket candle)",
}


def render() -> None:
    st.html(
        """
        <section class="backtest-hero">
            <div class="backtest-hero-icon"><i class="fa-solid fa-stopwatch-20" aria-hidden="true"></i></div>
            <div>
                <h1>Live Execution Simulation</h1>
                <p>Stress-test the live path: breakout-candle <b>timing</b>, and entry <b>fill reliability</b> from real ticks.</p>
            </div>
        </section>
        """
    )

    tab_timing, tab_fill = st.tabs(["⏱  Breakout Timing", "🎯  Entry Fill Reliability"])
    with tab_timing:
        _render_breakout_timing_tab()
    with tab_fill:
        _render_entry_reliability_tab()


def _render_breakout_timing_tab() -> None:
    with st.expander("What this checks (and why the lag is what it is)", expanded=False):
        st.markdown(
            """
This drives the **real** live components — `WebSocketCandleBuilder`, the closed-candle filter, `LiveStrategyRunner`,
and `LiveSignalExecutor` — across many randomized trading days. For each day it finds the breakout candle (where
`close > pullback_high`) via a full-day backtest (ground truth), then replays the day through the live path and verifies:

1. **Candle formation** — ticks rebuild the exact OHLC of the breakout candle.
2. **Closed-candle availability** — at execution time the breakout candle is available and the *next* one is not.
3. **Right candle** — the trade attaches to the breakout candle.
4. **Right price** — entry reference = that candle's **close**.
5. **Timing** — order placed within the execution window, never minutes late.

**Why the settle lag is ~2–3s:** in the default path (`execute_instant = OFF`) the worker deliberately waits
`socket_reconcile_settle_seconds` after the candle closes, then executes on the **official Kite candle** (backtest-faithful).
**Instant mode** (`execute_instant = ON`) skips that wait and acts on the **socket-built candle** the moment it closes, so the
lag drops to just the first-tick-of-next-bar latency (sub-second) — at the cost of using tick-built OHLC instead of the official candle.
            """
        )

    with st.sidebar:
        st.html(
            """
            <div class="sidebar-panel-title">
                <i class="fa-solid fa-stopwatch-20" aria-hidden="true"></i>
                <div>
                    <strong>Live Sim Controls</strong>
                    <span>Timing scenarios</span>
                </div>
            </div>
            """
        )
        timeframe = st.selectbox(
            "Timeframe", sim.SUPPORTED_TIMEFRAMES,
            index=sim.SUPPORTED_TIMEFRAMES.index(sim.DEFAULT_TIMEFRAME), key="sim_timeframe",
            help="Match the timeframe you run live (it drives candle size + reconcile interval).",
        )
        runs = st.slider("Scenarios", 50, 2000, 300, step=50, key="sim_runs",
                         help="Each scenario is one randomized trading day; every selected mode is checked on it.")
        settle = st.slider("Settle seconds", 1.0, 5.0, 2.0, step=0.5, key="sim_settle",
                           help="socket_reconcile_settle_seconds — the wait in the default (non-instant) path.")
        seed = st.number_input("Seed", min_value=0, max_value=10_000, value=7, step=1, key="sim_seed")
        wait_min = st.slider("Wait min (window gate)", 0, 60, 50, step=5, key="sim_wait_min",
                             help="wait_minutes_after_open — when the trade window opens.")

        modes = st.multiselect(
            "Execution modes to compare",
            options=list(sim.ALL_MODES),
            default=list(sim.ALL_MODES),
            format_func=lambda m: _MODE_SHORT.get(m, m),
            key="sim_modes",
        )

        run = st.button("Run Live Execution Simulation", type="primary", key="sim_run",
                        disabled=not modes, width="stretch")

    state_key = "_live_sim_summary"
    sig_key = "_live_sim_sig"
    signature = (int(runs), float(settle), int(seed), int(wait_min), tuple(modes), str(timeframe))
    if st.session_state.get(sig_key) != signature:
        st.session_state.pop(state_key, None)

    if run:
        progress = st.progress(0.0, text="Starting live execution simulation...")

        def on_progress(done: int, total: int, checks: int) -> None:
            progress.progress(
                min(1.0, done / max(total, 1)),
                text=f"Simulating {done}/{total} {timeframe} days · {checks} checks",
            )

        with st.spinner(f"Simulating {runs} {timeframe} days × {len(modes)} mode(s) through the live path..."):
            st.session_state[state_key] = sim.run_batch(int(runs), int(seed), float(settle),
                                                        wait_min=int(wait_min), modes=tuple(modes),
                                                        timeframe=str(timeframe),
                                                        progress_callback=on_progress)
            st.session_state[sig_key] = signature
        progress.progress(1.0, text="Simulation complete")

    summary = st.session_state.get(state_key)
    if summary is None:
        st.info("Press **Run Live Execution Simulation** to verify breakout-candle timing across many scenarios.")
        return

    _render_banner(summary)
    _render_mode_cards(summary)
    _render_lag_chart(summary)
    _render_failures(summary)
    st.caption(
        "Idealized fills (FakeLiveOrderClient). This proves WHICH candle triggers the trade and WHEN it fires; "
        "real-world fill price still depends on live liquidity and the entry cap. Instant mode uses tick-built OHLC, "
        "which can differ slightly from the official Kite candle."
    )


@st.cache_data(show_spinner=False)
def _cached_entry_reliability(trials: int, latencies: tuple, seed: int):
    return esim.run_reliability(trials, list(latencies), seed)


def _render_entry_reliability_tab() -> None:
    st.markdown("#### Entry fill reliability — empirical, from recorded ticks")
    with st.expander("What this measures (and what it does NOT)", expanded=False):
        st.markdown(
            """
Bootstraps your **real recorded best-ask paths** and replays the exact two-stage entry rule
(`limit = min(ask + entry_bandwidth, breakout + max_slippage)`; reprice to the ceiling once, then skip).
For each trial it picks a random tick as the signal, applies the chosen **order latency**, and checks
whether a forward tick's ask reaches the limit within each 3 s stage.

- **P(fill)** — entry filled (stage 1 or 2). **P(skip)** — neither stage filled → trade declined.
- **Slippage p99 / p99.9** — fill price minus breakout, in points (capped by `max_slippage`).

**It does NOT measure** strategy P&L, and it does NOT test logic correctness (that's the unit tests).
It assumes a marketable limit fills at the prevailing ask (no own-order queue position). Latency is the
dominant driver — set it to your real order round-trip.
            """
        )

    c1, c2, c3 = st.columns(3)
    with c1:
        trials = st.select_slider("Trials", options=[1000, 2000, 5000, 10000, 25000, 50000],
                                  value=5000, key="esim_trials")
    with c2:
        latencies = st.multiselect("Order latencies (ms)", [50, 100, 250, 500, 1000, 2000],
                                   default=[100, 250, 500, 1000], key="esim_lat")
    with c3:
        seed = st.number_input("Seed", min_value=0, max_value=10_000, value=7, step=1, key="esim_seed")

    run = st.button("Run Entry Reliability Simulation", type="primary", key="esim_run",
                    disabled=not latencies, width="stretch")

    state_key, sig_key = "_entry_sim_res", "_entry_sim_sig"
    signature = (int(trials), tuple(sorted(latencies)), int(seed))
    if st.session_state.get(sig_key) != signature:
        st.session_state.pop(state_key, None)

    if run:
        with st.spinner(f"Bootstrapping {trials:,} trials × {len(latencies)} latencies from recorded ticks..."):
            try:
                results, n_ticks, n_series = _cached_entry_reliability(int(trials), tuple(sorted(latencies)), int(seed))
            except Exception as exc:  # pragma: no cover - surfaced to the UI
                st.error(f"Simulation failed: {exc}")
                return
            st.session_state[state_key] = {"results": results, "n_ticks": n_ticks, "n_series": n_series}
            st.session_state[sig_key] = signature

    payload = st.session_state.get(state_key)
    if payload is None:
        st.info("Press **Run Entry Reliability Simulation** to estimate fill probability and slippage tails from real ticks.")
        return
    if not payload["results"] or payload["n_ticks"] == 0:
        st.warning("No recorded tick data with best-ask found under data/live_sessions/. Run a live/paper session first.")
        return

    results = sorted(payload["results"], key=lambda r: r["latency_ms"])
    st.caption(f"Bootstrapped from {payload['n_ticks']:,} real ticks across {payload['n_series']} symbol-sessions.")

    headline = min(results, key=lambda r: abs(r["latency_ms"] - 250))
    m = st.columns(4)
    m[0].metric("Fill rate", f"{headline['p_filled_overall']*100:.1f}%", help=f"at {headline['latency_ms']:.0f} ms latency")
    m[1].metric("Skip (can't execute)", f"{headline['p_skip_both_stages']*100:.2f}%")
    m[2].metric("Slippage p99", f"{headline['slip_p99']:.2f} pts")
    m[3].metric("Slippage p99.9", f"{headline['slip_p999']:.2f} pts")

    table = [{
        "Latency (ms)": int(r["latency_ms"]),
        "Fill %": r["p_filled_overall"] * 100,
        "Miss 1st %": r["p_stage1_miss"] * 100,
        "Skip both %": r["p_skip_both_stages"] * 100,
        "Stage-2 rescue %": r["p_stage2_fill_given_needed"] * 100,
        "Slip p50": r["slip_p50"],
        "Slip p99": r["slip_p99"],
        "Slip p99.9": r["slip_p999"],
        "TTF p99 (s)": r["ttf_p99"],
        "TTF p99.9 (s)": r["ttf_p999"],
    } for r in results]
    pct = st.column_config.NumberColumn(format="%.2f%%")
    pts = st.column_config.NumberColumn(format="%.2f")
    st.dataframe(
        table, hide_index=True, width="stretch",
        column_config={
            "Fill %": pct, "Miss 1st %": pct, "Skip both %": pct, "Stage-2 rescue %": pct,
            "Slip p50": pts, "Slip p99": pts, "Slip p99.9": pts,
            "TTF p99 (s)": pts, "TTF p99.9 (s)": pts,
        },
    )

    fig = go.Figure()
    lats = [r["latency_ms"] for r in results]
    fig.add_trace(go.Scatter(x=lats, y=[r["p_filled_overall"] * 100 for r in results],
                             mode="lines+markers", name="Fill %", line=dict(color="#15803d", width=2)))
    fig.add_trace(go.Scatter(x=lats, y=[r["p_skip_both_stages"] * 100 for r in results],
                             mode="lines+markers", name="Skip %", line=dict(color="#dc2626", width=2)))
    fig.add_trace(go.Scatter(x=lats, y=[r["slip_p999"] for r in results],
                             mode="lines+markers", name="Slip p99.9 (pts)", yaxis="y2",
                             line=dict(color="#7c3aed", width=2, dash="dot")))
    fig.update_layout(
        title="Fill / skip rate and worst-case slippage vs order latency",
        xaxis_title="Order latency (ms)", yaxis_title="%",
        yaxis2=dict(title="Slippage p99.9 (pts)", overlaying="y", side="right", showgrid=False),
        legend=dict(orientation="h", yanchor="bottom", y=1.02),
        margin=dict(l=10, r=10, t=60, b=10), height=380,
    )
    st.plotly_chart(fig, width="stretch", key="entry_reliability_chart")

    st.caption(
        f"Worst-case entry slippage stays bounded by your max_slippage cap even at p99.9 "
        f"(~{headline['slip_p999']:.2f} pts). A 'skip' is the system correctly declining a trade that ran past the cap — "
        "not a failure. Fill probability only; not P&L, not logic correctness (those are the regression tests)."
    )


def _render_banner(summary: dict) -> None:
    n = summary["checks"]
    passed = summary["passed"]
    ok = passed == n and n > 0
    color = "#15803d" if ok else "#dc2626"
    msg = (f"✅ ALL {n} CHECKS PASSED" if ok else f"❌ {n - passed} of {n} CHECKS FAILED")
    sub = (f"{summary.get('timeframe', '')} · {summary['scenarios']} scenarios · "
           f"{summary['no_setup']} skipped (no setup) · "
           f"reconcile interval {summary['reconcile_interval']:.0f}s is never waited on")
    st.html(
        f"""
        <div class="quant-overall" style="--accent:{color}">
            <div class="quant-overall-score" style="font-size:1.5rem;color:{color}">{msg}</div>
            <div class="quant-overall-meta"><div class="quant-overall-sub">{sub}</div></div>
        </div>
        """
    )


def _render_mode_cards(summary: dict) -> None:
    by_mode = summary["by_mode"]
    cols = st.columns(len(by_mode))
    for col, (mode, d) in zip(cols, by_mode.items()):
        lags = d["lags"]
        median = float(np.median(lags)) if lags else float("nan")
        worst = max(lags) if lags else float("nan")
        with col:
            st.markdown(f"**{_MODE_SHORT.get(mode, mode)}**")
            st.metric("Pass rate", f"{d['passed']}/{d['checks']}")
            st.metric("Median lag", f"{median:.2f}s" if lags else "—")
            st.metric("Worst lag", f"{worst:.2f}s" if lags else "—")


def _render_lag_chart(summary: dict) -> None:
    by_mode = summary["by_mode"]
    if not any(d["lags"] for d in by_mode.values()):
        return
    fig = go.Figure()
    for mode, d in by_mode.items():
        if not d["lags"]:
            continue
        fig.add_trace(go.Histogram(
            x=np.asarray(d["lags"]), name=_MODE_SHORT.get(mode, mode),
            marker_color=_MODE_COLOR.get(mode, "#6b7280"), opacity=0.7, nbinsx=40,
        ))
    fig.add_vline(x=60, line_width=2, line_dash="dash", line_color="#dc2626",
                  annotation_text="1 min (must be 0 beyond)", annotation_position="top")
    fig.update_layout(
        barmode="overlay", title="Execution lag after breakout candle close (seconds)",
        xaxis_title="Lag (s)", yaxis_title="Scenarios",
        legend=dict(orientation="h", yanchor="bottom", y=1.02),
        margin=dict(l=10, r=10, t=60, b=10), height=380, bargap=0.02,
    )
    st.plotly_chart(fig, width="stretch", key="live_sim_lag_chart")


def _render_failures(summary: dict) -> None:
    failed = summary["failed"]
    if not failed:
        st.success("Every scenario placed the trade on the breakout candle, at its close, within the execution window.")
        return
    st.error(f"{len(failed)} check(s) failed:")
    rows = []
    for r in failed[:50]:
        flags = [k for k in ("candle_formation_ok", "closed_filter_ok", "trade_taken",
                             "correct_candle", "correct_entry_ref", "fill_near_close", "lag_ok")
                 if not getattr(r, k)]
        rows.append({"Mode": r.mode, "Failed checks": ", ".join(flags), "Lag (s)": round(r.lag_seconds, 2), "Detail": r.detail})
    st.dataframe(rows, width="stretch", hide_index=True)
