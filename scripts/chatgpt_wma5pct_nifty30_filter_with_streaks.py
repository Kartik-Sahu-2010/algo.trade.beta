#!/usr/bin/env python3
"""
Compare baseline WMA strategy vs NIFTY50 WMA30 entry filter, continuously from 2000.

Stock strategy:
- Low WMA1 crosses above Low WMA45; buy same-day close.
- Initial stop = min(2*ATR14, 5% entry).
- At +5%, sell 50%.
- After partial booking, no stop.
- Remaining 50% exits on bearish Low WMA9/WMA20 crossover.

Market filter:
- Allow NEW entries only when NIFTY50 Close >= 30-day WMA of NIFTY50 Close.
- Existing positions are managed normally regardless of filter state.
"""
from pathlib import Path
import argparse, json, math, re, urllib.request
import numpy as np
import pandas as pd
import yfinance as yf
import chatgpt_wma_backtest_v2 as s

START = pd.Timestamp("2000-01-01")
INITIAL = 300_000.0
s.PARTIAL_TARGET_PCT = 0.05
s.PARTIAL_FRACTION = 0.50
s.MAX_STOP_PCT = 0.05
HIST_URL = "https://raw.githubusercontent.com/Gajapathy-Selvaraj/Stock_Market_Datasets_NSE/main/NIFTY_50(INDEX)from2000.csv"

def norm(x): return re.sub(r"[^A-Za-z0-9]","",x).lower()

def wma(series, n):
    w = np.arange(1, n+1, dtype=float)
    return series.rolling(n).apply(lambda x: np.dot(x, w)/w.sum(), raw=True)

def load_nifty():
    hist = pd.read_csv(HIST_URL)
    hist["Date"] = pd.to_datetime(hist["Date"], errors="coerce")
    hist["Close"] = pd.to_numeric(hist["Close"], errors="coerce")
    hist = hist.dropna(subset=["Date","Close"])[["Date","Close"]].copy()

    y = yf.download("^NSEI", start="2020-12-01", end="2026-09-12",
                    auto_adjust=False, progress=False, threads=False)
    if y.empty:
        raise RuntimeError("Yahoo NIFTY50 download returned no data")
    y = y.reset_index()
    if isinstance(y.columns, pd.MultiIndex):
        y.columns = [c[0] if isinstance(c, tuple) else c for c in y.columns]
    y["Date"] = pd.to_datetime(y["Date"], errors="coerce")
    y["Close"] = pd.to_numeric(y["Close"], errors="coerce")
    y = y.dropna(subset=["Date","Close"])[["Date","Close"]]

    n = pd.concat([hist[hist.Date < pd.Timestamp("2021-01-01")], y], ignore_index=True)
    n = n.drop_duplicates("Date", keep="last").sort_values("Date")
    n["NiftyWMA30"] = wma(n["Close"], 30)
    n["FilterOK"] = n["Close"] >= n["NiftyWMA30"]
    return n

def backtest_filtered(all_data, filter_dates=None):
    # Reuse the exact established backtest engine. The ONLY change for the
    # filtered version is suppressing Bull1_45 entry signals on NIFTY-bear dates.
    d=all_data.copy()
    if filter_dates is not None:
        allowed=d["Date"].isin(filter_dates)
        d["Bull1_45"]=d["Bull1_45"].astype(bool) & allowed
    return s.backtest(d)

def summary(eq,tr,pa):
    e=eq.sort_values("Date").copy()
    start=float(e.iloc[0].Equity)
    end=float(e.iloc[-1].Equity)
    years=max((pd.Timestamp(e.Date.iloc[-1])-pd.Timestamp(e.Date.iloc[0])).days/365.2425,1/365.2425)
    dd=e.Equity/e.Equity.cummax()-1
    n=len(tr)
    gp=float(tr.loc[tr.PnL>0,"PnL"].sum()) if n else 0
    gl=float(-tr.loc[tr.PnL<0,"PnL"].sum()) if n else 0
    return {
        "end_capital":end,
        "total_return":end/INITIAL-1,
        "cagr":(end/INITIAL)**(1/years)-1,
        "max_drawdown":float(dd.min()),
        "positions_closed":n,
        "win_rate":float((tr.PnL>0).mean()) if n else None,
        "profit_factor":gp/gl if gl>0 else None,
        "partial_bookings":len(pa),
        "avg_exposure":float(e.Exposure.mean()),
        "avg_trade_return":float(tr.ReturnPct.mean()) if n else None,
        "avg_win_return":float(tr.loc[tr.PnL>0,"ReturnPct"].mean()) if (tr.PnL>0).any() else None,
        "avg_loss_return":float(tr.loc[tr.PnL<0,"ReturnPct"].mean()) if (tr.PnL<0).any() else None,
    }

