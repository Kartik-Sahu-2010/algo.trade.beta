#!/usr/bin/env python3
"""
Five-year calendar-bucket analysis for chosen strategy:
Low WMA1/45 bullish entry, +5% book 50%, remainder exits on bearish Low WMA9/20.
Initial stop = min(2*ATR14, 5% of entry); stop disabled after partial booking.
Each bucket starts fresh with INR 300,000. Pre-bucket history is used only to compute indicators.
No brokerage/taxes/slippage/dividends/cash interest, matching the existing backtest.
"""
from pathlib import Path
import argparse, json, re
import numpy as np
import pandas as pd
import chatgpt_wma_backtest_v2 as s

s.PARTIAL_TARGET_PCT = 0.05
s.PARTIAL_FRACTION = 0.50
CAPITAL = 300_000.0

def norm(x):
    return re.sub(r"[^A-Za-z0-9]", "", x).lower()

def max_drawdown(eq):
    x=eq["Equity"].astype(float)
    dd=x/x.cummax()-1.0
    return float(dd.min()) if len(dd) else None

def bucket_stats(all_data, start, end):
    d=all_data[(all_data["Date"]>=start)&(all_data["Date"]<=end)].copy()
    if d.empty:
        return None
    eq,trades,partials=s.backtest(d)
    if eq.empty:
        return None
    first=pd.Timestamp(eq["Date"].min()); last=pd.Timestamp(eq["Date"].max())
    final=float(eq.iloc[-1]["Equity"])
    years=max((last-first).days/365.2425,1/365.2425)
    total=final/CAPITAL-1.0
    cagr=(final/CAPITAL)**(1/years)-1.0
    n=len(trades)
    winners=int((trades["PnL"]>0).sum()) if n else 0
    losers=int((trades["PnL"]<0).sum()) if n else 0
    be=int((trades["PnL"]==0).sum()) if n else 0
    win_rate=winners/n if n else None
    pf=None
    if n:
        gp=float(trades.loc[trades.PnL>0,"PnL"].sum())
        gl=float(-trades.loc[trades.PnL<0,"PnL"].sum())
        pf=gp/gl if gl>0 else None
    return {
        "bucket":f"{start.year}-{end.year}",
        "requested_start":str(start.date()),
        "requested_end":str(end.date()),
        "actual_start":str(first.date()),
        "actual_end":str(last.date()),
        "years":years,
        "start_capital":CAPITAL,
        "end_capital":final,
        "total_return":total,
        "cagr":cagr,
        "max_drawdown":max_drawdown(eq),
        "closed_positions":int(n),
        "winners":winners,
        "losers":losers,
        "breakeven":be,
        "win_rate":win_rate,
        "partial_bookings":int(len(partials)),
        "profit_factor":pf,
        "avg_position_return":float(trades["ReturnPct"].mean()) if n else None,
        "median_position_return":float(trades["ReturnPct"].median()) if n else None,
        "avg_holding_days":float(trades["HoldingCalendarDays"].mean()) if n else None,
    }

def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("--data-dir",required=True)
    ap.add_argument("--out-dir",required=True)
    a=ap.parse_args()
    data_dir,out=Path(a.data_dir),Path(a.out_dir)
    out.mkdir(parents=True,exist_ok=True)

    fmap={}
    for p in data_dir.glob("*.csv"):
        fmap.setdefault(norm(p.stem),p)

    frames=[]
    coverage=[]
    for i,sym in enumerate(s.SYMBOLS,1):
        p=fmap.get(norm(sym))
        usable=False
        first=last=None
        if p:
            try:
                df=s.prepare_symbol(p,sym)
                if not df.empty:
                    usable=True
                    first=str(df.Date.min().date()); last=str(df.Date.max().date())
                    frames.append(df)
            except Exception as e:
                print("WARN",sym,e)
        coverage.append({"Rank":i,"Symbol":sym,"Matched":p is not None,"Usable":usable,"FirstDate":first,"LastDate":last})

    all_data=pd.concat(frames,ignore_index=True).sort_values(["Date","Symbol"])
    global_first=pd.Timestamp(all_data.Date.min())
    global_last=pd.Timestamp(all_data.Date.max())

    # Calendar five-year buckets beginning 1995, plus final partial 2025-latest bucket.
    buckets=[]
    year=1995
    while year<=global_last.year:
        start=pd.Timestamp(f"{year}-01-01")
        end=pd.Timestamp(f"{min(year+4,global_last.year)}-12-31")
        if end>global_last: end=global_last
        r=bucket_stats(all_data,start,end)
        if r: buckets.append(r)
        year+=5

    df=pd.DataFrame(buckets)
    df.to_csv(out/"five_year_breakdown.csv",index=False)
    pd.DataFrame(coverage).to_csv(out/"universe_coverage.csv",index=False)

    result={
      "strategy":{
        "entry":"Low WMA1 crosses above Low WMA45, same-day close",
        "partial":"At +5%, sell 50% of original whole-share position",
        "pre_target_stop":"min(2*ATR14, 5% of entry)",
        "post_target_stop":"disabled",
        "runner_exit":"bearish Low WMA9/WMA20 crossover, same-day close",
        "capital_per_bucket":CAPITAL,
        "position_sizing":"available cash equally split among same-day new signals",
        "costs":"excluded",
        "universe":"same current top-300 NSE universe; historical results have survivorship/look-ahead bias"
      },
      "data":{"first":str(global_first.date()),"last":str(global_last.date())},
      "buckets":buckets
    }
    with open(out/"result.json","w") as f: json.dump(result,f,indent=2,allow_nan=False)
    print(json.dumps(result,indent=2,allow_nan=False))

if __name__=="__main__":
    main()
