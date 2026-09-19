#!/usr/bin/env python3
"""
Diagnose negative calendar years for WMA1/45 +5% stop cap +5% half-book, runner WMA9/20.
Continuous portfolio from 2000.
"""
from pathlib import Path
import argparse, json, re
import numpy as np
import pandas as pd
import chatgpt_wma_backtest_v2 as s

START=pd.Timestamp("2000-01-01")
NEG_YEARS={2000,2001,2004,2008,2011,2015,2016,2018}
s.PARTIAL_TARGET_PCT=0.05
s.PARTIAL_FRACTION=0.50
s.MAX_STOP_PCT=0.05

def norm(x): return re.sub(r"[^A-Za-z0-9]","",x).lower()

def main():
    ap=argparse.ArgumentParser(); ap.add_argument("--data-dir",required=True); ap.add_argument("--out-dir",required=True)
    a=ap.parse_args(); out=Path(a.out_dir); out.mkdir(parents=True,exist_ok=True)
    fmap={}
    for p in Path(a.data_dir).glob("*.csv"): fmap.setdefault(norm(p.stem),p)
    frames=[]
    for sym in s.SYMBOLS:
        p=fmap.get(norm(sym))
        if not p: continue
        try:
            full=s.prepare_symbol(p,sym)
            if not full.empty:
                d=full[full.Date>=START].copy()
                if not d.empty: frames.append(d)
        except Exception as e: print("WARN",sym,e)
    data=pd.concat(frames,ignore_index=True)
    eq,tr,pa=s.backtest(data)
    tr=tr.copy()
    tr["ExitDate"]=pd.to_datetime(tr["ExitDate"])
    tr["EntryDate"]=pd.to_datetime(tr["EntryDate"])
    if not pa.empty:
        pa=pa.copy(); pa["Date"]=pd.to_datetime(pa["Date"])
    eq=eq.sort_values("Date").copy()

    rows=[]
    for y in sorted(NEG_YEARS):
        ty=tr[tr.ExitDate.dt.year==y].copy()
        n=len(ty)
        wins=ty[ty.PnL>0]; losses=ty[ty.PnL<0]
        gp=float(wins.PnL.sum()); gl=float(-losses.PnL.sum())
        partial_count=int((pa.Date.dt.year==y).sum()) if not pa.empty else 0
        reasons={}
        for reason,g in ty.groupby("ExitReason"):
            reasons[str(reason)]={
                "count":int(len(g)),
                "pnl":float(g.PnL.sum()),
                "avg_return":float(g.ReturnPct.mean())
            }
        # monthly portfolio returns inside year from equity curve
        ey=eq[eq.Date.dt.year==y].copy()
        first=ey.iloc[0].Equity
        months=ey.set_index("Date").Equity.resample("ME").last().pct_change()
        # anchor Jan to prev year-end
        prev=eq[eq.Date<ey.Date.min()]
        if not prev.empty:
            jan_end=ey.set_index("Date").Equity.resample("ME").last().iloc[0]
            jan_ret=float(jan_end/prev.iloc[-1].Equity-1)
            months.iloc[0]=jan_ret
        worst_months=months.sort_values().head(3)
        best_months=months.sort_values(ascending=False).head(3)

        rows.append({
            "year":y,
            "trades":n,
            "win_rate":float((ty.PnL>0).mean()) if n else None,
            "partial_bookings":partial_count,
            "partial_rate_vs_trades":partial_count/n if n else None,
            "avg_trade_return":float(ty.ReturnPct.mean()) if n else None,
            "median_trade_return":float(ty.ReturnPct.median()) if n else None,
            "avg_win_return":float(wins.ReturnPct.mean()) if len(wins) else None,
            "avg_loss_return":float(losses.ReturnPct.mean()) if len(losses) else None,
            "profit_factor":gp/gl if gl>0 else None,
            "gross_profit":gp,
            "gross_loss":gl,
            "exit_reasons":reasons,
            "worst_months":{str(k.date()):float(v) for k,v in worst_months.items()},
            "best_months":{str(k.date()):float(v) for k,v in best_months.items()},
        })
    with open(out/"negative_year_diagnostics.json","w") as f: json.dump(rows,f,indent=2,allow_nan=False)
    print(json.dumps(rows,indent=2,allow_nan=False))

if __name__=="__main__": main()
