#!/usr/bin/env python3
"""2021-2026 concentration/filter sweep for WMA strategy.

Nine variants:
  A: max 20 simultaneous positions, no extra filter
  B: max 10 simultaneous positions, ADX(14) > 20 on entry
  C: max 10 simultaneous positions, entry-day Volume > prior 20-day average
For each: partial-book 50% at +3%, +5%, +7%.

Common rules:
- Fresh ₹300,000 start per variant, full compounding.
- All WMAs computed on Low.
- Entry: WMA(1) bullish crossover above WMA(45), buy same-day Close.
- Candidate ranking when slots are limited: crossover strength = Low/WMA45 - 1, descending.
- Initial stop until partial target: min(2*ATR(14), 5% of entry price).
- At target: sell floor(50% of original whole-share position).
- After partial target: stop disabled; remainder exits only on bearish WMA(9)/WMA(20), same-day Close.
- Before target: bearish WMA9/20 is ignored.
- If stop and target touched in same daily bar: stop first (conservative).
- No brokerage/taxes/slippage/dividends/cash interest.
- 1,000,000 Monte Carlo paths per variant using 3-month block bootstrap of 2021-2026 monthly portfolio returns.
"""
from __future__ import annotations

import argparse, json, math, re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List

import numpy as np
import pandas as pd

import chatgpt_wma_backtest_v2 as base

START = pd.Timestamp("2021-01-01")
INITIAL_CAPITAL = 300_000.0
ATR_PERIOD = 14
ATR_MULT = 2.0
MAX_STOP_PCT = 0.05
MC_PATHS = 1_000_000
RNG_SEED = 42

VARIANTS = [
    {"key":"top20", "label":"Top 20", "max_positions":20, "filter":"none"},
    {"key":"top10_adx20", "label":"Top 10 + ADX>20", "max_positions":10, "filter":"adx20"},
    {"key":"top10_vol20", "label":"Top 10 + Volume>20D avg", "max_positions":10, "filter":"vol20"},
]
TARGETS = [0.03, 0.05, 0.07]


