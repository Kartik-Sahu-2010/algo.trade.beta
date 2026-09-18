#!/usr/bin/env python3
"""
Supertrend(45,2) with +5% half-book and Supertrend runner exit.

Rules:
- Standard long-only Supertrend(45,2).
- Enter at same-day close on bearish -> bullish Supertrend flip.
- No separate stop-loss.
- Starting from the next bar, when price first reaches +5% vs entry, sell 50% of original whole-share position.
- Remaining shares stay open until Supertrend flips bullish -> bearish; exit at same-day close.
- If +5% is touched intraday on the same bar that closes with a bearish Supertrend flip,
  book the partial first, then exit the remaining shares at that close.
- INR 300,000 initial capital, whole shares, available cash split equally among same-day signals.
- Full compounding; no brokerage, taxes, slippage, dividends, or cash interest.
"""
from __future__ import annotations
from pathlib import Path
from dataclasses import dataclass
import argparse, json, math, re
import numpy as np
import pandas as pd
import chatgpt_wma_backtest_v2 as b
import chatgpt_supertrend45_2_2021_2026 as st

START=pd.Timestamp("2021-01-01")
INITIAL_CAPITAL=300_000.0
TARGET=0.05
PARTIAL=0.50

def norm(x): return re.sub(r"[^A-Za-z0-9]","",x).lower()

@dataclass
class Position:
    symbol:str
    original_shares:int
    remaining_shares:int
    entry_date:pd.Timestamp
    entry_price:float
    invested:float
    last_price:float
    target_done:bool=False
    target_date:pd.Timestamp|None=None
    target_price_realized:float|None=None
    target_shares:int=0
    realized_pnl:float=0.0
    realized_proceeds:float=0.0

def close_position(p,date,px,reason,cash,trades):
    n=p.remaining_shares
    proceeds=n*px
    pnl=(px-p.entry_price)*n
    p.realized_proceeds+=proceeds
    p.realized_pnl+=pnl
    cash+=proceeds
    total_cost=p.entry_price*p.original_shares
    trades.append({
        "Symbol":p.symbol,"EntryDate":p.entry_date,"ExitDate":date,
        "EntryPrice":p.entry_price,
        "WeightedExitPrice":p.realized_proceeds/p.original_shares,
        "OriginalShares":p.original_shares,
        "PartialBooked":bool(p.target_done and p.target_shares>0),
        "PartialDate":p.target_date,"PartialPrice":p.target_price_realized,
        "PartialShares":p.target_shares,
        "FinalExitPrice":px,"FinalExitShares":n,
        "Invested":p.invested,"PnL":p.realized_pnl,
        "ReturnPct":p.realized_pnl/total_cost if total_cost else 0.0,
        "HoldingCalendarDays":int((date-p.entry_date).days),
        "ATRAtEntry":np.nan,"StopPrice":np.nan,
        "TargetPrice":p.entry_price*(1+TARGET),
        "ExitReason":reason
    })
    p.remaining_shares=0
    return cash

