#!/usr/bin/env python3
from pathlib import Path
import argparse, json, re
import numpy as np, pandas as pd
import chatgpt_wma_backtest_v2 as s

s.PARTIAL_TARGET_PCT=0.05
s.PARTIAL_FRACTION=0.50
CAP=300000.0

def norm(x): return re.sub(r"[^A-Za-z0-9]","",x).lower()

def streak_info(trades):
    if trades.empty:
        return {}
    # Stable deterministic sequence: exit date, then entry date, symbol
    t=trades.copy().sort_values(["ExitDate","EntryDate","Symbol"]).reset_index(drop=True)
    signs=np.where(t.PnL>0,1,np.where(t.PnL<0,-1,0))
    best_win={"length":0}; best_loss={"length":0}
    cur_sign=0; start=0
    for i,sgn in enumerate(signs):
        if sgn==0:
            cur_sign=0; start=i+1
            continue
        if sgn!=cur_sign:
            cur_sign=sgn; start=i
        length=i-start+1
        rec={"length":int(length),
             "start_exit_date":str(pd.Timestamp(t.loc[start,"ExitDate"]).date()),
             "end_exit_date":str(pd.Timestamp(t.loc[i,"ExitDate"]).date()),
             "start_symbol":str(t.loc[start,"Symbol"]),
             "end_symbol":str(t.loc[i,"Symbol"])}
        if sgn==1 and length>best_win["length"]: best_win=rec
        if sgn==-1 and length>best_loss["length"]: best_loss=rec
    return {"max_win_streak":best_win,"max_loss_streak":best_loss}

def dd_info(eq,trades):
    e=eq.copy().sort_values("Date").reset_index(drop=True)
    equity=e.Equity.astype(float)
    peak=equity.cummax()
    dd=equity/peak-1
    trough_i=int(dd.idxmin())
    peak_val=float(peak.iloc[trough_i])
    # last occurrence of peak before trough
    pidx=e.loc[:trough_i].index[np.isclose(e.loc[:trough_i,"Equity"],peak_val,rtol=0,atol=1e-8)]
    peak_i=int(pidx[-1]) if len(pidx) else int(e.loc[:trough_i,"Equity"].idxmax())
    peak_date=pd.Timestamp(e.loc[peak_i,"Date"]); trough_date=pd.Timestamp(e.loc[trough_i,"Date"])
    trough_val=float(e.loc[trough_i,"Equity"])
    rec=e[(e.index>trough_i)&(e.Equity>=peak_val)]
    recovery_date=str(pd.Timestamp(rec.iloc[0].Date).date()) if not rec.empty else None

    td=trades.copy()
    td["EntryDate"]=pd.to_datetime(td.EntryDate); td["ExitDate"]=pd.to_datetime(td.ExitDate)
    during=td[(td.ExitDate>peak_date)&(td.ExitDate<=trough_date)].copy()
    started_before=td[(td.EntryDate<=peak_date)&(td.ExitDate>peak_date)&(td.ExitDate<=trough_date)].copy()

    reasons={}
    for k,v in during.groupby("ExitReason"):
        reasons[str(k)]={
            "count":int(len(v)),
            "pnl":float(v.PnL.sum()),
            "avg_pnl":float(v.PnL.mean()),
            "win_rate":float((v.PnL>0).mean())
        }
    worst=during.nsmallest(10,"PnL")[["Symbol","EntryDate","ExitDate","PnL","ReturnPct","ExitReason","PartialBooked"]].copy()
    for c in ["EntryDate","ExitDate"]: worst[c]=worst[c].dt.strftime("%Y-%m-%d")

    # Portfolio marks at peak/trough to identify unrealized drawdown contribution.
    peak_cash=float(e.loc[peak_i,"Cash"]); peak_hold=float(e.loc[peak_i,"HoldingsValue"])
    trough_cash=float(e.loc[trough_i,"Cash"]); trough_hold=float(e.loc[trough_i,"HoldingsValue"])
    realized_pnl=float(during.PnL.sum()) if not during.empty else 0.0
    # Change in portfolio equity vs realized pnl indicates net MTM/cash deployment effects; not perfect attribution.
    equity_change=trough_val-peak_val
    residual=equity_change-realized_pnl

    return {
      "max_drawdown":float(dd.iloc[trough_i]),
      "peak_date":str(peak_date.date()),"peak_equity":peak_val,
      "trough_date":str(trough_date.date()),"trough_equity":trough_val,
      "recovery_date":recovery_date,
      "calendar_days_peak_to_trough":int((trough_date-peak_date).days),
      "peak_cash":peak_cash,"peak_holdings_value":peak_hold,
      "trough_cash":trough_cash,"trough_holdings_value":trough_hold,
      "closed_trades_peak_to_trough":int(len(during)),
      "realized_pnl_peak_to_trough":realized_pnl,
      "equity_change_peak_to_trough":float(equity_change),
      "residual_mtm_and_timing_component":float(residual),
      "exit_reason_breakdown":reasons,
      "trades_entered_before_peak_closed_in_dd":int(len(started_before)),
      "worst_10_trades":worst.to_dict("records")
    }

def main():
    ap=argparse.ArgumentParser(); ap.add_argument("--data-dir",required=True); ap.add_argument("--out-dir",required=True)
    a=ap.parse_args(); out=Path(a.out_dir); out.mkdir(parents=True,exist_ok=True)
    fmap={}
    for p in Path(a.data_dir).glob("*.csv"): fmap.setdefault(norm(p.stem),p)
    frames=[]
    for sym in s.SYMBOLS:
        p=fmap.get(norm(sym))
        if p:
            try:
                d=s.prepare_symbol(p,sym)
                if not d.empty: frames.append(d)
            except Exception as ex: print("WARN",sym,ex)
    all_data=pd.concat(frames,ignore_index=True).sort_values(["Date","Symbol"])
    last=pd.Timestamp(all_data.Date.max())
    results=[]
    year=1995
    while year<=last.year:
        start=pd.Timestamp(f"{year}-01-01")
        end=min(pd.Timestamp(f"{year+4}-12-31"),last)
        d=all_data[(all_data.Date>=start)&(all_data.Date<=end)].copy()
        if not d.empty:
            eq,tr,pa=s.backtest(d)
            st=streak_info(tr)
            di=dd_info(eq,tr)
            rec={"bucket":f"{year}-{end.year}","actual_start":str(pd.Timestamp(eq.Date.min()).date()),"actual_end":str(pd.Timestamp(eq.Date.max()).date()),
                 "closed_positions":int(len(tr)),"win_rate":float((tr.PnL>0).mean()) if len(tr) else None,
                 **st,"drawdown":di}
            results.append(rec)
            eq.to_csv(out/f"equity_{year}_{end.year}.csv",index=False)
            tr.to_csv(out/f"trades_{year}_{end.year}.csv",index=False)
        year+=5
    with open(out/"diagnostics.json","w") as f: json.dump(results,f,indent=2,allow_nan=False)
    print(json.dumps(results,indent=2,allow_nan=False))

if __name__=="__main__": main()
