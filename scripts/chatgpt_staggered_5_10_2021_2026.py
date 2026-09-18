#!/usr/bin/env python3
from __future__ import annotations
import argparse, json, math, re
from dataclasses import dataclass
from pathlib import Path
import numpy as np, pandas as pd
import chatgpt_wma_backtest_v2 as base

START=pd.Timestamp("2021-01-01"); CAPITAL=300000.0; DEPLOY_CAP=300000.0
GREEN_ADD=15000.0; RED_ADD=30000.0; TARGET=.03; ATRN=14; ATRMULT=2.0; MAXSTOP=.05

def norm(s): return re.sub(r"[^A-Za-z0-9]","",s).lower()
def wilder(s,n): return s.ewm(alpha=1/n,adjust=False,min_periods=n).mean()

def prep(path,sym):
    d=pd.read_csv(path,usecols=lambda c:c in {"Date","Open","High","Low","Close","Volume"})
    d["Date"]=pd.to_datetime(d["Date"],errors="coerce")
    for c in ["Open","High","Low","Close","Volume"]: d[c]=pd.to_numeric(d[c],errors="coerce")
    d=d.dropna(subset=["Date","Open","High","Low","Close"]).drop_duplicates("Date",keep="last").sort_values("Date").reset_index(drop=True)
    if len(d)<60:return pd.DataFrame()
    lo=d.Low.to_numpy(float)
    d["W1"]=base.wma_fast(lo,1); d["W9"]=base.wma_fast(lo,9); d["W20"]=base.wma_fast(lo,20); d["W45"]=base.wma_fast(lo,45)
    pc=d.Close.shift(1)
    tr=pd.concat([d.High-d.Low,(d.High-pc).abs(),(d.Low-pc).abs()],axis=1).max(axis=1)
    d["ATR"]=wilder(tr,ATRN)
    d["BullCross"]=(d.W1>d.W45)&(d.W1.shift(1)<=d.W45.shift(1))
    d["BullReg"]=d.W1>d.W45
    d["Bear920"]=(d.W9<d.W20)&(d.W9.shift(1)>=d.W20.shift(1))
    d["PrevO"]=d.Open.shift(1); d["PrevC"]=d.Close.shift(1); d["Symbol"]=sym
    return d[["Date","Symbol","Open","High","Low","Close","ATR","BullCross","BullReg","Bear920","PrevO","PrevC"]]

@dataclass
class P:
    sym:str; shares:int; basis:float; gross_cost:float; gross_shares:int
    first:pd.Timestamp; lastadd:pd.Timestamp; avg:float; stop:float; target:float; last:float
    adds:int=1; partial:bool=False; partial_date:pd.Timestamp|None=None; partial_n:int=0; partial_px:float|None=None
    rpnl:float=0.0

def deployed(pos): return sum(p.basis for p in pos.values())

def closep(p,date,px,reason,cash,trades):
    proceeds=p.shares*px; pnl=proceeds-p.basis; cash+=proceeds; p.rpnl+=pnl
    trades.append({"Symbol":p.sym,"EntryDate":p.first,"ExitDate":date,"AvgEntry":p.avg,"GrossBuyCost":p.gross_cost,
      "GrossBuyShares":p.gross_shares,"AddCount":p.adds,"PartialBooked":p.partial,"PartialDate":p.partial_date,
      "PartialShares":p.partial_n,"PartialPrice":p.partial_px,"FinalExitPrice":px,"FinalExitShares":p.shares,
      "PnL":p.rpnl,"ReturnPct":p.rpnl/p.gross_cost if p.gross_cost else 0.0,
      "HoldingDays":int((date-p.first).days),"ExitReason":reason})
    p.shares=0;p.basis=0
    return cash