def backtest(all_data):
    cash=INITIAL_CAPITAL; pos={}; trades=[]; partials=[]; eqrows=[]
    all_data=all_data.sort_values(["Date","Symbol"]).reset_index(drop=True)

    for date,day in all_data.groupby("Date",sort=True):
        rows={r.Symbol:r for r in day.itertuples(index=False)}
        for sym,p in pos.items():
            r=rows.get(sym)
            if r is not None and np.isfinite(r.Close):
                p.last_price=float(r.Close)

        exits=[]
        for sym,p in list(pos.items()):
            r=rows.get(sym)
            if r is None or date<=p.entry_date:
                continue
            o,h,c=map(float,[r.Open,r.High,r.Close])

            if not p.target_done:
                target_px=p.entry_price*(1+TARGET)
                if o>=target_px or h>=target_px:
                    fill=o if o>=target_px else target_px
                    n=min(int(math.floor(p.original_shares*PARTIAL)),p.remaining_shares)
                    p.target_done=True
                    p.target_date=date
                    p.target_price_realized=fill
                    p.target_shares=n
                    if n>0:
                        proceeds=n*fill
                        pnl=(fill-p.entry_price)*n
                        cash+=proceeds
                        p.realized_proceeds+=proceeds
                        p.realized_pnl+=pnl
                        p.remaining_shares-=n
                        partials.append({
                            "Symbol":sym,"Date":date,"Price":fill,"Shares":n,
                            "EntryPrice":p.entry_price,
                            "ReturnPctOnPartialLeg":fill/p.entry_price-1.0
                        })

            if bool(r.BearFlip) and p.remaining_shares>0:
                cash=close_position(p,date,c,"SUPERTREND_BEAR_FLIP",cash,trades)
                exits.append(sym)

        for sym in exits:
            pos.pop(sym,None)

        candidates=[r for r in day.itertuples(index=False)
                    if bool(r.BullFlip) and r.Symbol not in pos and float(r.Close)>0]
        if candidates and cash>0:
            alloc=cash/len(candidates)
            for r in candidates:
                px=float(r.Close)
                n=int(math.floor(alloc/px))
                if n<=0: continue
                cost=n*px
                if cost>cash+1e-9:
                    n=int(math.floor(cash/px)); cost=n*px
                if n<=0: continue
                cash-=cost
                pos[r.Symbol]=Position(r.Symbol,n,n,date,px,cost,px)

        holdings=sum(p.remaining_shares*p.last_price for p in pos.values())
        equity=cash+holdings
        eqrows.append({
            "Date":date,"Equity":equity,"Cash":cash,"HoldingsValue":holdings,
            "Exposure":holdings/equity if equity>0 else 0.0,
            "OpenPositions":len(pos),
            "PartiallyBookedOpenPositions":sum(1 for p in pos.values() if p.target_done)
        })

    eq=pd.DataFrame(eqrows).sort_values("Date").drop_duplicates("Date",keep="last")
    final_date=eq.Date.iloc[-1]
    for sym,p in list(pos.items()):
        cash=close_position(p,final_date,p.last_price,"END_OF_TEST",cash,trades)
    eq.loc[eq.index[-1],["Equity","Cash","HoldingsValue","Exposure","OpenPositions","PartiallyBookedOpenPositions"]]=[cash,cash,0.0,0.0,0,0]
    return eq,pd.DataFrame(trades),pd.DataFrame(partials)

def streak(signs):
    bw=bl=cw=cl=0
    for x in signs:
        if x>0: cw+=1;cl=0;bw=max(bw,cw)
        elif x<0: cl+=1;cw=0;bl=max(bl,cl)
        else: cw=cl=0
    return bw,bl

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
        p=fmap.get(norm(sym)); matched=p is not None
        usable=False; first=last=None; rows=0
        if p:
            try:
                full=st.prepare_symbol(p,sym)
                if not full.empty:
                    d=full[full.Date>=START].copy()
                    if not d.empty:
                        usable=True; first=str(d.Date.min().date()); last=str(d.Date.max().date()); rows=len(d)
                        frames.append(d)
            except Exception as e:
                print("WARN",sym,e)
        coverage.append({"Rank":i,"Symbol":sym,"Matched":matched,"Usable":usable,
                         "FirstDate":first,"LastDate":last,"Rows":rows})

    cov=pd.DataFrame(coverage)
    data=pd.concat(frames,ignore_index=True)
    eq,tr,pa=backtest(data)

    summary=b.metric_summary(eq,tr,pa,cov)
    monthly,yearly,monthly_df=b.periodic_returns(eq)
    mc=b.monte_carlo_block_bootstrap(monthly)

    t=tr.sort_values(["ExitDate","EntryDate","Symbol"])
    bw,bl=streak(np.where(t.PnL>0,1,np.where(t.PnL<0,-1,0)))
    summary["assumptions"]={
        "initial_capital_inr":INITIAL_CAPITAL,
        "strategy":"Supertrend(45,2), +5% book 50%, runner exits on bearish Supertrend flip",
        "entry":"bullish Supertrend flip at same-day close",
        "partial":"at +5%, sell 50% of original whole shares",
        "runner_exit":"bearish Supertrend flip at same-day close",
        "separate_stop":"none",
        "position_sizing":"whole shares; available cash split equally among same-day signals",
        "costs":"no brokerage, taxes, slippage, dividends, or cash interest",
        "universe":"same current top-300 NSE universe; survivorship-biased"
    }
    summary["diagnostics"]={"max_win_streak":int(bw),"max_loss_streak":int(bl)}

    cov.to_csv(out/"universe_coverage.csv",index=False)
    eq.to_csv(out/"equity_curve.csv",index=False)
    tr.to_csv(out/"trades.csv",index=False)
    pa.to_csv(out/"partial_bookings.csv",index=False)
    yearly.to_csv(out/"yearly_returns.csv",index=False)
    monthly_df.to_csv(out/"monthly_returns.csv",index=False)
    with open(out/"result.json","w") as f:
        json.dump({"summary":summary,"monte_carlo":mc},f,indent=2,allow_nan=False)
    print(json.dumps({"summary":summary,"monte_carlo":mc},indent=2,allow_nan=False))

if __name__=="__main__":
    main()
