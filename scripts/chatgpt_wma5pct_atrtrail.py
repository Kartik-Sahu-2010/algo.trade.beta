#!/usr/bin/env python3
"""
WMA1/45 +5% half-book + 2xATR trailing runner stop.

Rules:
- Entry: Low WMA1 crosses above Low WMA45; buy at same-day close.
- Before +5%: stop = min(2*ATR14, 5% of entry), same as chosen baseline.
- At +5%: sell 50% of original whole-share position.
- After partial booking: runner gets a trailing stop.
  * Initial trail = partial fill price - 2*ATR14 on booking day.
  * From the NEXT session onward, the prior trail is executable intraday.
  * If open gaps below trail -> exit at open.
  * Else if low touches trail -> exit at trail.
  * After surviving the day, high-water mark and current ATR14 update the trail:
        trail = max(old_trail, highest_high_since_partial - 2*ATR14)
    Therefore the trail never moves downward.
- Runner also exits on bearish Low WMA9/WMA20 crossover at same-day close,
  whichever occurs first.
- If stop and +5% target are both touched before partial booking on one daily bar,
  conservative assumption: stop first.
- No brokerage/taxes/slippage/dividends/cash interest.
"""
from __future__ import annotations
import argparse, json, math, re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List
import numpy as np
import pandas as pd
import chatgpt_wma_backtest_v2 as base

CAPITAL = 300_000.0
TARGET = 0.05
PARTIAL = 0.50
ATR_MULT = 2.0
MAX_STOP_PCT = 0.05
RECENT_START = pd.Timestamp("2021-01-01")

def norm(x): return re.sub(r"[^A-Za-z0-9]","",x).lower()

@dataclass
class Pos:
    symbol: str
    original_shares: int
    remaining_shares: int
    entry_date: pd.Timestamp
    entry_price: float
    stop_price: float
    target_price: float
    atr_at_entry: float
    invested: float
    last_price: float
    target_done: bool=False
    target_date: pd.Timestamp|None=None
    target_price_realized: float|None=None
    target_shares: int=0
    realized_pnl: float=0.0
    realized_proceeds: float=0.0
    high_since_partial: float|None=None
    trail_stop: float|None=None

def close_pos(p,date,px,reason,cash,trades):
    n=p.remaining_shares
    proceeds=n*px
    pnl=(px-p.entry_price)*n
    p.realized_proceeds += proceeds
    p.realized_pnl += pnl
    cash += proceeds
    total_cost=p.entry_price*p.original_shares
    trades.append({
        "Symbol":p.symbol,"EntryDate":p.entry_date,"ExitDate":date,
        "EntryPrice":p.entry_price,"OriginalShares":p.original_shares,
        "PartialBooked":bool(p.target_done and p.target_shares>0),
        "PartialDate":p.target_date,"PartialPrice":p.target_price_realized,
        "PartialShares":p.target_shares,"FinalExitPrice":px,"FinalExitShares":n,
        "Invested":p.invested,"PnL":p.realized_pnl,
        "ReturnPct":p.realized_pnl/total_cost if total_cost else 0.0,
        "HoldingCalendarDays":int((date-p.entry_date).days),
        "InitialStopPrice":p.stop_price,"FinalTrailStop":p.trail_stop,
        "HighestSincePartial":p.high_since_partial,"ExitReason":reason,
    })
    p.remaining_shares=0
    return cash