def bt(data):
    cash=CAPITAL; pos={}; armed=set(); blocked=set(); trades=[]; adds=[]; partials=[]; eq=[]
    for date,day in data.groupby("Date",sort=True):
        rows={r.Symbol:r for r in day.itertuples(index=False)}
        for r in day.itertuples(index=False):
            if not bool(r.BullReg):
                armed.discard(r.Symbol); blocked.discard(r.Symbol)
            elif bool(r.BullCross) and r.Symbol not in blocked: armed.add(r.Symbol)
        for s,p in pos.items():
            if s in rows:p.last=float(rows[s].Close)

        gone=[]
        for s,p in list(pos.items()):
            r=rows.get(s)
            if r is None or date<=p.first: continue
            o,h,l,c=map(float,[r.Open,r.High,r.Low,r.Close])
            if o<=p.stop:
                cash=closep(p,date,o,"STOP_GAP",cash,trades);gone.append(s);blocked.add(s);continue
            if l<=p.stop:
                cash=closep(p,date,p.stop,"STOP",cash,trades);gone.append(s);blocked.add(s);continue
            if (not p.partial) and (o>=p.target or h>=p.target):
                pp=o if o>=p.target else p.target
                n=min(p.shares//2,p.shares);p.partial=True;p.partial_date=date;p.partial_n=n;p.partial_px=pp
                if n>0:
                    avg=p.basis/p.shares; removed=avg*n; proceeds=pp*n
                    cash+=proceeds;p.rpnl+=proceeds-removed;p.basis-=removed;p.shares-=n;p.avg=p.basis/p.shares if p.shares else avg
                    partials.append({"Date":date,"Symbol":s,"Price":pp,"Shares":n,"AvgCost":avg})
                p.stop=max(p.stop,p.avg)
            if p.partial and p.shares>0 and bool(r.Bear920):
                cash=closep(p,date,c,"BEAR_9_20",cash,trades);gone.append(s);blocked.add(s)
        for s in set(gone):pos.pop(s,None);armed.discard(s)

        req=[]
        for r in day.itertuples(index=False):
            s=r.Symbol;p=pos.get(s)
            if s not in armed or s in blocked or not bool(r.BullReg) or (p is not None and p.partial):continue
            if not np.isfinite(r.ATR) or r.ATR<=0 or r.Close<=0 or not np.isfinite(r.PrevO) or not np.isfinite(r.PrevC):continue
            if r.PrevC>r.PrevO: req.append((r,GREEN_ADD,"GREEN"))
            elif r.PrevC<r.PrevO:req.append((r,RED_ADD,"RED"))
        avail=min(cash,max(0.0,DEPLOY_CAP-deployed(pos))); total=sum(x[1] for x in req); scale=min(1.0,avail/total) if total else 0.0
        for r,want,color in req:
            if scale<=0:break
            px=float(r.Close); n=int(math.floor((want*scale)/px))
            maxcash=min(cash,max(0.0,DEPLOY_CAP-deployed(pos)))
            n=min(n,int(math.floor(maxcash/px)))
            if n<=0:continue
            cost=n*px;cash-=cost;s=r.Symbol;p=pos.get(s);atr=float(r.ATR)
            if p is None:
                stop=px-min(ATRMULT*atr,MAXSTOP*px)
                pos[s]=P(s,n,cost,cost,n,date,date,px,stop,px*(1+TARGET),px)
            else:
                nb=p.basis+cost;ns=p.shares+n;avg=nb/ns
                cand=avg-min(ATRMULT*atr,MAXSTOP*avg)
                p.shares=ns;p.basis=nb;p.gross_cost+=cost;p.gross_shares+=n;p.avg=avg;p.stop=max(p.stop,cand);p.target=avg*(1+TARGET);p.lastadd=date;p.last=px;p.adds+=1
            adds.append({"Date":date,"Symbol":s,"PrevColor":color,"Requested":want,"Scale":scale,"ActualCost":cost,"Shares":n,"Price":px,
                         "AvgAfter":pos[s].avg,"StopAfter":pos[s].stop})
        hv=sum(p.shares*p.last for p in pos.values()); equity=cash+hv
        eq.append({"Date":date,"Equity":equity,"Cash":cash,"HoldingsValue":hv,"DeployedCost":deployed(pos),"Exposure":hv/equity if equity else 0,"OpenPositions":len(pos)})
    e=pd.DataFrame(eq)
    final=e.Date.iloc[-1]
    for s,p in list(pos.items()):cash=closep(p,final,p.last,"END",cash,trades)
    e.loc[e.index[-1],["Equity","Cash","HoldingsValue","DeployedCost","Exposure","OpenPositions"]]=[cash,cash,0,0,0,0]
    return e,pd.DataFrame(trades),pd.DataFrame(adds),pd.DataFrame(partials)

def stats(e,t,a,p,cov):
    s=e.set_index("Date").Equity.astype(float); years=(s.index.max()-s.index.min()).days/365.2425
    final=float(s.iloc[-1]);ret=final/CAPITAL-1;cagr=(final/CAPITAL)**(1/years)-1
    d=s.pct_change().dropna();peak=s.cummax();dd=s/peak-1
    longest=cur=0
    for x in dd.to_numpy():
        if x<0:cur+=1;longest=max(longest,cur)
        else:cur=0
    wins=t.PnL>0;loss=t.PnL<0;gp=float(t.loc[wins,"PnL"].sum());gl=float(-t.loc[loss,"PnL"].sum())
    ye=s.resample("YE").last(); yr=ye.pct_change(); yr.iloc[0]=ye.iloc[0]/CAPITAL-1
    return {
      "assumptions":{"capital":CAPITAL,"deployment_cap":DEPLOY_CAP,"green_add":GREEN_ADD,"red_add":RED_ADD,"target":TARGET,
       "stop":"immediate intraday min(2ATR14,5% avg cost), never down; after target >= breakeven","runner":"bearish WMA9/20",
       "restart":"fresh WMA1/45 crossover required","costs":"excluded"},
      "period":{"start":str(s.index.min().date()),"end":str(s.index.max().date()),"years":years},
      "coverage":{"requested":int(len(cov)),"matched":int(cov.Matched.sum()),"usable":int(cov.Usable.sum())},
      "portfolio":{"end_capital":final,"net_profit":final-CAPITAL,"total_return":ret,"cagr":cagr,"max_drawdown":float(dd.min()),
        "max_dd_days":longest,"vol":float(d.std()*np.sqrt(252)),"sharpe":float(d.mean()/d.std()*np.sqrt(252)),
        "avg_exposure":float(e.Exposure.mean()),"max_open":int(e.OpenPositions.max()),"avg_open":float(e.OpenPositions.mean()),
        "max_deployed_cost":float(e.DeployedCost.max())},
      "trades":{"closed":int(len(t)),"win_rate":float(wins.mean()),"partial_bookings":int(len(p)),"profit_factor":gp/gl if gl else None,
        "avg_return":float(t.ReturnPct.mean()),"median_return":float(t.ReturnPct.median()),"avg_win":float(t.loc[wins,"ReturnPct"].mean()),
        "avg_loss":float(t.loc[loss,"ReturnPct"].mean()),"best":float(t.ReturnPct.max()),"worst":float(t.ReturnPct.min()),
        "avg_holding_days":float(t.HoldingDays.mean()),"avg_adds_per_position":float(t.AddCount.mean()),
        "exit_reasons":{str(k):int(v) for k,v in t.ExitReason.value_counts().items()}},
      "adds":{"events":int(len(a)),"green":int((a.PrevColor=="GREEN").sum()),"red":int((a.PrevColor=="RED").sum()),
        "green_cost":float(a.loc[a.PrevColor=="GREEN","ActualCost"].sum()),"red_cost":float(a.loc[a.PrevColor=="RED","ActualCost"].sum()),
        "avg_cost":float(a.ActualCost.mean()),"avg_scale":float(a.Scale.mean())},
      "yearly_returns":{str(i.year):float(v) for i,v in yr.items()}
    }

def main():
    ap=argparse.ArgumentParser();ap.add_argument("--data-dir",required=True);ap.add_argument("--out-dir",required=True);x=ap.parse_args()
    out=Path(x.out_dir);out.mkdir(parents=True,exist_ok=True); fmap={}
    for q in Path(x.data_dir).glob("*.csv"):fmap.setdefault(norm(q.stem),q)
    frames=[];cv=[]
    for sym in base.SYMBOLS:
        q=fmap.get(norm(sym));use=False
        if q:
            try:
                d=prep(q,sym)
                if not d.empty:
                    d=d[d.Date>=START].copy()
                    if not d.empty:frames.append(d);use=True
            except Exception as ex:print("WARN",sym,ex)
        cv.append({"Symbol":sym,"Matched":q is not None,"Usable":use})
    data=pd.concat(frames,ignore_index=True).sort_values(["Date","Symbol"]);cov=pd.DataFrame(cv)
    e,t,a,p=bt(data);res=stats(e,t,a,p,cov)
    e.to_csv(out/"equity_curve.csv",index=False);t.to_csv(out/"trades.csv",index=False);a.to_csv(out/"adds.csv",index=False);p.to_csv(out/"partials.csv",index=False);cov.to_csv(out/"coverage.csv",index=False)
    with open(out/"result.json","w") as f:json.dump(res,f,indent=2,allow_nan=False)
    print(json.dumps(res,indent=2,allow_nan=False))
if __name__=="__main__":main()