def norm_symbol(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", s).lower()


def wilder(series: pd.Series, n: int) -> pd.Series:
    return series.ewm(alpha=1.0/n, adjust=False, min_periods=n).mean()


def prepare_symbol(path: Path, symbol: str) -> pd.DataFrame:
    df = pd.read_csv(path, usecols=lambda c: c in {"Date","Open","High","Low","Close","Volume"})
    if df.empty:
        return df
    df["Date"] = pd.to_datetime(df["Date"], errors="coerce")
    for c in ["Open","High","Low","Close","Volume"]:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df = (df.dropna(subset=["Date","Open","High","Low","Close"])
            .drop_duplicates("Date", keep="last").sort_values("Date").reset_index(drop=True))
    if len(df) < 60:
        return pd.DataFrame()

    low = df["Low"].to_numpy(float)
    df["WMA1"] = base.wma_fast(low, 1)
    df["WMA9"] = base.wma_fast(low, 9)
    df["WMA20"] = base.wma_fast(low, 20)
    df["WMA45"] = base.wma_fast(low, 45)

    prev_close = df["Close"].shift(1)
    tr = pd.concat([
        df["High"] - df["Low"],
        (df["High"] - prev_close).abs(),
        (df["Low"] - prev_close).abs(),
    ], axis=1).max(axis=1)
    df["ATR14"] = wilder(tr, ATR_PERIOD)

    up = df["High"].diff()
    down = -df["Low"].diff()
    plus_dm = pd.Series(np.where((up > down) & (up > 0), up, 0.0), index=df.index)
    minus_dm = pd.Series(np.where((down > up) & (down > 0), down, 0.0), index=df.index)
    atr = df["ATR14"]
    plus_di = 100.0 * wilder(plus_dm, ATR_PERIOD) / atr
    minus_di = 100.0 * wilder(minus_dm, ATR_PERIOD) / atr
    denom = (plus_di + minus_di).replace(0, np.nan)
    dx = 100.0 * (plus_di - minus_di).abs() / denom
    df["ADX14"] = wilder(dx, ATR_PERIOD)

    # Prior 20 completed sessions; current day volume is not included in its own benchmark.
    df["VOL20_PREV"] = df["Volume"].rolling(20, min_periods=20).mean().shift(1)

    df["Bull1_45"] = (df["WMA1"] > df["WMA45"]) & (df["WMA1"].shift(1) <= df["WMA45"].shift(1))
    df["Bear9_20"] = (df["WMA9"] < df["WMA20"]) & (df["WMA9"].shift(1) >= df["WMA20"].shift(1))
    df["CrossStrength"] = df["Low"] / df["WMA45"] - 1.0
    df["Symbol"] = symbol

    return df[["Date","Symbol","Open","High","Low","Close","Volume","ATR14","ADX14","VOL20_PREV",
               "WMA45","Bull1_45","Bear9_20","CrossStrength"]]


@dataclass
class Position:
    symbol: str
    original_shares: int
    remaining_shares: int
    entry_date: pd.Timestamp
    entry_price: float
    stop_price: float
    target_price: float
    invested: float
    last_price: float
    target_done: bool = False
    target_date: pd.Timestamp | None = None
    target_shares: int = 0
    realized_pnl: float = 0.0
    realized_proceeds: float = 0.0


def close_position(pos: Position, date, px: float, reason: str, cash: float, trades: list):
    n = pos.remaining_shares
    proceeds = n * px
    pnl_leg = (px - pos.entry_price) * n
    pos.realized_proceeds += proceeds
    pos.realized_pnl += pnl_leg
    cash += proceeds
    total_cost = pos.entry_price * pos.original_shares
    trades.append({
        "Symbol":pos.symbol,"EntryDate":pos.entry_date,"ExitDate":date,"EntryPrice":pos.entry_price,
        "OriginalShares":pos.original_shares,"PartialBooked":pos.target_done and pos.target_shares>0,
        "PartialDate":pos.target_date,"PartialShares":pos.target_shares,"FinalExitPrice":px,
        "FinalExitShares":n,"Invested":pos.invested,"PnL":pos.realized_pnl,
        "ReturnPct":pos.realized_pnl/total_cost if total_cost else 0.0,
        "HoldingCalendarDays":int((date-pos.entry_date).days),"ExitReason":reason,
    })
    pos.remaining_shares = 0
    return cash


def eligible(row, filter_name: str) -> bool:
    if not bool(row.Bull1_45):
        return False
    if not np.isfinite(row.ATR14) or row.ATR14 <= 0 or row.Close <= 0:
        return False
    if filter_name == "adx20":
        return np.isfinite(row.ADX14) and row.ADX14 > 20.0
    if filter_name == "vol20":
        return np.isfinite(row.VOL20_PREV) and np.isfinite(row.Volume) and row.Volume > row.VOL20_PREV
    return True


def backtest(all_data: pd.DataFrame, max_positions: int, filter_name: str, target_pct: float):
    cash = INITIAL_CAPITAL
    positions: Dict[str, Position] = {}
    trades: List[dict] = []
    partials: List[dict] = []
    eq_rows: List[dict] = []
    skipped_capacity = 0

    for date, day in all_data.groupby("Date", sort=True):
        rows = {r.Symbol:r for r in day.itertuples(index=False)}
        for sym, pos in positions.items():
            r = rows.get(sym)
            if r is not None and np.isfinite(r.Close):
                pos.last_price = float(r.Close)

        exited = []
        for sym, pos in list(positions.items()):
            r = rows.get(sym)
            if r is None or date <= pos.entry_date:
                continue
            o,h,l,c = map(float,[r.Open,r.High,r.Low,r.Close])
            if not pos.target_done:
                if o <= pos.stop_price:
                    cash = close_position(pos,date,o,"STOP_GAP_BEFORE_TARGET",cash,trades); exited.append(sym); continue
                stop_hit = l <= pos.stop_price
                target_hit = h >= pos.target_price
                if stop_hit and target_hit:
                    cash = close_position(pos,date,pos.stop_price,"STOP_BOTH_HIT_BEFORE_TARGET",cash,trades); exited.append(sym); continue
                if stop_hit:
                    cash = close_position(pos,date,pos.stop_price,"STOP_BEFORE_TARGET",cash,trades); exited.append(sym); continue
                if o >= pos.target_price or target_hit:
                    pp = o if o >= pos.target_price else pos.target_price
                    n = min(int(math.floor(pos.original_shares*0.5)), pos.remaining_shares)
                    pos.target_done = True
                    pos.target_date = date
                    pos.target_shares = n
                    if n > 0:
                        proceeds = n*pp
                        pnl = (pp-pos.entry_price)*n
                        cash += proceeds
                        pos.realized_proceeds += proceeds
                        pos.realized_pnl += pnl
                        pos.remaining_shares -= n
                        partials.append({"Symbol":sym,"Date":date,"Price":pp,"Shares":n,"TargetPct":target_pct})
            if pos.target_done and pos.remaining_shares > 0 and bool(r.Bear9_20):
                cash = close_position(pos,date,c,"BEAR_9_20_AFTER_TARGET",cash,trades); exited.append(sym)
        for sym in set(exited):
            positions.pop(sym,None)

        slots = max_positions - len(positions)
        if slots > 0 and cash > 0:
            cand = [r for r in day.itertuples(index=False) if r.Symbol not in positions and eligible(r,filter_name)]
            cand.sort(key=lambda r: (float(r.CrossStrength) if np.isfinite(r.CrossStrength) else -1e9), reverse=True)
            if len(cand) > slots:
                skipped_capacity += len(cand)-slots
            selected = cand[:slots]
            if selected:
                allocation = cash/len(selected)
                for r in selected:
                    px = float(r.Close)
                    shares = int(math.floor(allocation/px))
                    if shares <= 0: continue
                    cost = shares*px
                    if cost > cash+1e-9:
                        shares = int(math.floor(cash/px)); cost=shares*px
                    if shares <= 0: continue
                    stop_dist = min(ATR_MULT*float(r.ATR14), MAX_STOP_PCT*px)
                    cash -= cost
                    positions[r.Symbol] = Position(r.Symbol,shares,shares,date,px,px-stop_dist,px*(1+target_pct),cost,px)

        hv = sum(p.remaining_shares*p.last_price for p in positions.values())
        eq = cash+hv
        eq_rows.append({"Date":date,"Equity":eq,"Cash":cash,"HoldingsValue":hv,
                        "Exposure":hv/eq if eq>0 else 0.0,"OpenPositions":len(positions)})

    equity = pd.DataFrame(eq_rows).sort_values("Date").drop_duplicates("Date",keep="last")
    final_date = equity.Date.iloc[-1]
    for sym,pos in list(positions.items()):
        cash = close_position(pos,final_date,pos.last_price,"END_OF_TEST",cash,trades)
    equity.loc[equity.index[-1],["Equity","Cash","HoldingsValue","Exposure","OpenPositions"]] = [cash,cash,0.0,0.0,0]
    trades = pd.DataFrame(trades)
    partials = pd.DataFrame(partials)
    return equity,trades,partials,skipped_capacity


def summarize(eq,trades,partials,skipped_capacity,max_positions,filter_name,target_pct):
    s = eq.set_index("Date").Equity.astype(float)
    start,end = s.index.min(),s.index.max()
    years = (end-start).days/365.2425
    final=float(s.iloc[-1]); total=final/INITIAL_CAPITAL-1; cagr=(final/INITIAL_CAPITAL)**(1/years)-1
    d=s.pct_change().dropna(); std=d.std(ddof=1)
    peak=s.cummax(); dd=s/peak-1; maxdd=float(dd.min())
    down=d[d<0].std(ddof=1)
    wins=trades.PnL>0; losses=trades.PnL<0
    gp=float(trades.loc[wins,"PnL"].sum()); gl=float(-trades.loc[losses,"PnL"].sum())
    return {
        "target_pct":target_pct,"max_positions":max_positions,"filter":filter_name,
        "period":{"start":str(start.date()),"end":str(end.date()),"years":years},
        "portfolio":{
            "start_capital_inr":INITIAL_CAPITAL,"end_capital_inr":final,"total_return":total,"cagr":cagr,
            "max_drawdown":maxdd,"annualized_volatility":float(std*np.sqrt(252)),
            "sharpe_like_rf0":float(d.mean()/std*np.sqrt(252)) if std>0 else None,
            "sortino_like_rf0":float(d.mean()/down*np.sqrt(252)) if down>0 else None,
            "avg_exposure":float(eq.Exposure.mean()),"max_concurrent_positions":int(eq.OpenPositions.max()),
            "avg_open_positions":float(eq.OpenPositions.mean()),"signals_skipped_due_to_capacity":int(skipped_capacity),
        },
        "trades":{
            "positions_closed":int(len(trades)),"win_rate":float(wins.mean()),"partial_bookings":int(len(partials)),
            "avg_position_return":float(trades.ReturnPct.mean()),"median_position_return":float(trades.ReturnPct.median()),
            "avg_win_return":float(trades.loc[wins,"ReturnPct"].mean()) if wins.any() else None,
            "avg_loss_return":float(trades.loc[losses,"ReturnPct"].mean()) if losses.any() else None,
            "best_position_return":float(trades.ReturnPct.max()),"worst_position_return":float(trades.ReturnPct.min()),
            "profit_factor":gp/gl if gl>0 else None,"avg_holding_calendar_days":float(trades.HoldingCalendarDays.mean()),
            "median_holding_calendar_days":float(trades.HoldingCalendarDays.median()),
        }
    }


def monthly_returns(eq):
    s=eq.set_index("Date").Equity.astype(float)
    me=s.resample("ME").last().dropna(); r=me.pct_change()
    if len(me): r.iloc[0]=me.iloc[0]/INITIAL_CAPITAL-1
    return r.dropna()


def mc_bootstrap(monthly: pd.Series,n_paths=MC_PATHS,seed=RNG_SEED):
    vals=monthly.to_numpy(float); vals=vals[np.isfinite(vals)]; block=3
    blocks=np.stack([vals[i:i+block] for i in range(len(vals)-block+1)])
    rng=np.random.default_rng(seed)
    def sim(months):
        nb=math.ceil(months/block); arr=np.empty(n_paths); done=0; chunk=20000
        while done<n_paths:
            m=min(chunk,n_paths-done); idx=rng.integers(0,len(blocks),size=(m,nb)); samp=blocks[idx].reshape(m,nb*block)[:,:months]
            arr[done:done+m]=np.prod(1+samp,axis=1); done+=m
        q=np.quantile(arr,[.05,.25,.5,.75,.95])
        return {"paths":n_paths,"prob_profitable":float(np.mean(arr>1)),"prob_at_least_2x":float(np.mean(arr>=2)),
                "prob_at_least_3x":float(np.mean(arr>=3)),"prob_at_least_4x":float(np.mean(arr>=4)),
                "prob_at_least_5x":float(np.mean(arr>=5)),"p05":float(q[0]),"p25":float(q[1]),
                "p50":float(q[2]),"p75":float(q[3]),"p95":float(q[4]),"mean":float(arr.mean())}
    return {"source_months":len(vals),"one_year":sim(12),"five_year":sim(60)}


def main():
    ap=argparse.ArgumentParser(); ap.add_argument("--data-dir",required=True); ap.add_argument("--out-dir",required=True); a=ap.parse_args()
    data_dir,out=Path(a.data_dir),Path(a.out_dir); out.mkdir(parents=True,exist_ok=True)
    fmap={}
    for p in data_dir.glob("*.csv"): fmap.setdefault(norm_symbol(p.stem),p)
    frames=[]; coverage=[]
    for sym in base.SYMBOLS:
        p=fmap.get(norm_symbol(sym)); usable=False
        if p:
            try:
                full=prepare_symbol(p,sym)
                if not full.empty:
                    df=full.loc[full.Date>=START].copy()
                    if not df.empty: frames.append(df); usable=True
            except Exception as e: print("WARN",sym,e)
        coverage.append({"Symbol":sym,"Matched":p is not None,"Usable":usable})
    all_data=pd.concat(frames,ignore_index=True).sort_values(["Date","Symbol"])
    pd.DataFrame(coverage).to_csv(out/"universe_coverage.csv",index=False)
    print(f"Loaded {sum(x['Usable'] for x in coverage)} usable symbols; {len(all_data):,} rows")

    results={}
    for v in VARIANTS:
        for target in TARGETS:
            key=f"{v['key']}_{int(target*100)}pct"
            print("RUN",key)
            eq,tr,pa,skip=backtest(all_data,v["max_positions"],v["filter"],target)
            summ=summarize(eq,tr,pa,skip,v["max_positions"],v["filter"],target)
            mc=mc_bootstrap(monthly_returns(eq),seed=RNG_SEED+int(target*100)+v["max_positions"])
            results[key]={"label":v["label"],"target_pct":target,"summary":summ,"monte_carlo":mc}
            d=out/key; d.mkdir(exist_ok=True)
            eq.to_csv(d/"equity_curve.csv",index=False); tr.to_csv(d/"trades.csv",index=False); pa.to_csv(d/"partial_bookings.csv",index=False)
            with open(d/"result.json","w") as f: json.dump(results[key],f,indent=2,allow_nan=False)

    with open(out/"sweep_results.json","w") as f: json.dump(results,f,indent=2,allow_nan=False)
    compact=[]
    for k,r in results.items():
        p=r["summary"]["portfolio"]; t=r["summary"]["trades"]; m1=r["monte_carlo"]["one_year"]; m5=r["monte_carlo"]["five_year"]
        compact.append({"key":k,"setup":r["label"],"target_pct":r["target_pct"],"end_capital":p["end_capital_inr"],
                        "cagr":p["cagr"],"max_drawdown":p["max_drawdown"],"sharpe":p["sharpe_like_rf0"],
                        "win_rate":t["win_rate"],"profit_factor":t["profit_factor"],"trades":t["positions_closed"],
                        "avg_open_positions":p["avg_open_positions"],"mc_1y_3x":m1["prob_at_least_3x"],
                        "mc_5y_3x":m5["prob_at_least_3x"],"mc_5y_median":m5["p50"]})
    pd.DataFrame(compact).to_csv(out/"comparison.csv",index=False)
    print(json.dumps(compact,indent=2,allow_nan=False))

if __name__=="__main__": main()