def backtest(data: pd.DataFrame):
    cash=CAPITAL
    positions: Dict[str,Pos]={}
    trades: List[dict]=[]
    partials: List[dict]=[]
    eqrows=[]
    data=data.sort_values(["Date","Symbol"]).reset_index(drop=True)

    for date,day in data.groupby("Date",sort=True):
        rows={r.Symbol:r for r in day.itertuples(index=False)}
        for s,p in positions.items():
            r=rows.get(s)
            if r is not None and np.isfinite(r.Close):
                p.last_price=float(r.Close)

        gone=[]
        for s,p in list(positions.items()):
            r=rows.get(s)
            if r is None or date<=p.entry_date: continue
            o,h,l,c=map(float,[r.Open,r.High,r.Low,r.Close])
            atr=float(r.ATR14) if np.isfinite(r.ATR14) else None

            if not p.target_done:
                if o <= p.stop_price:
                    cash=close_pos(p,date,o,"STOP_GAP_BEFORE_TARGET",cash,trades); gone.append(s); continue
                stop_hit=l <= p.stop_price
                target_hit=h >= p.target_price
                if stop_hit and target_hit:
                    cash=close_pos(p,date,p.stop_price,"STOP_BOTH_HIT_BEFORE_TARGET",cash,trades); gone.append(s); continue
                if stop_hit:
                    cash=close_pos(p,date,p.stop_price,"STOP_BEFORE_TARGET",cash,trades); gone.append(s); continue
                if o >= p.target_price or target_hit:
                    pp=o if o>=p.target_price else p.target_price
                    n=min(int(math.floor(p.original_shares*PARTIAL)),p.remaining_shares)
                    p.target_done=True; p.target_date=date; p.target_price_realized=pp; p.target_shares=n
                    if n>0:
                        proceeds=n*pp
                        pnl=(pp-p.entry_price)*n
                        cash+=proceeds; p.realized_proceeds+=proceeds; p.realized_pnl+=pnl; p.remaining_shares-=n
                        partials.append({"Symbol":s,"Date":date,"Price":pp,"Shares":n,"EntryPrice":p.entry_price})
                    # Avoid same-bar high/low lookahead. Trail starts from actual partial fill and is active next session.
                    p.high_since_partial=pp
                    if atr is not None and atr>0:
                        p.trail_stop=pp - ATR_MULT*atr

                    # Preserve original behavior that a same-day bearish 9/20 close can close the runner.
                    if p.remaining_shares>0 and bool(r.Bear9_20):
                        cash=close_pos(p,date,c,"BEAR_9_20_AFTER_TARGET",cash,trades); gone.append(s); continue

            else:
                # Existing trail is based only on information available before today's bar.
                if p.trail_stop is not None:
                    if o <= p.trail_stop:
                        cash=close_pos(p,date,o,"ATR_TRAIL_GAP_AFTER_TARGET",cash,trades); gone.append(s); continue
                    if l <= p.trail_stop:
                        cash=close_pos(p,date,p.trail_stop,"ATR_TRAIL_AFTER_TARGET",cash,trades); gone.append(s); continue

                if bool(r.Bear9_20):
                    cash=close_pos(p,date,c,"BEAR_9_20_AFTER_TARGET",cash,trades); gone.append(s); continue

                # Survived today's executable exits: update high-water and next-session trail.
                if atr is not None and atr>0:
                    p.high_since_partial=max(float(p.high_since_partial),h) if p.high_since_partial is not None else h
                    candidate=p.high_since_partial - ATR_MULT*atr
                    p.trail_stop=candidate if p.trail_stop is None else max(p.trail_stop,candidate)

        for s in set(gone): positions.pop(s,None)

        candidates=[]
        for r in day.itertuples(index=False):
            if bool(r.Bull1_45) and r.Symbol not in positions and np.isfinite(r.ATR14) and float(r.ATR14)>0 and float(r.Close)>0:
                candidates.append(r)
        if candidates and cash>0:
            allocation=cash/len(candidates)
            for r in candidates:
                px=float(r.Close)
                n=int(math.floor(allocation/px))
                if n<=0: continue
                cost=n*px
                if cost>cash:
                    n=int(math.floor(cash/px)); cost=n*px
                if n<=0: continue
                atr=float(r.ATR14)
                stop_dist=min(ATR_MULT*atr,MAX_STOP_PCT*px)
                cash-=cost
                positions[r.Symbol]=Pos(
                    symbol=r.Symbol,original_shares=n,remaining_shares=n,
                    entry_date=date,entry_price=px,stop_price=px-stop_dist,
                    target_price=px*(1+TARGET),atr_at_entry=atr,invested=cost,last_price=px
                )

        hv=sum(p.remaining_shares*p.last_price for p in positions.values())
        equity=cash+hv
        eqrows.append({"Date":date,"Equity":equity,"Cash":cash,"HoldingsValue":hv,
                       "Exposure":hv/equity if equity>0 else 0.0,
                       "OpenPositions":len(positions),
                       "PartiallyBookedOpenPositions":sum(1 for p in positions.values() if p.target_done)})

    eq=pd.DataFrame(eqrows).sort_values("Date").drop_duplicates("Date",keep="last")
    final_date=eq.Date.iloc[-1]
    for s,p in list(positions.items()):
        cash=close_pos(p,final_date,p.last_price,"END_OF_TEST",cash,trades)
    eq.loc[eq.index[-1],["Equity","Cash","HoldingsValue","Exposure","OpenPositions","PartiallyBookedOpenPositions"]]=[cash,cash,0,0,0,0]
    t=pd.DataFrame(trades)
    if not t.empty:t=t.sort_values(["ExitDate","Symbol"]).reset_index(drop=True)
    return eq,t,pd.DataFrame(partials)

def streak(t):
    if t.empty:return {"win":0,"loss":0}
    t=t.sort_values(["ExitDate","EntryDate","Symbol"]).reset_index(drop=True)
    signs=np.where(t.PnL>0,1,np.where(t.PnL<0,-1,0))
    bw=bl=cw=cl=0
    for x in signs:
        if x==1:cw+=1;cl=0
        elif x==-1:cl+=1;cw=0
        else:cw=cl=0
        bw=max(bw,cw);bl=max(bl,cl)
    return {"win":int(bw),"loss":int(bl)}

