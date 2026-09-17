#!/usr/bin/env python3
"""Rerun both ChatGPT WMA strategies from 2021-01-01 through latest data.

Each strategy starts fresh with ₹300,000 on the restricted period. Indicators are
computed using pre-2021 history first, so WMA/ATR warm-up is not truncated at the
start date. Each strategy then gets its own 1,000,000-path Monte Carlo using only
monthly portfolio returns generated inside the 2021-latest backtest window.
"""
from pathlib import Path
import json
import re
import pandas as pd

import chatgpt_wma_backtest as v1
import chatgpt_wma_backtest_v2 as v2

START = pd.Timestamp("2021-01-01")


def norm_symbol(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", s).lower()


def build_file_map(data_dir: Path):
    out = {}
    for p in data_dir.glob("*.csv"):
        out.setdefault(norm_symbol(p.stem), p)
    return out


def load_strategy(module, file_map):
    coverage_rows = []
    frames = []
    for i, sym in enumerate(module.SYMBOLS, 1):
        path = file_map.get(norm_symbol(sym))
        matched = path is not None
        usable = False
        first_date = last_date = None
        rows = 0
        if path is not None:
            try:
                full = module.prepare_symbol(path, sym)
                if not full.empty:
                    # Keep pre-2021 history for indicator warm-up, then restrict
                    # the actual trading/portfolio period to 2021 onward.
                    df = full.loc[full["Date"] >= START].copy()
                    if not df.empty:
                        usable = True
                        first_date = str(df["Date"].min().date())
                        last_date = str(df["Date"].max().date())
                        rows = int(len(df))
                        frames.append(df)
            except Exception as exc:
                print(f"WARN {module.__name__} {sym}: {exc}")
        coverage_rows.append({
            "Rank": i,
            "Symbol": sym,
            "Matched": matched,
            "Usable": usable,
            "File": path.name if path else None,
            "FirstDate": first_date,
            "LastDate": last_date,
            "Rows": rows,
        })
    coverage = pd.DataFrame(coverage_rows)
    if not frames:
        raise RuntimeError(f"No usable frames for {module.__name__}")
    all_data = pd.concat(frames, ignore_index=True)
    return all_data, coverage


def run_v1(data_dir: Path, out_dir: Path, file_map):
    out_dir.mkdir(parents=True, exist_ok=True)
    data, coverage = load_strategy(v1, file_map)
    eq, trades = v1.backtest(data, coverage)
    summary = v1.metric_summary(eq, trades, coverage)
    monthly, yearly, monthly_df = v1.periodic_returns(eq)
    mc = v1.monte_carlo_block_bootstrap(monthly)
    summary["comparison_window_note"] = "Fresh ₹300,000 start; trades restricted to 2021-01-01 through latest dataset date; indicators warmed using earlier history."
    coverage.to_csv(out_dir / "universe_coverage.csv", index=False)
    eq.to_csv(out_dir / "equity_curve.csv", index=False)
    trades.to_csv(out_dir / "trades.csv", index=False)
    yearly.to_csv(out_dir / "yearly_returns.csv", index=False)
    monthly_df.to_csv(out_dir / "monthly_returns.csv", index=False)
    with open(out_dir / "summary.json", "w") as f:
        json.dump(summary, f, indent=2, allow_nan=False)
    with open(out_dir / "monte_carlo.json", "w") as f:
        json.dump(mc, f, indent=2, allow_nan=False)
    return summary, mc


def run_v2(data_dir: Path, out_dir: Path, file_map):
    out_dir.mkdir(parents=True, exist_ok=True)
    data, coverage = load_strategy(v2, file_map)
    eq, trades, partials = v2.backtest(data)
    summary = v2.metric_summary(eq, trades, partials, coverage)
    monthly, yearly, monthly_df = v2.periodic_returns(eq)
    mc = v2.monte_carlo_block_bootstrap(monthly)
    summary["comparison_window_note"] = "Fresh ₹300,000 start; trades restricted to 2021-01-01 through latest dataset date; indicators warmed using earlier history."
    coverage.to_csv(out_dir / "universe_coverage.csv", index=False)
    eq.to_csv(out_dir / "equity_curve.csv", index=False)
    trades.to_csv(out_dir / "trades.csv", index=False)
    partials.to_csv(out_dir / "partial_bookings.csv", index=False)
    yearly.to_csv(out_dir / "yearly_returns.csv", index=False)
    monthly_df.to_csv(out_dir / "monthly_returns.csv", index=False)
    with open(out_dir / "summary.json", "w") as f:
        json.dump(summary, f, indent=2, allow_nan=False)
    with open(out_dir / "monte_carlo.json", "w") as f:
        json.dump(mc, f, indent=2, allow_nan=False)
    return summary, mc


def compact(summary, mc):
    p = summary["portfolio"]
    t = summary.get("trades", {})
    return {
        "period": summary["period"],
        "coverage": summary["coverage"],
        "portfolio": p,
        "trades": t,
        "monte_carlo": mc,
    }


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", required=True)
    ap.add_argument("--out-dir", required=True)
    args = ap.parse_args()

    data_dir = Path(args.data_dir)
    out_root = Path(args.out_dir)
    out_root.mkdir(parents=True, exist_ok=True)
    file_map = build_file_map(data_dir)

    s1, m1 = run_v1(data_dir, out_root / "strategy_1_5wma_3pct", file_map)
    s2, m2 = run_v2(data_dir, out_root / "strategy_2_1wma_7pct_half", file_map)

    combined = {
        "window_requested": "2021-01-01 through latest available dataset date",
        "strategy_1": compact(s1, m1),
        "strategy_2": compact(s2, m2),
    }
    with open(out_root / "comparison.json", "w") as f:
        json.dump(combined, f, indent=2, allow_nan=False)
    print(json.dumps(combined, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