def _streaks(ty):
    if ty.empty:
        return 0,0
    q=ty.sort_values(["ExitDate","EntryDate","Symbol"])
    signs=np.where(q.PnL.to_numpy()>0,1,np.where(q.PnL.to_numpy()<0,-1,0))
    bw=bl=cw=cl=0
    for z in signs:
        if z>0:
            cw+=1; cl=0; bw=max(bw,cw)
        elif z<0:
            cl+=1; cw=0; bl=max(bl,cl)
        else:
            cw=cl=0
    return int(bw),int(bl)

def yearly(eq,tr):
    e=eq.sort_values("Date").copy()
    t=tr.copy()
    t["ExitDate"]=pd.to_datetime(t["ExitDate"])
    t["EntryDate"]=pd.to_datetime(t["EntryDate"])
    out=[]
    for y in sorted(e.Date.dt.year.unique()):
        ey=e[e.Date.dt.year==y].copy()
        first=ey.Date.iloc[0]
        prev=e[e.Date<first]
        se=float(prev.iloc[-1].Equity) if not prev.empty else INITIAL
        ee=float(ey.iloc[-1].Equity)
        vals=np.concatenate([[se],ey.Equity.to_numpy(float)])
        dd=vals/np.maximum.accumulate(vals)-1
        ty=t[t.ExitDate.dt.year==y].copy()
        mw,ml=_streaks(ty)
        out.append({
            "year":int(y),
            "return":float(ee/se-1),
            "max_drawdown":float(dd.min()),
            "trades":int(len(ty)),
            "win_rate":float((ty.PnL>0).mean()) if len(ty) else None,
            "max_win_streak":mw,
            "max_loss_streak":ml
        })
    return out

def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("--data-dir",required=True)
    ap.add_argument("--out-dir",required=True)
    a=ap.parse_args()
    out=Path(a.out_dir); out.mkdir(parents=True,exist_ok=True)

    nifty=load_nifty()
    filt=set(pd.to_datetime(nifty.loc[nifty.FilterOK,"Date"]).dt.normalize())

    fmap={}
    for p in Path(a.data_dir).glob("*.csv"):
        fmap.setdefault(norm(p.stem),p)

    frames=[]
    for sym in s.SYMBOLS:
        p=fmap.get(norm(sym))
        if not p: continue
        try:
            full=s.prepare_symbol(p,sym)
            if not full.empty:
                d=full[full.Date>=START].copy()
                if not d.empty: frames.append(d)
        except Exception as e:
            print("WARN",sym,e)
    data=pd.concat(frames,ignore_index=True)

    base_eq,base_tr,base_pa=backtest_filtered(data,None)
    fil_eq,fil_tr,fil_pa=backtest_filtered(data,filt)

    res={
      "filter":{
        "definition":"Allow new stock entries only when NIFTY50 Close >= NIFTY50 30-day WMA of Close",
        "nifty_first":str(nifty.Date.min().date()),
        "nifty_last":str(nifty.Date.max().date()),
        "filter_true_pct":float(nifty.FilterOK.dropna().mean())
      },
      "baseline":{"summary":summary(base_eq,base_tr,base_pa),"yearly":yearly(base_eq,base_tr)},
      "filtered":{"summary":summary(fil_eq,fil_tr,fil_pa),"yearly":yearly(fil_eq,fil_tr)}
    }
    with open(out/"result.json","w") as f: json.dump(res,f,indent=2,allow_nan=False)
    pd.DataFrame(res["baseline"]["yearly"]).to_csv(out/"baseline_yearly.csv",index=False)
    pd.DataFrame(res["filtered"]["yearly"]).to_csv(out/"filtered_yearly.csv",index=False)
    nifty.to_csv(out/"nifty_filter.csv",index=False)
    print(json.dumps(res,indent=2,allow_nan=False))

if __name__=="__main__": main()
