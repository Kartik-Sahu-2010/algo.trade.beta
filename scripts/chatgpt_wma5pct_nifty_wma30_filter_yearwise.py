#!/usr/bin/env python3
"""
Continuous WMA1/45 strategy from 2000 with NIFTY regime filter.

Stock rules:
- Low WMA1 crosses above Low WMA45; enter at same-day close.
- Initial stop = entry - min(2*ATR14, 5% of entry).
- At +5%, sell 50% of original whole-share position.
- After partial booking, stop is disabled.
- Remaining 50% exits only on bearish Low WMA9/WMA20 crossover at same-day close.

NIFTY filter:
- Compute WMA30 on NIFTY 50 daily Close.
- New entries allowed only when NIFTY Close > NIFTY WMA30.
- Existing positions are NOT force-exited when NIFTY drops below WMA30.

Reports year-wise return, max DD, win rate, max win/loss streak.
"""
from pathlib import Path
from dataclasses import dataclass
from typing import Dict, List
import argparse, json, math, re
import numpy as np
import pandas as pd
import yfinance as yf
import chatgpt_wma_backtest_v2 as s

START=pd.Timestamp("2000-01-01")
NIFTY_FETCH_START="1999-01-01"
INITIAL=300_000.0
s.PARTIAL_TARGET_PCT=0.05
s.PARTIAL_FRACTION=0.50
s.MAX_STOP_PCT=0.05

def norm(x): return re.sub(r"[^A-Za-z0-9]","",x).lower()

def wma(series,n):
    w=np.arange(1,n+1,dtype=float)
    return series.rolling(n).apply(lambda x: float(np.dot(x,w)/w.sum()),raw=True)

def load_nifty():
    d=yf.download("^NSEI",start=NIFTY_FETCH_START,end="2026-09-12",
                  auto_adjust=False,progress=False,threads=False)
    if d.empty:
        raise RuntimeError("Failed to download ^NSEI from Yahoo Finance")
    if isinstance(d.columns,pd.MultiIndex):
        d.columns=[c[0] for c in d.columns]
    d=d.reset_index()
    d["Date"]=pd.to_datetime(d["Date"]).dt.tz_localize(None)
    d["NiftyClose"]=pd.to_numeric(d["Close"],errors="coerce")
    d["NiftyWMA30"]=wma(d["NiftyClose"],30)
    d["NiftyAboveWMA30"]=d["NiftyClose"]>d["NiftyWMA30"]
    return d[["Date","NiftyClose","NiftyWMA30","NiftyAboveWMA30"]].dropna()

@dataclass
class Position:
    symbol:str
    original_shares:int
    remaining_shares:int
    entry_date:pd.Timestamp
    entry_price:float
    stop_price:float
    target_price:float
    atr_at_entry:float
    invested:float
    last_price:float
    target_done:bool=False
    target_date:pd.Timestamp|None=None
    target_price_realized:float|None=None
    target_shares:int=0
    realized_pnl:float=0.0
    realized_proceeds:float=0.0

def close_position(pos,date,px,reason,cash,trades):
    shares=pos.remaining_shares
    proceeds=shares*px
    pnl=(px-pos.entry_price)*shares
    pos.realized_proceeds+=proceeds
    pos.realized_pnl+=pnl
    cash+=proceeds
    total_cost=pos.entry_price*pos.original_shares
    trades.append({
        "Symbol":pos.symbol,"EntryDate":pos.entry_date,"ExitDate":date,
        "EntryPrice":pos.entry_price,
        "WeightedExitPrice":pos.realized_proceeds/pos.original_shares,
        "OriginalShares":pos.original_shares,
        "PartialBooked":bool(pos.target_done and pos.target_shares>0),
        "PartialDate":pos.target_date,"PartialPrice":pos.target_price_realized,
        "PartialShares":pos.target_shares,
        "FinalExitPrice":px,"FinalExitShares":shares,
        "Invested":pos.invested,"PnL":pos.realized_pnl,
        "ReturnPct":pos.realized_pnl/total_cost if total_cost else 0.0,
        "HoldingCalendarDays":int((date-pos.entry_date).days),
        "ATRAtEntry":pos.atr_at_entry,"StopPrice":pos.stop_price,
        "TargetPrice":pos.target_price,"ExitReason":reason
    })
    pos.remaining_shares=0
    return cash