def summary(eq,t,p):
    e=eq.set_index("Date").Equity.astype(float)
    first,last=e.index.min(),e.index.max()
    years=max((last-first).days/365.2425,1/365.2425)
    final=float(e.iloc[-1]); total=final/CAPITAL-1
    cagr=(final/CAPITAL)**(1/years)-1
    peak=e.cummax(); dd=e/peak-1; trough_i=dd.idxmin()
    trough=float(e.loc[trough_i]); maxdd=float(dd.loc[trough_i])
    pre=e.loc[:trough_i]; peakval=float(pre.max()); peakdate=pre[pre==peakval].index[-1]
    d=e.pct_change().dropna(); sd=float(d.std(ddof=1)); neg=d[d<0]; dsd=float(neg.std(ddof=1))
    wins=t.PnL>0 if not t.empty else pd.Series(dtype=bool)
    losses=t.PnL<0 if not t.empty else pd.Series(dtype=bool)
    gp=float(t.loc[wins,"PnL"].sum()) if len(t) else 0.0
    gl=float(-t.loc[losses,"PnL"].sum()) if len(t) else 0.0
    st=streak(t)
    return {
      "period":{"start":str(first.date()),"end":str(last.date()),"years":years},
      "portfolio":{"end_capital":final,"total_return":total,"cagr":cagr,"max_drawdown":maxdd,
                   "max_dd_peak_date":str(pd.Timestamp(peakdate).date()),"max_dd_peak_equity":peakval,
                   "max_dd_trough_date":str(pd.Timestamp(trough_i).date()),"max_dd_trough_equity":trough,
                   "annualized_volatility":sd*np.sqrt(252) if sd>0 else None,
                   "sharpe_like":float(d.mean()/sd*np.sqrt(252)) if sd>0 else None,
                   "sortino_like":float(d.mean()/dsd*np.sqrt(252)) if dsd>0 else None},
      "trades":{"closed":int(len(t)),"win_rate":float(wins.mean()) if len(t) else None,
                "partial_bookings":int(len(p)),"profit_factor":gp/gl if gl>0 else None,
                "avg_return":float(t.ReturnPct.mean()) if len(t) else None,
                "median_return":float(t.ReturnPct.median()) if len(t) else None,
                "best_return":float(t.ReturnPct.max()) if len(t) else None,
                "worst_return":float(t.ReturnPct.min()) if len(t) else None,
                "longest_win_streak":st["win"],"longest_loss_streak":st["loss"],
                "exit_reasons":{str(k):int(v) for k,v in t.ExitReason.value_counts().items()} if len(t) else {}}
    }

def main():
    ap=argparse.ArgumentParser();ap.add_argument("--data-dir",required=True);ap.add_argument("--out-dir",required=True);a=ap.parse_args()
    out=Path(a.out_dir);out.mkdir(parents=True,exist_ok=True)
    fmap={}
    for q in Path(a.data_dir).glob("*.csv"):fmap.setdefault(norm(q.stem),q)
    frames=[]; coverage=[]
    for i,sym in enumerate(base.SYMBOLS,1):
        q=fmap.get(norm(sym));usable=False
        if q:
            try:
                d=base.prepare_symbol(q,sym)
                if not d.empty:frames.append(d);usable=True
            except Exception as ex: print("WARN",sym,ex)
        coverage.append({"Rank":i,"Symbol":sym,"Matched":q is not None,"Usable":usable})
    all_data=pd.concat(frames,ignore_index=True).sort_values(["Date","Symbol"])
    last=pd.Timestamp(all_data.Date.max())

    recent=all_data[all_data.Date>=RECENT_START].copy()
    eq,t,p=backtest(recent); recent_s=summary(eq,t,p)
    eq.to_csv(out/"recent_equity.csv",index=False);t.to_csv(out/"recent_trades.csv",index=False)

    buckets=[]
    y=1995
    while y<=last.year:
        st=pd.Timestamp(f"{y}-01-01"); en=min(pd.Timestamp(f"{y+4}-12-31"),last)
        d=all_data[(all_data.Date>=st)&(all_data.Date<=en)].copy()
        if not d.empty:
            beq,bt,bp=backtest(d); bs=summary(beq,bt,bp); bs["bucket"]=f"{y}-{en.year}"; buckets.append(bs)
        y+=5

    result={
      "strategy":{"target_pct":TARGET,"partial_fraction":PARTIAL,
                  "pre_target_stop":"min(2*ATR14,5% entry)",
                  "post_target_stop":"trailing highest since partial - 2*current ATR14; never down; executable from next session",
                  "runner_other_exit":"bearish Low WMA9/WMA20",
                  "costs":"excluded","initial_capital":CAPITAL,
                  "universe":"same current top-300 NSE universe; survivorship/look-ahead biased historically"},
      "recent_2021_2026":recent_s,
      "five_year_buckets":buckets
    }
    with open(out/"result.json","w") as f:json.dump(result,f,indent=2,allow_nan=False)
    pd.DataFrame(coverage).to_csv(out/"coverage.csv",index=False)
    print(json.dumps(result,indent=2,allow_nan=False))
if __name__=="__main__":main()
