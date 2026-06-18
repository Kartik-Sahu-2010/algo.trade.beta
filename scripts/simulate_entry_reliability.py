"""
Empirical Monte-Carlo of the live ENTRY fill reliability.

It bootstraps real recorded ticks (best_ask) and replays the exact two-stage
entry rule used by the live executor:

    stage-1 limit = min(ask_at_signal + entry_bandwidth_points,
                        breakout + max_entry_slippage_points)
    -> a marketable BUY limit fills when a forward tick's ask <= limit
    -> if unfilled after `stage_window_s`, and the ask is still <= the ceiling
       (breakout + max_entry_slippage_points), reprice up to the ceiling and try
       again for another `stage_window_s`
    -> else: skip (cannot execute)

"breakout" is taken as the signal tick's last_price (the candle-close proxy) and
the order is assumed to reach the exchange `latency_ms` after the signal — that
latency (how far the ask can drift before our order rests) is the dominant driver
of a miss, so we sweep it.

Caveats: this measures *fill probability* under real microstructure, NOT strategy
P&L and NOT logic correctness (that's covered by the unit tests). It assumes a
marketable limit fills at the prevailing ask, and uses the recorded WebSocket
quote stream (no own-order queue position).
"""
from __future__ import annotations

import argparse
import glob
from dataclasses import dataclass

import numpy as np
import pandas as pd

BANDWIDTH = 1.5          # entry_bandwidth_points
MAX_SLIPPAGE = 2.25      # max_entry_slippage_points
STAGE_WINDOW_S = 3.0     # entry_order_timeout_seconds (per stage)


@dataclass
class Series:
    t: np.ndarray        # epoch seconds (float)
    last: np.ndarray
    ask: np.ndarray


def _load_series() -> list[Series]:
    out: list[Series] = []
    for path in sorted(glob.glob("data/live_sessions/*/*/ticks.csv")):
        try:
            df = pd.read_csv(path)
        except Exception:
            continue
        if df.empty or "best_ask" not in df.columns or len(df) < 200:
            continue
        df = df[df["best_ask"].notna() & (df["best_ask"] > 0)]
        for _sym, g in df.groupby("symbol"):
            if len(g) < 200:
                continue
            t = pd.to_datetime(g["event_time"], utc=True).astype("int64").to_numpy() / 1e9
            order = np.argsort(t)
            out.append(Series(
                t=t[order],
                last=g["last_price"].to_numpy(float)[order],
                ask=g["best_ask"].to_numpy(float)[order],
            ))
    return out


def _first_ask_at_or_below(series: Series, start_idx: int, until_t: float, limit: float):
    """Return (fill_ask, fill_t) for the first forward tick with ask <= limit before until_t, else None."""
    n = len(series.t)
    i = start_idx
    while i < n and series.t[i] <= until_t:
        if series.ask[i] <= limit:
            return series.ask[i], series.t[i]
        i += 1
    return None


def _idx_at_or_after(series: Series, t_target: float, start_idx: int) -> int:
    n = len(series.t)
    i = start_idx
    while i < n and series.t[i] < t_target:
        i += 1
    return i


