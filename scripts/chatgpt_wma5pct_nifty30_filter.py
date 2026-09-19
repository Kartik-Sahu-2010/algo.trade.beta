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
    # filter_dates is set of dates where new entries allowed; None = baseline
    cash=s.INITIAL_CAPITAL
    positions={}
    trades=[]
    partials=[]
    eq_rows=[]
    all_data=all_data.sort_values(["Date","Symbol"]).reset_index(drop=True)

    for date,day in all_data.groupby("Date",sort=True):
        rows={r.Symbol:r for r in day.itertuples(index=False)}
        for sym,pos in positions.items():
            r=rows.get(sym)
            if r is not None and np.isfinite(r.Close):
                pos.last_price=float(r.Close)

        exits=[]
        for sym,pos in list(positions.items()):
            r=rows.get(sym)
            if r is None or date<=pos.entry_date:
                continue
            o,h,l,c=map(float,[r.Open,r.High,r.Low,r.Close])
            if not pos.target_done:
                if o<=pos.stop_price:
                    cash=s.close_position(pos,date,o,"STOP_GAP_BEFORE_7PCT",cash,trades); exits.append(sym); continue
                stop_hit=l<=pos.stop_price
                target_hit=h>=pos.target_price
                if stop_hit and target_hit:
                    cash=s.close_position(pos,date,pos.stop_price,"STOP_BOTH_HIT_BEFORE_7PCT",cash,trades); exits.append(sym); continue
                if stop_hit:
                    cash=s.close_position(pos,date,pos.stop_price,"STOP_BEFORE_7PCT",cash,trades); exits.append(sym); continue
                if o>=pos.target_price or target_hit:
                    pp=o if o>=pos.target_price else pos.target_price
                    n=min(int(math.floor(pos.original_shares*s.PARTIAL_FRACTION)),pos.remaining_shares)
                    pos.target_done=True; pos.target_date=date; pos.target_price_realized=pp; pos.target_shares=n
                    if n>0:
                        proceeds=n*pp; pnl=(pp-pos.entry_price)*n
                        cash+=proceeds; pos.realized_proceeds+=proceeds; pos.realized_pnl+=pnl; pos.remaining_shares-=n
                        partials.append({"Symbol":sym,"Date":date,"Price":pp,"Shares":n,
                                         "EntryPrice":pos.entry_price,
                                         "ReturnPctOnPartialLeg":pp/pos.entry_price-1.0})
                    continue
            if pos.target_done and bool(r.Bear9_20):
                cash=s.close_position(pos,date,c,"BEAR_9_20_AFTER_7PCT",cash,trades); exits.append(sym); continue

        for sym in set(exits):
            positions.pop(sym,None)

        entry_allowed = (filter_dates is None) or (pd.Timestamp(date) in filter_dates)
        candidates=[]
        if entry_allowed:
            for r in day.itertuples(index=False):
                if bool(r.Bull1_45) and r.Symbol not in positions and np.isfinite(r.ATR14) and float(r.ATR14)>0 and float(r.Close)>0:
                    candidates.append(r)

        if candidates and cash>0:
            per=cash/len(candidates)
            for r in candidates:
                px=float(r.Close); n=int(math.floor(per/px))
                if n<=0: continue
                cost=n*px
                if cost>cash+1e-9:
                    n=int(math.floor(cash/px)); cost=n*px
                if n<=0: continue
                atr=float(r.ATR14)
                dist=min(s.ATR_MULTIPLIER*atr,s.MAX_STOP_PCT*px)
                cash-=cost
                positions[r.Symbol]=s.Position(
                    symbol=r.Symbol,original_shares=n,remaining_shares=n,
                    entry_date=date,entry_price=px,
                    stop_price=px-dist,target_price=px*(1+s.PARTIAL_TARGET_PCT),
                    atr_at_entry=atr,invested=cost,last_price=px
                )

        holdings=sum(p.remaining_shares*p.last_price for p in positions.values())
        equity=cash+holdings
        eq_rows.append({"Date":date,"Equity":equity,"Cash":cash,"HoldingsValue":holdings,
                        "Exposure":holdings/equity if equity>0 else 0.0,
                        "OpenPositions":len(positions),
                        "PartiallyBookedOpenPositions":sum(1 for p in positions.values() if p.target_done)})

    eq=pd.DataFrame(eq_rows).sort_values("Date").drop_duplicates("Date",keep="last")
    final_date=eq.Date.iloc[-1]
    for sym,pos in list(positions.items()):
        cash=s.close_position(pos,final_date,pos.last_price,"END_OF_TEST",cash,trades)
    eq.loc[eq.index[-1],["Equity","Cash","HoldingsValue","Exposure","OpenPositions","PartiallyBookedOpenPositions"]]=[cash,cash,0.0,0.0,0,0]
    return eq,pd.DataFrame(trades),pd.DataFrame(partials)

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

def yearly(eq,tr):
    e=eq.sort_values("Date").copy()
    t=tr.copy()
    t["ExitDate"]=pd.to_datetime(t["ExitDate"])
    out=[]
    for y in sorted(e.Date.dt.year.unique()):
        ey=e[e.Date.dt.year==y].copy()
        first=ey.Date.iloc[0]
        prev=e[e.Date<first]
        se=float(prev.iloc[-1].Equity) if not prev.empty else INITIAL
        ee=float(ey.iloc[-1].Equity)
        vals=np.concatenate([[se],ey.Equity.to_numpy(float)])
        dd=vals/np.maximum.accumulate(vals)-1
        ty=t[t.ExitDate.dt.year==y]
        out.append({
            "year":int(y),
            "return":float(ee/se-1),
            "max_drawdown":float(dd.min()),
            "trades":int(len(ty)),
            "win_rate":float((ty.PnL>0).mean()) if len(ty) else None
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
