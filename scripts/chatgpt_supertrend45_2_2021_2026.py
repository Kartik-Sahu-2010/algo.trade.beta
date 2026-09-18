#!/usr/bin/env python3
"""
Simple long-only Supertrend(45, 2) benchmark on the same NSE universe.

Rules:
- Standard Supertrend using ATR(45), Wilder-style EMA alpha=1/45, multiplier 2.
- Enter long at same-day close when Supertrend flips bearish -> bullish.
- Exit entire position at same-day close when Supertrend flips bullish -> bearish.
- No partial booking, no separate stop-loss, no WMA filters.
- INR 300,000 initial capital; whole shares; available cash split equally among same-day new signals.
- Full compounding. No brokerage, taxes, slippage, dividends, or cash interest.
- Period: 2021-01-01 through latest available data.
"""
from __future__ import annotations
from pathlib import Path
from dataclasses import dataclass
import argparse, json, math, re
import numpy as np
import pandas as pd
import chatgpt_wma_backtest_v2 as b

START=pd.Timestamp("2021-01-01")
INITIAL_CAPITAL=300_000.0
ATR_PERIOD=45
MULT=2.0

def norm(x): return re.sub(r"[^A-Za-z0-9]","",x).lower()

def prepare_symbol(path:Path,symbol:str)->pd.DataFrame:
    df=pd.read_csv(path,usecols=lambda c:c in {"Date","Open","High","Low","Close","Volume"})
    if df.empty: return df
    df["Date"]=pd.to_datetime(df["Date"],errors="coerce")
    for c in ["Open","High","Low","Close","Volume"]:
        if c in df: df[c]=pd.to_numeric(df[c],errors="coerce")
    df=(df.dropna(subset=["Date","Open","High","Low","Close"])
          .drop_duplicates("Date",keep="last").sort_values("Date").reset_index(drop=True))
    if len(df)<ATR_PERIOD+2: return pd.DataFrame()

    prev_close=df["Close"].shift(1)
    tr=pd.concat([
        df["High"]-df["Low"],
        (df["High"]-prev_close).abs(),
        (df["Low"]-prev_close).abs()
    ],axis=1).max(axis=1)
    atr=tr.ewm(alpha=1.0/ATR_PERIOD,adjust=False,min_periods=ATR_PERIOD).mean()
    hl2=(df["High"]+df["Low"])/2.0
    bu=hl2+MULT*atr
    bl=hl2-MULT*atr

    n=len(df)
    fu=np.full(n,np.nan); fl=np.full(n,np.nan); st=np.full(n,np.nan); direction=np.zeros(n,dtype=int)
    first=np.where(np.isfinite(atr.to_numpy()))[0]
    if len(first)==0: return pd.DataFrame()
    start=int(first[0])
    fu[start]=float(bu.iloc[start]); fl[start]=float(bl.iloc[start])
    # Initialize direction by close relative to midpoint/bands.
    if float(df["Close"].iloc[start]) >= float(hl2.iloc[start]):
        direction[start]=1; st[start]=fl[start]
    else:
        direction[start]=-1; st[start]=fu[start]

    for i in range(start+1,n):
        if not np.isfinite(atr.iloc[i]): continue
        pclose=float(df["Close"].iloc[i-1]); close=float(df["Close"].iloc[i])
        bui=float(bu.iloc[i]); bli=float(bl.iloc[i])
        prev_fu=fu[i-1]; prev_fl=fl[i-1]

        fu[i]=bui if (bui<prev_fu or pclose>prev_fu) else prev_fu
        fl[i]=bli if (bli>prev_fl or pclose<prev_fl) else prev_fl

        if direction[i-1] <= 0:
            if close>fu[i]:
                direction[i]=1; st[i]=fl[i]
            else:
                direction[i]=-1; st[i]=fu[i]
        else:
            if close<fl[i]:
                direction[i]=-1; st[i]=fu[i]
            else:
                direction[i]=1; st[i]=fl[i]

    df["ATR45"]=atr
    df["Supertrend"]=st
    df["STDir"]=direction
    df["BullFlip"]=(df["STDir"]==1)&(df["STDir"].shift(1)==-1)
    df["BearFlip"]=(df["STDir"]==-1)&(df["STDir"].shift(1)==1)
    df["Symbol"]=symbol
    return df[["Date","Symbol","Open","High","Low","Close","ATR45","Supertrend","STDir","BullFlip","BearFlip"]]

@dataclass
class Position:
    symbol:str
    shares:int
    entry_date:pd.Timestamp
    entry_price:float
    invested:float
    last_price:float

