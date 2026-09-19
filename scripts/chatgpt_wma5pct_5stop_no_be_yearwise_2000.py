#!/usr/bin/env python3
"""
Year-wise diagnostics for WMA1/45 +5% half-book +5% capped initial stop.

Rules:
- Low WMA1 crosses above Low WMA45; enter at same-day close.
- Initial stop = entry - min(2*ATR14, 5% of entry).
- At +5%, sell 50% of original whole-share position.
- After partial booking, stop is disabled.
- Remaining 50% exits only on bearish Low WMA9/WMA20 crossover at same-day close.
- Continuous portfolio, INR 300,000 initial capital.
"""
from pathlib import Path
import argparse, json, re
import numpy as np
import pandas as pd
import chatgpt_wma_backtest_v2 as s

START=pd.Timestamp("2000-01-01")
INITIAL=300_000.0
s.PARTIAL_TARGET_PCT=0.05
s.PARTIAL_FRACTION=0.50
s.MAX_STOP_PCT=0.05

def norm(x): return re.sub(r"[^A-Za-z0-9]","",x).lower()

def streaks(t):
    if t.empty: return 0,0
    t=t.sort_values(["ExitDate","EntryDate","Symbol"])
    signs=np.where(t["PnL"].to_numpy()>0,1,np.where(t["PnL"].to_numpy()<0,-1,0))
    bw=bl=cw=cl=0
    for z in signs:
        if z>0:
            cw+=1; cl=0; bw=max(bw,cw)
        elif z<0:
            cl+=1; cw=0; bl=max(bl,cl)
        else:
            cw=cl=0
    return int(bw),int(bl)

def yearly_dd(ey,start_equity):
    vals=np.concatenate([[float(start_equity)],ey["Equity"].astype(float).to_numpy()])
    peaks=np.maximum.accumulate(vals)
    dd=vals/peaks-1.0
    return float(dd.min())

def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("--data-dir",required=True)
    ap.add_argument("--out-dir",required=True)
    a=ap.parse_args()
    out=Path(a.out_dir); out.mkdir(parents=True,exist_ok=True)

    fmap={}
    for p in Path(a.data_dir).glob("*.csv"):
        fmap.setdefault(norm(p.stem),p)

    frames=[]
    for sym in s.SYMBOLS:
        p=fmap.get(norm(sym))
        if not p: continue
        try:
            full=s.prepare_symbol(p,sym)
            if full.empty: continue
            d=full[full.Date>=START].copy()
            if not d.empty: frames.append(d)
        except Exception as e:
            print("WARN",sym,e)

    data=pd.concat(frames,ignore_index=True)
    eq,tr,pa=s.backtest(data)
    eq=eq.sort_values("Date").reset_index(drop=True)
    tr=tr.copy()
    tr["ExitDate"]=pd.to_datetime(tr["ExitDate"])
    tr["EntryDate"]=pd.to_datetime(tr["EntryDate"])
    if not pa.empty:
        pa=pa.copy(); pa["Date"]=pd.to_datetime(pa["Date"])

    rows=[]
    for year in sorted(eq["Date"].dt.year.unique()):
        ey=eq[eq["Date"].dt.year==year].copy()
        first_date=pd.Timestamp(ey["Date"].iloc[0])
        prev=eq[eq["Date"]<first_date]
        start_equity=float(prev["Equity"].iloc[-1]) if not prev.empty else INITIAL
        end_equity=float(ey["Equity"].iloc[-1])
        ret=end_equity/start_equity-1.0
        dd=yearly_dd(ey,start_equity)

        ty=tr[tr["ExitDate"].dt.year==year].copy()
        n=len(ty)
        wins=int((ty.PnL>0).sum())
        losses=int((ty.PnL<0).sum())
        be=int((ty.PnL==0).sum())
        wr=wins/n if n else None
        mw,ml=streaks(ty)
        partials=int((pa["Date"].dt.year==year).sum()) if not pa.empty else 0
        gp=float(ty.loc[ty.PnL>0,"PnL"].sum()) if n else 0.0
        gl=float(-ty.loc[ty.PnL<0,"PnL"].sum()) if n else 0.0

        rows.append({
            "year":int(year),
            "start_equity":start_equity,
            "end_equity":end_equity,
            "portfolio_return":float(ret),
            "max_drawdown":float(dd),
            "closed_positions":int(n),
            "wins":wins,
            "losses":losses,
            "breakeven":be,
            "win_rate":wr,
            "max_win_streak":mw,
            "max_loss_streak":ml,
            "partial_bookings":partials,
            "profit_factor":gp/gl if gl>0 else None
        })

    pd.DataFrame(rows).to_csv(out/"year_wise_breakdown.csv",index=False)
    with open(out/"result.json","w") as f:
        json.dump({
            "strategy":{
                "entry":"Low WMA1 crosses above Low WMA45 at close",
                "initial_stop":"min(2*ATR14, 5% of entry)",
                "partial":"at +5%, sell 50%",
                "post_partial_stop":"disabled",
                "runner_exit":"bearish Low WMA9/WMA20 at close"
            },
            "period":{"start":str(eq.Date.min().date()),"end":str(eq.Date.max().date())},
            "years":rows
        },f,indent=2,allow_nan=False)
    print(json.dumps(rows,indent=2,allow_nan=False))

if __name__=="__main__":
    main()