def backtest(all_data,nifty):
    cash=INITIAL
    positions:Dict[str,Position]={}
    trades:List[dict]=[]
    partials:List[dict]=[]
    eqrows=[]
    skipped_signals=0
    allowed_signals=0

    nifty_map={r.Date:r for r in nifty.itertuples(index=False)}
    all_data=all_data.sort_values(["Date","Symbol"]).reset_index(drop=True)

    for date,day in all_data.groupby("Date",sort=True):
        rows={r.Symbol:r for r in day.itertuples(index=False)}
        nr=nifty_map.get(pd.Timestamp(date))
        nifty_ok=bool(nr.NiftyAboveWMA30) if nr is not None else False
        nifty_close=float(nr.NiftyClose) if nr is not None else np.nan
        nifty_wma=float(nr.NiftyWMA30) if nr is not None else np.nan

        for sym,pos in positions.items():
            r=rows.get(sym)
            if r is not None and np.isfinite(r.Close):
                pos.last_price=float(r.Close)

        exits=[]
        for sym,pos in list(positions.items()):
            r=rows.get(sym)
            if r is None or date<=pos.entry_date: continue
            o,h,l,c=map(float,[r.Open,r.High,r.Low,r.Close])

            if not pos.target_done:
                if o<=pos.stop_price:
                    cash=close_position(pos,date,o,"STOP_GAP_BEFORE_5PCT",cash,trades); exits.append(sym); continue
                stop_hit=l<=pos.stop_price
                target_hit=h>=pos.target_price
                if stop_hit and target_hit:
                    cash=close_position(pos,date,pos.stop_price,"STOP_BOTH_HIT_BEFORE_5PCT",cash,trades); exits.append(sym); continue
                if stop_hit:
                    cash=close_position(pos,date,pos.stop_price,"STOP_BEFORE_5PCT",cash,trades); exits.append(sym); continue
                if o>=pos.target_price or target_hit:
                    pp=o if o>=pos.target_price else pos.target_price
                    n=min(int(math.floor(pos.original_shares*s.PARTIAL_FRACTION)),pos.remaining_shares)
                    pos.target_done=True
                    pos.target_date=date
                    pos.target_price_realized=pp
                    pos.target_shares=n
                    if n>0:
                        proceeds=n*pp
                        pnl=(pp-pos.entry_price)*n
                        cash+=proceeds
                        pos.realized_proceeds+=proceeds
                        pos.realized_pnl+=pnl
                        pos.remaining_shares-=n
                        partials.append({"Symbol":sym,"Date":date,"Price":pp,"Shares":n,
                                         "EntryPrice":pos.entry_price,
                                         "ReturnPctOnPartialLeg":pp/pos.entry_price-1.0})

            if pos.target_done and pos.remaining_shares>0 and bool(r.Bear9_20):
                cash=close_position(pos,date,c,"BEAR_9_20_AFTER_5PCT",cash,trades); exits.append(sym); continue

        for sym in set(exits):
            positions.pop(sym,None)

        raw=[]
        for r in day.itertuples(index=False):
            if (bool(r.Bull1_45) and r.Symbol not in positions and
                np.isfinite(r.ATR14) and float(r.ATR14)>0 and float(r.Close)>0):
                raw.append(r)

        if raw:
            if nifty_ok:
                candidates=raw
                allowed_signals+=len(raw)
            else:
                candidates=[]
                skipped_signals+=len(raw)
        else:
            candidates=[]

        if candidates and cash>0:
            allocation=cash/len(candidates)
            for r in candidates:
                px=float(r.Close)
                shares=int(math.floor(allocation/px))
                if shares<=0: continue
                cost=shares*px
                if cost>cash+1e-9:
                    shares=int(math.floor(cash/px)); cost=shares*px
                if shares<=0: continue
                atr=float(r.ATR14)
                stop_distance=min(s.ATR_MULT*atr,s.MAX_STOP_PCT*px)
                cash-=cost
                positions[r.Symbol]=Position(
                    r.Symbol,shares,shares,date,px,px-stop_distance,
                    px*(1+s.PARTIAL_TARGET_PCT),atr,cost,px
                )

        holdings=sum(p.remaining_shares*p.last_price for p in positions.values())
        equity=cash+holdings
        eqrows.append({
            "Date":date,"Equity":equity,"Cash":cash,"HoldingsValue":holdings,
            "Exposure":holdings/equity if equity>0 else 0.0,
            "OpenPositions":len(positions),
            "PartiallyBookedOpenPositions":sum(1 for p in positions.values() if p.target_done),
            "NiftyClose":nifty_close,"NiftyWMA30":nifty_wma,"NiftyAboveWMA30":nifty_ok
        })

    eq=pd.DataFrame(eqrows).sort_values("Date").drop_duplicates("Date",keep="last")
    final_date=eq.Date.iloc[-1]
    for sym,pos in list(positions.items()):
        cash=close_position(pos,final_date,pos.last_price,"END_OF_TEST",cash,trades)
    eq.loc[eq.index[-1],["Equity","Cash","HoldingsValue","Exposure","OpenPositions","PartiallyBookedOpenPositions"]]=[cash,cash,0.0,0.0,0,0]
    return eq,pd.DataFrame(trades),pd.DataFrame(partials),skipped_signals,allowed_signals