def simulate(
    series_list: list[Series],
    n_trials: int,
    latency_ms: float,
    seed: int = 7,
    bandwidth: float = BANDWIDTH,
    max_slippage: float = MAX_SLIPPAGE,
) -> dict:
    rng = np.random.default_rng(seed)
    # Weight series by length so each tick is equally likely to be a signal.
    lengths = np.array([len(s.t) for s in series_list], dtype=float)
    weights = lengths / lengths.sum()
    latency = latency_ms / 1000.0

    outcomes = []        # 'stage1' | 'stage2' | 'skip_runaway' | 'skip_unfilled'
    slippage = []        # fill_ask - breakout  (only for fills)
    time_to_fill = []    # seconds from signal to fill (only for fills)

    trials = 0
    attempts = 0
    while trials < n_trials and attempts < n_trials * 50:
        attempts += 1
        s = series_list[rng.choice(len(series_list), p=weights)]
        n = len(s.t)
        # signal index with enough forward coverage for 2 stages + latency
        si = int(rng.integers(0, n - 1))
        signal_t = s.t[si]
        if s.t[-1] - signal_t < latency + 2 * STAGE_WINDOW_S + 0.5:
            continue
        trials += 1

        breakout = float(s.last[si])
        signal_ask = float(s.ask[si])
        ceiling = breakout + max_slippage
        stage1_limit = min(signal_ask + bandwidth, ceiling)

        # order reaches the exchange `latency` after the signal
        arrival_t = signal_t + latency
        a_idx = _idx_at_or_after(s, arrival_t, si)

        # Stage 1
        s1_until = arrival_t + STAGE_WINDOW_S
        hit = _first_ask_at_or_below(s, a_idx, s1_until, stage1_limit)
        if hit is not None:
            fill_ask, fill_t = hit
            outcomes.append("stage1")
            slippage.append(fill_ask - breakout)
            time_to_fill.append(fill_t - signal_t)
            continue

        # Stage 2 — only if the ask is still within the ceiling at the reprice moment
        r_idx = _idx_at_or_after(s, s1_until, a_idx)
        if r_idx >= n:
            outcomes.append("skip_unfilled")
            continue
        ask_at_reprice = float(s.ask[r_idx])
        if ask_at_reprice > ceiling:
            outcomes.append("skip_runaway")   # price left the cap — don't chase
            continue
        s2_until = s.t[r_idx] + STAGE_WINDOW_S
        hit2 = _first_ask_at_or_below(s, r_idx, s2_until, ceiling)
        if hit2 is not None:
            fill_ask, fill_t = hit2
            outcomes.append("stage2")
            slippage.append(fill_ask - breakout)
            time_to_fill.append(fill_t - signal_t)
        else:
            outcomes.append("skip_unfilled")

    o = np.array(outcomes)
    total = len(o)
    n_s1 = int((o == "stage1").sum())
    n_s2 = int((o == "stage2").sum())
    n_skip = total - n_s1 - n_s2
    filled = n_s1 + n_s2
    return {
        "latency_ms": latency_ms,
        "trials": total,
        "p_stage1_fill": n_s1 / total,
        "p_stage1_miss": 1 - n_s1 / total,
        "p_stage2_needed": (total - n_s1) / total,
        "p_stage2_fill_given_needed": (n_s2 / (total - n_s1)) if total > n_s1 else 0.0,
        "p_filled_overall": filled / total,
        "p_skip_both_stages": n_skip / total,
        "slip_p50": float(np.percentile(slippage, 50)) if slippage else float("nan"),
        "slip_p99": float(np.percentile(slippage, 99)) if slippage else float("nan"),
        "slip_p999": float(np.percentile(slippage, 99.9)) if slippage else float("nan"),
        "slip_max": float(np.max(slippage)) if slippage else float("nan"),
        "ttf_p50": float(np.percentile(time_to_fill, 50)) if time_to_fill else float("nan"),
        "ttf_p99": float(np.percentile(time_to_fill, 99)) if time_to_fill else float("nan"),
        "ttf_p999": float(np.percentile(time_to_fill, 99.9)) if time_to_fill else float("nan"),
    }


def run_reliability(trials: int, latencies, seed: int = 7):
    """UI/programmatic entry point: returns (results, n_ticks, n_series)."""
    series = _load_series()
    n_ticks = sum(len(s.t) for s in series)
    results = [simulate(series, int(trials), float(lat), int(seed)) for lat in latencies]
    return results, n_ticks, len(series)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--trials", type=int, default=5000)
    ap.add_argument("--latencies", type=float, nargs="+", default=[100, 250, 500])
    args = ap.parse_args()

    series = _load_series()
    n_ticks = sum(len(s.t) for s in series)
    print(f"Loaded {len(series)} symbol-sessions, {n_ticks:,} ticks with best_ask.")
    print(f"Rule: limit = min(ask+{BANDWIDTH}, breakout+{MAX_SLIPPAGE}); per-stage window {STAGE_WINDOW_S}s; 2 stages.\n")

    hdr = (f"{'latency':>8} {'trials':>7} {'P(fill)':>8} {'P(miss1)':>9} {'P(skip both)':>13} "
           f"{'P(s2 ok|miss)':>14} {'slipP50':>8} {'slipP99':>8} {'slipP99.9':>9} {'ttfP99':>7} {'ttfP99.9':>9}")
    print(hdr)
    print("-" * len(hdr))
    for lat in args.latencies:
        r = simulate(series, args.trials, lat)
        print(f"{r['latency_ms']:>7.0f}m {r['trials']:>7d} {r['p_filled_overall']*100:>7.2f}% "
              f"{r['p_stage1_miss']*100:>8.2f}% {r['p_skip_both_stages']*100:>12.3f}% "
              f"{r['p_stage2_fill_given_needed']*100:>13.2f}% "
              f"{r['slip_p50']:>8.2f} {r['slip_p99']:>8.2f} {r['slip_p999']:>9.2f} "
              f"{r['ttf_p99']:>7.2f} {r['ttf_p999']:>9.2f}")
    print("\nP(miss1) = could not fill on the first (tight) limit;")
    print("P(skip both) = could not fill on stage 1 AND stage 2 -> trade skipped (the number you asked about).")
    print("slip* = entry fill price minus breakout, in points (p99.9 = worst 1-in-1000).")


if __name__ == "__main__":
    main()