def backtest(all_data):
    cash=INITIAL_CAPITAL; pos={}; trades=[]; eqrows=[]
    all_data=all_data.sort_values(["Date","Symbol"]).reset_index(drop=True)

    for date,day in all_data.groupby("Date",sort=True):
        rows={r.Symbol:r for r in day.itertuples(index=False)}
        for sym,p in pos.items():
            r=rows.get(sym)
            if r is not None and np.isfinite(r.Close): p.last_price=float(r.Close)

        exits=[]
        for sym,p in list(pos.items()):
            r=rows.get(sym)
            if r is None or date<=p.entry_date: continue
            if bool(r.BearFlip):
                px=float(r.Close); proceeds=p.shares*px; cash+=proceeds
                pnl=(px-p.entry_price)*p.shares
                trades.append({
                    "Symbol":sym,"EntryDate":p.entry_date,"ExitDate":date,
                    "EntryPrice":p.entry_price,"WeightedExitPrice":px,
                    "OriginalShares":p.shares,"PartialBooked":False,
                    "PartialDate":None,"PartialPrice":None,"PartialShares":0,
                    "FinalExitPrice":px,"FinalExitShares":p.shares,
                    "Invested":p.invested,"PnL":pnl,
                    "ReturnPct":pnl/p.invested if p.invested else 0.0,
                    "HoldingCalendarDays":int((date-p.entry_date).days),
                    "ATRAtEntry":np.nan,"StopPrice":np.nan,"TargetPrice":np.nan,
                    "ExitReason":"SUPERTREND_BEAR_FLIP"
                })
                exits.append(sym)
        for sym in exits: pos.pop(sym,None)

        candidates=[r for r in day.itertuples(index=False)
                    if bool(r.BullFlip) and r.Symbol not in pos and float(r.Close)>0]
        if candidates and cash>0:
            alloc=cash/len(candidates)
            for r in candidates:
                px=float(r.Close); shares=int(math.floor(alloc/px))
                if shares<=0: continue
                cost=shares*px
                if cost>cash+1e-9:
                    shares=int(math.floor(cash/px)); cost=shares*px
                if shares<=0: continue
                cash-=cost
                pos[r.Symbol]=Position(r.Symbol,shares,date,px,cost,px)

        holdings=sum(p.shares*p.last_price for p in pos.values())
        equity=cash+holdings
        eqrows.append({"Date":date,"Equity":equity,"Cash":cash,"HoldingsValue":holdings,
                       "Exposure":holdings/equity if equity>0 else 0.0,
                       "OpenPositions":len(pos),"PartiallyBookedOpenPositions":0})

    eq=pd.DataFrame(eqrows).sort_values("Date").drop_duplicates("Date",keep="last")
    final_date=eq.Date.iloc[-1]
    for sym,p in list(pos.items()):
        px=p.last_price; cash+=p.shares*px; pnl=(px-p.entry_price)*p.shares
        trades.append({
            "Symbol":sym,"EntryDate":p.entry_date,"ExitDate":final_date,
            "EntryPrice":p.entry_price,"WeightedExitPrice":px,
            "OriginalShares":p.shares,"PartialBooked":False,
            "PartialDate":None,"PartialPrice":None,"PartialShares":0,
            "FinalExitPrice":px,"FinalExitShares":p.shares,
            "Invested":p.invested,"PnL":pnl,
            "ReturnPct":pnl/p.invested if p.invested else 0.0,
            "HoldingCalendarDays":int((final_date-p.entry_date).days),
            "ATRAtEntry":np.nan,"StopPrice":np.nan,"TargetPrice":np.nan,
            "ExitReason":"END_OF_TEST"
        })
    eq.loc[eq.index[-1],["Equity","Cash","HoldingsValue","Exposure","OpenPositions","PartiallyBookedOpenPositions"]]=[cash,cash,0.0,0.0,0,0]
    return eq,pd.DataFrame(trades)

def streak(signs):
    bw=bl=cw=cl=0
    for x in signs:
        if x>0: cw+=1;cl=0;bw=max(bw,cw)
        elif x<0: cl+=1;cw=0;bl=max(bl,cl)
        else: cw=cl=0
    return bw,bl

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
                full=prepare_symbol(p,sym)
                if not full.empty:
                    d=full[full.Date>=START].copy()
                    if not d.empty:
                        usable=True; first=str(d.Date.min().date());last=str(d.Date.max().date());rows=len(d);frames.append(d)
            except Exception as e: print("WARN",sym,e)
        coverage.append({"Rank":i,"Symbol":sym,"Matched":matched,"Usable":usable,"FirstDate":first,"LastDate":last,"Rows":rows})

    cov=pd.DataFrame(coverage); data=pd.concat(frames,ignore_index=True)
    eq,tr=backtest(data)
    partial=pd.DataFrame(columns=["Symbol","Date","Price","Shares","EntryPrice","ReturnPctOnPartialLeg"])
    summary=b.metric_summary(eq,tr,partial,cov)
    monthly,yearly,monthly_df=b.periodic_returns(eq)
    mc=b.monte_carlo_block_bootstrap(monthly)

    t=tr.sort_values(["ExitDate","EntryDate","Symbol"])
    bw,bl=streak(np.where(t.PnL>0,1,np.where(t.PnL<0,-1,0)))
    summary["assumptions"]={
        "initial_capital_inr":INITIAL_CAPITAL,
        "strategy":"Long-only Supertrend(45,2)",
        "atr_period":ATR_PERIOD,
        "multiplier":MULT,
        "entry":"bullish Supertrend flip at same-day close",
        "exit":"bearish Supertrend flip at same-day close",
        "position_sizing":"whole shares; available cash split equally among same-day signals",
        "costs":"no brokerage, taxes, slippage, dividends, or cash interest",
        "universe":"same current top-300 NSE universe; survivorship-biased"
    }
    summary["diagnostics"]={"max_win_streak":int(bw),"max_loss_streak":int(bl)}

    cov.to_csv(out/"universe_coverage.csv",index=False)
    eq.to_csv(out/"equity_curve.csv",index=False)
    tr.to_csv(out/"trades.csv",index=False)
    yearly.to_csv(out/"yearly_returns.csv",index=False)
    monthly_df.to_csv(out/"monthly_returns.csv",index=False)
    with open(out/"result.json","w") as f: json.dump({"summary":summary,"monte_carlo":mc},f,indent=2,allow_nan=False)
    print(json.dumps({"summary":summary,"monte_carlo":mc},indent=2,allow_nan=False))

if __name__=="__main__": main()
