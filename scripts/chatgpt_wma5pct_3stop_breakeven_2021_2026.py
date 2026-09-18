#!/usr/bin/env python3
"""
WMA1/45 + 5% half-book + 3% capped initial stop + break-even runner stop.
2021-01-01 through latest data. Same universe/data/position sizing as prior tests.

Rules:
- Low WMA1 bullish crossover above Low WMA45; buy same-day close.
- Initial stop = entry - min(2*ATR14, 3% of entry).
- Before target, if stop and +5% target both touched on same daily candle, stop assumed first.
- At +5%, sell 50% of original whole-share position.
- Starting NEXT bar, remaining shares have stop at entry price (break-even).
- Runner exits on break-even stop OR bearish Low WMA9/WMA20 crossover; intraday stop has priority.
- Gap below break-even exits at open.
- Whole shares, full compounding, same-day new signals split available cash equally.
- No brokerage, taxes, slippage, dividends, or cash interest.
"""
from __future__ import annotations
from pathlib import Path
from dataclasses import dataclass
from typing import Dict, List
import argparse, json, math, re
import numpy as np
import pandas as pd
import chatgpt_wma_backtest_v2 as b

START = pd.Timestamp("2021-01-01")
INITIAL_CAPITAL = 300_000.0
TARGET = 0.05
PARTIAL = 0.50
ATR_MULT = 2.0
STOP_CAP = 0.03

def norm(x): return re.sub(r"[^A-Za-z0-9]","",x).lower()

@dataclass
class Position:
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

def close_position(pos, exit_date, exit_price, reason, cash, trades):
    shares=pos.remaining_shares
    proceeds=shares*exit_price
    pnl_leg=(exit_price-pos.entry_price)*shares
    pos.realized_proceeds += proceeds
    pos.realized_pnl += pnl_leg
    cash += proceeds
    total_cost=pos.entry_price*pos.original_shares
    trades.append({
        "Symbol":pos.symbol,"EntryDate":pos.entry_date,"ExitDate":exit_date,
        "EntryPrice":pos.entry_price,
        "WeightedExitPrice":pos.realized_proceeds/pos.original_shares,
        "OriginalShares":pos.original_shares,
        "PartialBooked":bool(pos.target_done and pos.target_shares>0),
        "PartialDate":pos.target_date,"PartialPrice":pos.target_price_realized,
        "PartialShares":pos.target_shares,"FinalExitPrice":exit_price,
        "FinalExitShares":shares,"Invested":pos.invested,"PnL":pos.realized_pnl,
        "ReturnPct":pos.realized_pnl/total_cost if total_cost else 0.0,
        "HoldingCalendarDays":int((exit_date-pos.entry_date).days),
        "ATRAtEntry":pos.atr_at_entry,"StopPrice":pos.stop_price,
        "TargetPrice":pos.target_price,"ExitReason":reason
    })
    pos.remaining_shares=0
    return cash

def backtest(all_data):
    cash=INITIAL_CAPITAL; positions={}; trades=[]; partials=[]; eq_rows=[]
    all_data=all_data.sort_values(["Date","Symbol"]).reset_index(drop=True)
    for date,day in all_data.groupby("Date",sort=True):
        rows={r.Symbol:r for r in day.itertuples(index=False)}
        for sym,pos in positions.items():
            r=rows.get(sym)
            if r is not None and np.isfinite(r.Close): pos.last_price=float(r.Close)

        exits=[]
        for sym,pos in list(positions.items()):
            r=rows.get(sym)
            if r is None or date<=pos.entry_date: continue
            o,h,l,c=map(float,[r.Open,r.High,r.Low,r.Close])

            if not pos.target_done:
                # Initial 3%/ATR stop.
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
                    n=min(int(math.floor(pos.original_shares*PARTIAL)),pos.remaining_shares)
                    pos.target_done=True; pos.target_date=date; pos.target_price_realized=pp; pos.target_shares=n
                    if n>0:
                        proceeds=n*pp; pnl=(pp-pos.entry_price)*n
                        cash+=proceeds; pos.realized_proceeds+=proceeds; pos.realized_pnl+=pnl; pos.remaining_shares-=n
                        partials.append({"Symbol":sym,"Date":date,"Price":pp,"Shares":n,"EntryPrice":pos.entry_price,
                                         "ReturnPctOnPartialLeg":pp/pos.entry_price-1.0})
                    # Break-even stop becomes active from the NEXT daily bar.
                    pos.stop_price=pos.entry_price
                    continue

            # Runner phase; do not activate new BE stop on same bar as target event.
            if pos.target_done and pos.remaining_shares>0 and date>pos.target_date:
                if o<=pos.entry_price:
                    cash=close_position(pos,date,o,"BREAKEVEN_GAP_AFTER_5PCT",cash,trades); exits.append(sym); continue
                if l<=pos.entry_price:
                    cash=close_position(pos,date,pos.entry_price,"BREAKEVEN_STOP_AFTER_5PCT",cash,trades); exits.append(sym); continue
                if bool(r.Bear9_20):
                    cash=close_position(pos,date,c,"BEAR_9_20_AFTER_5PCT",cash,trades); exits.append(sym); continue

        for sym in set(exits): positions.pop(sym,None)

        candidates=[]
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
                dist=min(ATR_MULT*atr,STOP_CAP*px)
                cash-=cost
                positions[r.Symbol]=Position(r.Symbol,n,n,date,px,px-dist,px*(1+TARGET),atr,cost,px)

        holdings=sum(p.remaining_shares*p.last_price for p in positions.values())
        equity=cash+holdings
        eq_rows.append({"Date":date,"Equity":equity,"Cash":cash,"HoldingsValue":holdings,
                        "Exposure":holdings/equity if equity>0 else 0.0,
                        "OpenPositions":len(positions),
                        "PartiallyBookedOpenPositions":sum(1 for p in positions.values() if p.target_done)})

    eq=pd.DataFrame(eq_rows).sort_values("Date").drop_duplicates("Date",keep="last")
    final_date=eq.Date.iloc[-1]
    for sym,pos in list(positions.items()):
        cash=close_position(pos,final_date,pos.last_price,"END_OF_TEST",cash,trades)
    eq.loc[eq.index[-1],["Equity","Cash","HoldingsValue","Exposure","OpenPositions","PartiallyBookedOpenPositions"]]=[cash,cash,0.0,0.0,0,0]
    return eq,pd.DataFrame(trades),pd.DataFrame(partials)

