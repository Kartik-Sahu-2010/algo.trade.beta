#!/usr/bin/env python3
"""
Year-wise breakdown for:
Low WMA1/45 bullish cross
Initial stop = min(2*ATR14, 3% of entry)
At +5% book 50%
No break-even/post-target stop
Remaining 50% exits only on bearish Low WMA9/WMA20 crossover.

Reports continuous portfolio year-by-year:
- calendar-year portfolio return
- closed-position win rate
- longest win streak / loss streak among positions exiting that year
- max drawdown within the year
"""
from pathlib import Path
import argparse, json, re
import numpy as np
import pandas as pd
import chatgpt_wma_backtest_v2 as b
import chatgpt_wma5pct_3stop_no_be_2021_2026 as strat

START = pd.Timestamp("2021-01-01")
INITIAL = 300_000.0

def norm(x):
    return re.sub(r"[^A-Za-z0-9]","",x).lower()

def streaks(t):
    if t.empty:
        return 0,0
    t=t.sort_values(["ExitDate","EntryDate","Symbol"])
    signs=np.where(t["PnL"].to_numpy()>0,1,np.where(t["PnL"].to_numpy()<0,-1,0))
    bw=bl=cw=cl=0
    for s in signs:
        if s>0:
            cw+=1; cl=0; bw=max(bw,cw)
        elif s<0:
            cl+=1; cw=0; bl=max(bl,cl)
        else:
            cw=cl=0
    return int(bw),int(bl)

def intrayear_dd(eq_y, start_equity):
    vals=np.concatenate([[float(start_equity)],eq_y["Equity"].astype(float).to_numpy()])
    peak=np.maximum.accumulate(vals)
    dd=vals/peak-1.0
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

    frames=[]; coverage=[]
    for i,sym in enumerate(b.SYMBOLS,1):
        p=fmap.get(norm(sym))
        matched=p is not None
        usable=False; first=last=None; rows=0
        if p:
            try:
                full=b.prepare_symbol(p,sym)
                if not full.empty:
                    d=full[full.Date>=START].copy()
                    if not d.empty:
                        usable=True
                        first=str(d.Date.min().date())
                        last=str(d.Date.max().date())
                        rows=len(d)
                        frames.append(d)
            except Exception as e:
                print("WARN",sym,e)
        coverage.append({
            "Rank":i,"Symbol":sym,"Matched":matched,"Usable":usable,
            "FirstDate":first,"LastDate":last,"Rows":rows
        })

    data=pd.concat(frames,ignore_index=True)
    eq,tr,pa=strat.backtest(data)
    eq=eq.sort_values("Date").reset_index(drop=True)
    tr=tr.copy()
    tr["ExitDate"]=pd.to_datetime(tr["ExitDate"])
    tr["EntryDate"]=pd.to_datetime(tr["EntryDate"])
    if not pa.empty:
        pa=pa.copy()
        pa["Date"]=pd.to_datetime(pa["Date"])

    result=[]
    for year in sorted(eq["Date"].dt.year.unique()):
        ey=eq[eq["Date"].dt.year==year].copy()
        first_date=pd.Timestamp(ey["Date"].iloc[0])
        prev=eq[eq["Date"]<first_date]
        start_equity=float(prev["Equity"].iloc[-1]) if not prev.empty else INITIAL
        end_equity=float(ey["Equity"].iloc[-1])
        year_return=end_equity/start_equity-1.0
        max_dd=intrayear_dd(ey,start_equity)

        ty=tr[tr["ExitDate"].dt.year==year].copy()
        n=len(ty)
        wins=int((ty["PnL"]>0).sum())
        losses=int((ty["PnL"]<0).sum())
        be=int((ty["PnL"]==0).sum())
        win_rate=(wins/n) if n else None
        max_win,max_loss=streaks(ty)
        partials=int((pa["Date"].dt.year==year).sum()) if not pa.empty else 0

        gp=float(ty.loc[ty.PnL>0,"PnL"].sum()) if n else 0.0
        gl=float(-ty.loc[ty.PnL<0,"PnL"].sum()) if n else 0.0
        pf=(gp/gl) if gl>0 else None

        result.append({
            "year":int(year),
            "start_equity":start_equity,
            "end_equity":end_equity,
            "portfolio_return":float(year_return),
            "max_drawdown":float(max_dd),
            "closed_positions":int(n),
            "wins":wins,
            "losses":losses,
            "breakeven":be,
            "win_rate":win_rate,
            "max_win_streak":max_win,
            "max_loss_streak":max_loss,
            "partial_bookings":partials,
            "profit_factor":pf
        })

    pd.DataFrame(result).to_csv(out/"year_wise_breakdown.csv",index=False)
    with open(out/"result.json","w") as f:
        json.dump({
            "strategy":{
                "entry":"Low WMA1 crosses above Low WMA45 at close",
                "initial_stop":"min(2*ATR14, 3% of entry)",
                "partial":"at +5%, sell 50%",
                "post_partial_stop":"none",
                "runner_exit":"bearish Low WMA9/WMA20 crossover at close"
            },
            "period":{
                "start":str(eq.Date.min().date()),
                "end":str(eq.Date.max().date())
            },
            "years":result
        },f,indent=2,allow_nan=False)
    print(json.dumps(result,indent=2,allow_nan=False))

if __name__=="__main__":
    main()
