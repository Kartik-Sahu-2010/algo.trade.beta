#!/usr/bin/env python3
"""
FinRL proof-of-concept on NSE daily data.

- Uses FinRL's real StockTradingEnv.
- Trains PPO on 2021-01-01..2024-12-31.
- Tests on unseen 2025-01-01..latest.
- Universe: RELIANCE, TCS, HDFCBANK, INFY, SBIN.
- Features: WMA1/WMA45 gap on Low, ATR14/Close, Volume/20D average.
- Initial capital INR 300,000.
"""
from __future__ import annotations
import argparse, json, math, re
from pathlib import Path

import numpy as np
import pandas as pd
from stable_baselines3 import PPO
from stable_baselines3.common.vec_env import DummyVecEnv
import importlib.util
FINRL_ENV_PATH = (Path(__file__).resolve().parents[2] / "finrl-src" / "finrl" / "meta" / "env_stock_trading" / "env_stocktrading.py")
spec = importlib.util.spec_from_file_location("finrl_env_stocktrading", FINRL_ENV_PATH)
finrl_env = importlib.util.module_from_spec(spec)
spec.loader.exec_module(finrl_env)
StockTradingEnv = finrl_env.StockTradingEnv

TICKERS = ["RELIANCE","TCS","HDFCBANK","INFY","SBIN"]
TECHS = ["wma_gap","atr_pct","vol_ratio"]
INITIAL = 300_000.0
TRAIN_START = pd.Timestamp("2021-01-01")
TEST_START = pd.Timestamp("2025-01-01")
COST = 0.001
SEEDS = [42,43,44]
TIMESTEPS = 15000

def norm(s):
    return re.sub(r"[^A-Za-z0-9]","",s).lower()

def wma(series, n):
    w=np.arange(1,n+1,dtype=float)
    return series.rolling(n).apply(lambda x: float(np.dot(x,w)/w.sum()),raw=True)

def load_one(path, tic):
    d=pd.read_csv(path,usecols=lambda c:c in {"Date","Open","High","Low","Close","Volume"})
    d["date"]=pd.to_datetime(d["Date"],errors="coerce")
    for c in ["Open","High","Low","Close","Volume"]:
        d[c]=pd.to_numeric(d[c],errors="coerce")
    d=d.dropna(subset=["date","Open","High","Low","Close","Volume"]).drop_duplicates("date",keep="last").sort_values("date")
    prev=d.Close.shift(1)
    tr=pd.concat([d.High-d.Low,(d.High-prev).abs(),(d.Low-prev).abs()],axis=1).max(axis=1)
    atr=tr.ewm(alpha=1/14,adjust=False,min_periods=14).mean()
    w45=wma(d.Low,45)
    d["wma_gap"]=d.Low/w45-1.0
    d["atr_pct"]=atr/d.Close
    d["vol_ratio"]=d.Volume/d.Volume.rolling(20,min_periods=20).mean()
    d["tic"]=tic
    d=d.rename(columns={"Open":"open","High":"high","Low":"low","Close":"close","Volume":"volume"})
    return d[["date","tic","open","high","low","close","volume"]+TECHS].dropna()

def align(frames):
    common=None
    for d in frames:
        dates=set(d.date.tolist())
        common=dates if common is None else common & dates
    common=sorted(common)
    out=pd.concat([d[d.date.isin(common)] for d in frames],ignore_index=True)
    out=out.sort_values(["date","tic"]).reset_index(drop=True)
    out["date"]=out["date"].dt.strftime("%Y-%m-%d")
    out.index=pd.factorize(out["date"])[0]
    return out

def make_env(df):
    n=len(TICKERS)
    state=1+2*n+len(TECHS)*n
    return StockTradingEnv(
        df=df,
        stock_dim=n,
        hmax=100,
        initial_amount=INITIAL,
        num_stock_shares=[0]*n,
        buy_cost_pct=[COST]*n,
        sell_cost_pct=[COST]*n,
        reward_scaling=1e-4,
        state_space=state,
        action_space=n,
        tech_indicator_list=TECHS,
        print_verbosity=10_000,
    )