def streak(signs):
    bestw=bestl=curw=curl=0
    for s in signs:
        if s>0: curw+=1; curl=0; bestw=max(bestw,curw)
        elif s<0: curl+=1; curw=0; bestl=max(bestl,curl)
        else: curw=curl=0
    return bestw,bestl

def extra_stats(eq,tr):
    s=eq.set_index("Date").Equity.astype(float)
    peak=s.cummax(); dd=s/peak-1
    ti=dd.idxmin(); pv=float(peak.loc[ti]); pi=s.loc[:ti][np.isclose(s.loc[:ti].values,pv,rtol=0,atol=1e-8)].index[-1]
    t=tr.sort_values(["ExitDate","EntryDate","Symbol"]).copy()
    sw,sl=streak(np.where(t.PnL>0,1,np.where(t.PnL<0,-1,0)))
    return {
      "max_win_streak":int(sw),"max_loss_streak":int(sl),
      "max_drawdown_peak_date":str(pd.Timestamp(pi).date()),
      "max_drawdown_trough_date":str(pd.Timestamp(ti).date()),
      "max_drawdown_peak_equity":pv,
      "max_drawdown_trough_equity":float(s.loc[ti]),
      "exit_reason_counts":{str(k):int(v) for k,v in tr.ExitReason.value_counts().items()}
    }

def main():
    ap=argparse.ArgumentParser(); ap.add_argument("--data-dir",required=True); ap.add_argument("--out-dir",required=True)
    a=ap.parse_args(); out=Path(a.out_dir); out.mkdir(parents=True,exist_ok=True)
    fmap={}
    for p in Path(a.data_dir).glob("*.csv"): fmap.setdefault(norm(p.stem),p)
    frames=[]; coverage=[]
    for i,sym in enumerate(b.SYMBOLS,1):
        p=fmap.get(norm(sym)); matched=p is not None; usable=False; first=last=None; rows=0
        if p:
            try:
                full=b.prepare_symbol(p,sym)
                if not full.empty:
                    d=full[full.Date>=START].copy()
                    if not d.empty:
                        usable=True; first=str(d.Date.min().date()); last=str(d.Date.max().date()); rows=len(d); frames.append(d)
            except Exception as e: print("WARN",sym,e)
        coverage.append({"Rank":i,"Symbol":sym,"Matched":matched,"Usable":usable,"FirstDate":first,"LastDate":last,"Rows":rows})
    cov=pd.DataFrame(coverage); data=pd.concat(frames,ignore_index=True)
    eq,tr,pa=backtest(data)

    # Reuse base metric and bootstrap logic; metric_summary only depends on common columns.
    summary=b.metric_summary(eq,tr,pa,cov)
    monthly,yearly,monthly_df=b.periodic_returns(eq)
    mc=b.monte_carlo_block_bootstrap(monthly)
    summary["assumptions"]["partial_target_pct"]=TARGET
    summary["assumptions"]["partial_fraction"]=PARTIAL
    summary["assumptions"]["initial_stop"]="min(2*ATR14, 3% of entry)"
    summary["assumptions"]["post_partial_stop"]="break-even at entry, active from next bar"
    summary["assumptions"]["runner_exit"]="break-even stop OR bearish Low WMA9/WMA20"
    summary["diagnostics"]=extra_stats(eq,tr)

    cov.to_csv(out/"universe_coverage.csv",index=False)
    eq.to_csv(out/"equity_curve.csv",index=False)
    tr.to_csv(out/"trades.csv",index=False)
    pa.to_csv(out/"partial_bookings.csv",index=False)
    yearly.to_csv(out/"yearly_returns.csv",index=False)
    monthly_df.to_csv(out/"monthly_returns.csv",index=False)
    with open(out/"summary.json","w") as f: json.dump(summary,f,indent=2,allow_nan=False)
    with open(out/"monte_carlo.json","w") as f: json.dump(mc,f,indent=2,allow_nan=False)
    with open(out/"result.json","w") as f: json.dump({"summary":summary,"monte_carlo":mc},f,indent=2,allow_nan=False)
    print(json.dumps({"summary":summary,"monte_carlo":mc},indent=2,allow_nan=False))

if __name__=="__main__": main()
