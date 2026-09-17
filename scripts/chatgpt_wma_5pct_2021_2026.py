#!/usr/bin/env python3
"""2021-2026 WMA1/45 entry, +5% half-book, WMA9/20 remainder exit.
Fresh ₹300,000 start. All WMAs on Low. Initial stop = min(2*ATR14, 5% of entry).
After +5% half-book, remaining shares exit only on bearish WMA9/WMA20 crossover.
"""
from pathlib import Path
import argparse, json, re
import pandas as pd
import chatgpt_wma_backtest_v2 as s

START = pd.Timestamp("2021-01-01")
s.PARTIAL_TARGET_PCT = 0.05
s.PARTIAL_FRACTION = 0.50


def norm(x):
    return re.sub(r"[^A-Za-z0-9]", "", x).lower()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", required=True)
    ap.add_argument("--out-dir", required=True)
    a = ap.parse_args()
    data_dir, out = Path(a.data_dir), Path(a.out_dir)
    out.mkdir(parents=True, exist_ok=True)

    fmap = {}
    for p in data_dir.glob("*.csv"):
        fmap.setdefault(norm(p.stem), p)

    frames, coverage_rows = [], []
    for i, sym in enumerate(s.SYMBOLS, 1):
        p = fmap.get(norm(sym))
        matched, usable = p is not None, False
        first = last = None
        rows = 0
        if p is not None:
            try:
                full = s.prepare_symbol(p, sym)
                if not full.empty:
                    df = full.loc[full["Date"] >= START].copy()
                    if not df.empty:
                        usable = True
                        first, last = str(df.Date.min().date()), str(df.Date.max().date())
                        rows = len(df)
                        frames.append(df)
            except Exception as e:
                print(f"WARN {sym}: {e}")
        coverage_rows.append({"Rank": i, "Symbol": sym, "Matched": matched, "Usable": usable,
                              "File": p.name if p else None, "FirstDate": first, "LastDate": last, "Rows": rows})

    coverage = pd.DataFrame(coverage_rows)
    all_data = pd.concat(frames, ignore_index=True)
    eq, trades, partials = s.backtest(all_data)
    summary = s.metric_summary(eq, trades, partials, coverage)
    monthly, yearly, monthly_df = s.periodic_returns(eq)
    mc = s.monte_carlo_block_bootstrap(monthly)

    summary["comparison_window_note"] = "Fresh ₹300,000 start; trades 2021-01-01 through latest dataset date; pre-2021 history only for indicator warm-up."
    summary["assumptions"]["partial_target_pct"] = 0.05

    coverage.to_csv(out / "universe_coverage.csv", index=False)
    eq.to_csv(out / "equity_curve.csv", index=False)
    trades.to_csv(out / "trades.csv", index=False)
    partials.to_csv(out / "partial_bookings.csv", index=False)
    yearly.to_csv(out / "yearly_returns.csv", index=False)
    monthly_df.to_csv(out / "monthly_returns.csv", index=False)
    with open(out / "summary.json", "w") as f: json.dump(summary, f, indent=2, allow_nan=False)
    with open(out / "monte_carlo.json", "w") as f: json.dump(mc, f, indent=2, allow_nan=False)
    with open(out / "result.json", "w") as f: json.dump({"summary": summary, "monte_carlo": mc}, f, indent=2, allow_nan=False)
    print(json.dumps({"summary": summary, "monte_carlo": mc}, indent=2, allow_nan=False))

if __name__ == "__main__":
    main()

# trigger