def eval_model(model, df):
    env=make_env(df)
    obs,_=env.reset()
    terminated=False
    while not terminated:
        action,_=model.predict(obs,deterministic=True)
        obs,reward,terminated,truncated,info=env.step(action)
        terminated=bool(terminated or truncated)
    curve=np.asarray(env.asset_memory,dtype=float)
    ret=curve[-1]/curve[0]-1.0
    daily=pd.Series(curve).pct_change().dropna()
    peak=np.maximum.accumulate(curve)
    dd=curve/peak-1.0
    sharpe=float(daily.mean()/daily.std(ddof=1)*np.sqrt(252)) if len(daily)>2 and daily.std(ddof=1)>0 else None
    return {
        "end_capital":float(curve[-1]),
        "return":float(ret),
        "max_drawdown":float(dd.min()),
        "sharpe_like_rf0":sharpe,
        "trades":int(env.trades),
        "transaction_cost":float(env.cost),
        "curve":curve,
    }

def buy_hold(df):
    dates=sorted(df.date.unique())
    first=df[df.date==dates[0]].sort_values("tic")
    last=df[df.date==dates[-1]].sort_values("tic")
    cash=INITIAL
    per=INITIAL/len(TICKERS)
    shares={}
    for r in first.itertuples():
        n=int(math.floor(per/(float(r.close)*(1+COST))))
        cash-=n*float(r.close)*(1+COST)
        shares[r.tic]=n
    end=cash
    for r in last.itertuples():
        end+=shares[r.tic]*float(r.close)
    return {"end_capital":float(end),"return":float(end/INITIAL-1)}

def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("--data-dir",required=True)
    ap.add_argument("--out-dir",required=True)
    args=ap.parse_args()
    out=Path(args.out_dir); out.mkdir(parents=True,exist_ok=True)

    fmap={}
    for p in Path(args.data_dir).glob("*.csv"):
        fmap.setdefault(norm(p.stem),p)
    frames=[]
    missing=[]
    for tic in TICKERS:
        p=fmap.get(norm(tic))
        if p is None: missing.append(tic)
        else: frames.append(load_one(p,tic))
    if missing: raise RuntimeError(f"Missing: {missing}")

    data=align(frames)
    dt=pd.to_datetime(data.date)
    train=data[(dt>=TRAIN_START)&(dt<TEST_START)].copy()
    test=data[dt>=TEST_START].copy()
    train.index=pd.factorize(train.date)[0]
    test.index=pd.factorize(test.date)[0]

    print("train dates",train.date.min(),train.date.max(),"rows",len(train))
    print("test dates",test.date.min(),test.date.max(),"rows",len(test))

    bh=buy_hold(test)
    runs=[]
    curves=[]
    for seed in SEEDS:
        train_env=DummyVecEnv([lambda df=train: make_env(df)])
        model=PPO(
            "MlpPolicy",train_env,
            n_steps=256,batch_size=64,learning_rate=3e-4,
            gamma=0.99,gae_lambda=0.95,ent_coef=0.005,
            seed=seed,verbose=0,device="cpu",
        )
        model.learn(total_timesteps=TIMESTEPS,progress_bar=False)
        ev=eval_model(model,test)
        ev["seed"]=seed
        ev["curve"] = [float(x) for x in ev["curve"]]
        runs.append(ev)
        pd.DataFrame({"account_value":ev["curve"]}).to_csv(out/f"curve_seed_{seed}.csv",index=False)
        print("SEED",seed,json.dumps({k:v for k,v in ev.items() if k!="curve"}))

    summary_runs=[{k:v for k,v in r.items() if k!="curve"} for r in runs]
    ends=np.array([r["end_capital"] for r in runs])
    rets=np.array([r["return"] for r in runs])
    dds=np.array([r["max_drawdown"] for r in runs])
    sharpes=np.array([r["sharpe_like_rf0"] if r["sharpe_like_rf0"] is not None else np.nan for r in runs])
    result={
        "framework":"FinRL StockTradingEnv + Stable-Baselines3 PPO",
        "tickers":TICKERS,
        "features":TECHS,
        "train_period":{"start":train.date.min(),"end":train.date.max(),"trading_days":int(train.index.nunique())},
        "test_period":{"start":test.date.min(),"end":test.date.max(),"trading_days":int(test.index.nunique())},
        "initial_capital":INITIAL,
        "timesteps_per_seed":TIMESTEPS,
        "seeds":SEEDS,
        "runs":summary_runs,
        "aggregate":{
            "median_end_capital":float(np.median(ends)),
            "median_return":float(np.median(rets)),
            "best_return":float(rets.max()),
            "worst_return":float(rets.min()),
            "median_max_drawdown":float(np.median(dds)),
            "median_sharpe":float(np.nanmedian(sharpes)),
        },
        "equal_weight_buy_hold":bh,
    }
    with open(out/"result.json","w") as f: json.dump(result,f,indent=2)
    print("RESULT_JSON")
    print(json.dumps(result,indent=2))

if __name__=="__main__":
    main()
