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
                <p>Proves the Daily-Reset EMA Pullback trade fires at the <b>close of the breakout candle</b> — not minutes later.</p>
            </div>
        </section>
        """
    )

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