def streaks(t):
    if t.empty:return 0,0
    t=t.sort_values(["ExitDate","EntryDate","Symbol"])
    signs=np.where(t.PnL.to_numpy()>0,1,np.where(t.PnL.to_numpy()<0,-1,0))
    bw=bl=cw=cl=0
    for z in signs:
        if z>0: cw+=1;cl=0;bw=max(bw,cw)
        elif z<0: cl+=1;cw=0;bl=max(bl,cl)
        else: cw=cl=0
    return int(bw),int(bl)

def yearly_dd(ey,start_equity):
    vals=np.concatenate([[float(start_equity)],ey.Equity.astype(float).to_numpy()])
    peak=np.maximum.accumulate(vals)
    return float((vals/peak-1).min())

def main():
    ap=argparse.ArgumentParser(); ap.add_argument("--data-dir",required=True); ap.add_argument("--out-dir",required=True)
    a=ap.parse_args(); out=Path(a.out_dir); out.mkdir(parents=True,exist_ok=True)

    nifty=load_nifty()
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

    eq,tr,pa,skipped,allowed=backtest(data,nifty)
    tr["ExitDate"]=pd.to_datetime(tr["ExitDate"]); tr["EntryDate"]=pd.to_datetime(tr["EntryDate"])
    if not pa.empty: pa["Date"]=pd.to_datetime(pa["Date"])

    rows=[]
    for year in sorted(eq.Date.dt.year.unique()):
        ey=eq[eq.Date.dt.year==year]
        first_date=pd.Timestamp(ey.Date.iloc[0])
        prev=eq[eq.Date<first_date]
        start_eq=float(prev.Equity.iloc[-1]) if not prev.empty else INITIAL
        end_eq=float(ey.Equity.iloc[-1])
        ty=tr[tr.ExitDate.dt.year==year].copy()
        n=len(ty); wins=int((ty.PnL>0).sum()); losses=int((ty.PnL<0).sum()); be=int((ty.PnL==0).sum())
        mw,ml=streaks(ty)
        rows.append({
            "year":int(year),
            "start_equity":start_eq,
            "end_equity":end_eq,
            "portfolio_return":float(end_eq/start_eq-1),
            "max_drawdown":yearly_dd(ey,start_eq),
            "closed_positions":int(n),
            "wins":wins,"losses":losses,"breakeven":be,
            "win_rate":float(wins/n) if n else None,
            "max_win_streak":mw,"max_loss_streak":ml,
            "nifty_days_above_wma30_pct":float(ey.NiftyAboveWMA30.mean()) if len(ey) else None
        })

    overall={
        "start_equity":INITIAL,
        "end_equity":float(eq.Equity.iloc[-1]),
        "total_return":float(eq.Equity.iloc[-1]/INITIAL-1),
        "skipped_entry_signals":int(skipped),
        "allowed_entry_signals":int(allowed),
        "filter":"new entries only when NIFTY Close > NIFTY WMA30"
    }
    pd.DataFrame(rows).to_csv(out/"year_wise_filtered.csv",index=False)
    eq.to_csv(out/"equity_curve_filtered.csv",index=False)
    tr.to_csv(out/"trades_filtered.csv",index=False)
    nifty.to_csv(out/"nifty_wma30.csv",index=False)
    with open(out/"result.json","w") as f: json.dump({"overall":overall,"years":rows},f,indent=2,allow_nan=False)
    print(json.dumps({"overall":overall,"years":rows},indent=2,allow_nan=False))

if __name__=="__main__": main()
