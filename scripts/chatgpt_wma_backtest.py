#!/usr/bin/env python3
"""
Temporary reproducible backtest for ChatGPT conversation.

Universe: current top-300 NSE listings by market cap captured 2026-09-18
(source: stockanalysis.com/list/nse-india/).
Data: partha186/NSE_daily_data, split/bonus-adjusted daily OHLCV.
Strategy:
  - WMA(5) and WMA(45), both computed on Low.
  - Entry at close when WMA5 crosses above WMA45.
  - Initial stop distance = min(2 * ATR(14), 5% of entry price).
  - Full exit at +3% target, fixed stop, or WMA5 bearish cross below WMA45.
  - If stop and target are both touched in one daily bar, stop is assumed first
    (conservative because intraday sequence is unknown).
  - Whole shares only.
  - ₹300,000 initial capital.
  - Available cash is divided equally across all new signals on the same day.
  - No brokerage, taxes, slippage, dividends, or interest on cash.

Monte Carlo:
  - 1,000,000 paths.
  - Empirical 3-month block bootstrap from monthly strategy portfolio returns.
  - 12 months for 1-year; 60 months for 5-year.
  - Seed 42.
"""
from __future__ import annotations

import argparse
import json
import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List

import numpy as np
import pandas as pd

INITIAL_CAPITAL = 300_000.0
TARGET_PCT = 0.03
ATR_PERIOD = 14
ATR_MULT = 2.0
MAX_STOP_PCT = 0.05
MC_PATHS = 1_000_000
RNG_SEED = 42

SYMBOLS = """
RELIANCE BHARTIARTL HDFCBANK ICICIBANK SBIN TCS BAJFINANCE LT LICI HINDUNILVR
SUNPHARMA TITAN INFY KOTAKBANK ADANIPORTS ADANIENT ADANIPOWER AXISBANK MARUTI M&M
HCLTECH ITC BAJAJ_AUTO NTPC ULTRACEMCO HAL JSWSTEEL ONGC BAJAJFINSV ETERNAL
BEL NESTLEIND COALINDIA POWERGRID DIVISLAB DMART HINDZINC ASIANPAINT SHRIRAMFIN TATASTEEL
GRASIM HINDALCO ADANIGREEN EICHERMOT TVSMOTOR IOC TORNTPHARM INDIGO HYUNDAI SOLARINDS
SBILIFE MOTHERSON ADANIENSOL WIPRO VAML PIDILITIND TMCV IDEA DLF ICICIAMC
CHOLAFIN JIOFIN ABB TRENT TATACAP BHEL BOSCHLTD VBL TECHM CUMMINSIND
UNIONBANK POWERINDIA PNB CGPOWER SIEMENS BSE BPCL LTM APOLLOHOSP POLYCAB
BAJAJHLDNG BANKBARODA BRITANNIA GROWW LENSKART TATAPOWER HDFCLIFE PAYTM PFC INDIANB
JINDALSTEL GAIL CANBK MUTHOOTFIN TMPV LGEINDIA ZYDUSLIFE CIPLA GVT&D LODHA
SBIFUNDS ENRIN MARICO HEROMOTOCO ABCAPITAL IRFC LAURUSLABS LLOYDSME HDFCAMC INDHOTEL
MAXHEALTH OFSS VEDL INDUSTOWER TATACONSUM UNITDSPR MEESHO GMRAIRPORT DRREDDY AMBUJACEM
AUROPHARMA MANIPALHOS LUPIN NYKAA MANKIND JSWENERGY ASHOKLEY BHARATFORG MAZDOCK IDBI
GODREJCP POLICYBZR FEDERALBNK RECLTD MCX NAUKRI PERSISTENT DIXON OIL SHREECEM
COFORGE AUBANK NHPC JSWINFRA HINDPETRO BHARTIHEXA NTPCGREEN LTF INDUSINDBK SRF
YESBANK IDFCFIRSTB WAAREEENER NAM.INDIA ICICIGI SAIL APARINDS NMDC SWIGGY BAJAJHFL
HAVELLS ICICIPRULI GLENMARK UNOMINDA DABUR PHOENIXLTD FORTIS NATIONALUM TORNTPOWER ASTERDM
ATGL WELCORP BANKINDIA RBLBANK ATHERENERG OBEROIRLTY ALKEM IOB MAHABANK PRESTIGE
SCHAEFFLER BIOCON JSL KALYANKJIL RADICO GICRE SBICARD MOTILALOFS APLAPOLLO SUZLON
COROMANDEL HDBFS ABBOTINDIA MRF BERGEPAINT PIRAMALFIN LINDEINDIA SUNDARMFIN TATACOMM ANTHEM
MFSL COLPAL KRT GODREJPROP FLUOROCHEM TIINDIA IPCALAB AEGISLOG FACT GLAXO
M&MFIN SONACOMS VMM INDOMIM GLAND HINDCOPPER UPL UPLPP1 AIIL MPHASIS
AJANTPHARM KEI 360ONE PETRONET SUPREMEIND NAVINFLUOR CPPLUS EMBASSY BDL RVNL
BALKRISIND PREMIERENE STLTECH THERMAX PATANJALI JBCHEPHARM KPRMILL PAGEIND GODREJIND POONAWALLA
MEDANTA CUPID NH VOLTAS BAGMANE CONCOR ASTRAL PWL ENDURANCE EMCURE
ANANDRATHI JKCEMENT IRCTC 3MINDIA LTTS AIAENG NLCINDIA EXIDEIND COCHINSHIP TATAINVEST
PIIND HUDCO PTCIL CRISIL MINDSPACE HSCL AEGISVOPAK WOCKPHARMA SAILIFE HFCL
DHOOTTRANS UBL KARURVYSYA STARHEALTH ITCHOTELS HEXT DALBHARAT LALPATHLAB DELHIVERY ESCORTS
NUVAMA BLUESTARCO JUBLFOOD KIMS ABSLAMC IREDA TATATECH NIACL REDINGTON GODFRYPHLP
IKS MANAPPURAM LICHSGFIN HONAUT UCOBANK KIRLOSENG PNBHOUSING ACMESOLAR RUBICON SHYAMMETL
""".split()


def norm_symbol(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", s).lower()


def wma_fast(values: np.ndarray, n: int) -> np.ndarray:
    values = np.asarray(values, dtype=float)
    out = np.full(values.shape, np.nan, dtype=float)
    if len(values) < n:
        return out
    weights = np.arange(1, n + 1, dtype=float)
    conv = np.convolve(values, weights[::-1], mode="valid") / weights.sum()
    out[n - 1:] = conv
    return out


def prepare_symbol(path: Path, symbol: str) -> pd.DataFrame:
    df = pd.read_csv(path, usecols=lambda c: c in {"Date", "Open", "High", "Low", "Close", "Volume"})
    if df.empty:
        return df
    df["Date"] = pd.to_datetime(df["Date"], errors="coerce")
    for c in ["Open", "High", "Low", "Close", "Volume"]:
        if c in df:
            df[c] = pd.to_numeric(df[c], errors="coerce")
    df = (
        df.dropna(subset=["Date", "Open", "High", "Low", "Close"])
          .drop_duplicates(subset=["Date"], keep="last")
          .sort_values("Date")
          .reset_index(drop=True)
    )
    if len(df) < 46:
        return pd.DataFrame()

    df["WMA5"] = wma_fast(df["Low"].to_numpy(), 5)
    df["WMA45"] = wma_fast(df["Low"].to_numpy(), 45)
    prev_close = df["Close"].shift(1)
    tr = pd.concat(
        [
            df["High"] - df["Low"],
            (df["High"] - prev_close).abs(),
            (df["Low"] - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    df["ATR14"] = tr.ewm(alpha=1.0 / ATR_PERIOD, adjust=False, min_periods=ATR_PERIOD).mean()
    df["Bull"] = (df["WMA5"] > df["WMA45"]) & (df["WMA5"].shift(1) <= df["WMA45"].shift(1))
    df["Bear"] = (df["WMA5"] < df["WMA45"]) & (df["WMA5"].shift(1) >= df["WMA45"].shift(1))
    df["Symbol"] = symbol
    return df[["Date", "Symbol", "Open", "High", "Low", "Close", "ATR14", "Bull", "Bear"]]


@dataclass
class Position:
    symbol: str
    shares: int
    entry_date: pd.Timestamp
    entry_price: float
    stop_price: float
    target_price: float
    atr_at_entry: float
    invested: float
    last_price: float


def compute_drawdown(equity: pd.Series):
    peak = equity.cummax()
    dd = equity / peak - 1.0
    max_dd = float(dd.min()) if len(dd) else float("nan")
    longest = cur = 0
    for x in dd.to_numpy():
        if x < -1e-12:
            cur += 1
            longest = max(longest, cur)
        else:
            cur = 0
    return max_dd, int(longest)


def backtest(all_data: pd.DataFrame, coverage: pd.DataFrame):
    cash = INITIAL_CAPITAL
    positions: Dict[str, Position] = {}
    trades: List[dict] = []
    eq_rows: List[dict] = []

    all_data = all_data.sort_values(["Date", "Symbol"]).reset_index(drop=True)

    for date, day in all_data.groupby("Date", sort=True):
        rows = {r.Symbol: r for r in day.itertuples(index=False)}

        for sym, pos in positions.items():
            row = rows.get(sym)
            if row is not None and np.isfinite(row.Close):
                pos.last_price = float(row.Close)

        exit_syms = []
        for sym, pos in list(positions.items()):
            row = rows.get(sym)
            if row is None or date <= pos.entry_date:
                continue

            o, h, l, c = map(float, [row.Open, row.High, row.Low, row.Close])
            exit_price = None
            reason = None

            if o <= pos.stop_price:
                exit_price, reason = o, "STOP_GAP"
            elif o >= pos.target_price:
                exit_price, reason = o, "TARGET_GAP"
            else:
                stop_hit = l <= pos.stop_price
                target_hit = h >= pos.target_price
                if stop_hit and target_hit:
                    exit_price, reason = pos.stop_price, "STOP_BOTH_HIT"
                elif stop_hit:
                    exit_price, reason = pos.stop_price, "STOP"
                elif target_hit:
                    exit_price, reason = pos.target_price, "TARGET"
                elif bool(row.Bear):
                    exit_price, reason = c, "BEAR_CROSS"

            if exit_price is not None:
                proceeds = pos.shares * exit_price
                cash += proceeds
                pnl = (exit_price - pos.entry_price) * pos.shares
                ret = exit_price / pos.entry_price - 1.0
                trades.append(
                    {
                        "Symbol": sym,
                        "EntryDate": pos.entry_date,
                        "ExitDate": date,
                        "EntryPrice": pos.entry_price,
                        "ExitPrice": exit_price,
                        "Shares": pos.shares,
                        "Invested": pos.invested,
                        "PnL": pnl,
                        "ReturnPct": ret,
                        "HoldingCalendarDays": int((date - pos.entry_date).days),
                        "ATRAtEntry": pos.atr_at_entry,
                        "StopPrice": pos.stop_price,
                        "TargetPrice": pos.target_price,
                        "ExitReason": reason,
                    }
                )
                exit_syms.append(sym)

        for sym in exit_syms:
            positions.pop(sym, None)

        candidates = []
        for row in day.itertuples(index=False):
            if (
                bool(row.Bull)
                and row.Symbol not in positions
                and np.isfinite(row.ATR14)
                and float(row.ATR14) > 0
                and float(row.Close) > 0
            ):
                candidates.append(row)

        if candidates and cash > 0:
            allocation = cash / len(candidates)
            planned = []
            for row in candidates:
                px = float(row.Close)
                shares = int(math.floor(allocation / px))
                if shares > 0:
                    planned.append((row, shares))

            for row, shares in planned:
                px = float(row.Close)
                cost = shares * px
                if cost > cash + 1e-9:
                    shares = int(math.floor(cash / px))
                    cost = shares * px
                if shares <= 0:
                    continue
                atr = float(row.ATR14)
                stop_distance = min(ATR_MULT * atr, MAX_STOP_PCT * px)
                stop_price = px - stop_distance
                target_price = px * (1.0 + TARGET_PCT)
                cash -= cost
                positions[row.Symbol] = Position(
                    symbol=row.Symbol,
                    shares=shares,
                    entry_date=date,
                    entry_price=px,
                    stop_price=stop_price,
                    target_price=target_price,
                    atr_at_entry=atr,
                    invested=cost,
                    last_price=px,
                )

        holdings_value = sum(p.shares * p.last_price for p in positions.values())
        equity = cash + holdings_value
        exposure = holdings_value / equity if equity > 0 else 0.0
        eq_rows.append(
            {
                "Date": date,
                "Equity": equity,
                "Cash": cash,
                "HoldingsValue": holdings_value,
                "Exposure": exposure,
                "OpenPositions": len(positions),
            }
        )

    equity_df = pd.DataFrame(eq_rows).sort_values("Date").drop_duplicates("Date", keep="last")
    if equity_df.empty:
        raise RuntimeError("No equity curve produced.")

    final_date = equity_df["Date"].iloc[-1]
    if positions:
        for sym, pos in list(positions.items()):
            exit_price = pos.last_price
            proceeds = pos.shares * exit_price
            cash += proceeds
            pnl = (exit_price - pos.entry_price) * pos.shares
            ret = exit_price / pos.entry_price - 1.0
            trades.append(
                {
                    "Symbol": sym,
                    "EntryDate": pos.entry_date,
                    "ExitDate": final_date,
                    "EntryPrice": pos.entry_price,
                    "ExitPrice": exit_price,
                    "Shares": pos.shares,
                    "Invested": pos.invested,
                    "PnL": pnl,
                    "ReturnPct": ret,
                    "HoldingCalendarDays": int((final_date - pos.entry_date).days),
                    "ATRAtEntry": pos.atr_at_entry,
                    "StopPrice": pos.stop_price,
                    "TargetPrice": pos.target_price,
                    "ExitReason": "END_OF_TEST",
                }
            )
        positions.clear()
        equity_df.loc[equity_df.index[-1], ["Equity", "Cash", "HoldingsValue", "Exposure", "OpenPositions"]] = [
            cash, cash, 0.0, 0.0, 0
        ]

    trades_df = pd.DataFrame(trades)
    if not trades_df.empty:
        trades_df = trades_df.sort_values(["ExitDate", "Symbol"]).reset_index(drop=True)

    return equity_df, trades_df


def metric_summary(equity_df: pd.DataFrame, trades_df: pd.DataFrame, coverage: pd.DataFrame):
    eq = equity_df.set_index("Date")["Equity"].astype(float)
    start_date = eq.index.min()
    end_date = eq.index.max()
    final = float(eq.iloc[-1])
    total_ret = final / INITIAL_CAPITAL - 1.0
    years = max((end_date - start_date).days / 365.2425, 1 / 365.2425)
    cagr = (final / INITIAL_CAPITAL) ** (1.0 / years) - 1.0

    daily = eq.pct_change().dropna()
    ann_vol = float(daily.std(ddof=1) * np.sqrt(252)) if len(daily) > 1 else float("nan")
    sharpe = float(daily.mean() / daily.std(ddof=1) * np.sqrt(252)) if daily.std(ddof=1) > 0 else float("nan")
    downside = daily[daily < 0]
    sortino = (
        float(daily.mean() / downside.std(ddof=1) * np.sqrt(252))
        if len(downside) > 1 and downside.std(ddof=1) > 0
        else float("nan")
    )
    max_dd, max_dd_days = compute_drawdown(eq)
    calmar = float(cagr / abs(max_dd)) if max_dd < 0 else float("nan")

    exp_mean = float(equity_df["Exposure"].mean())
    exp_median = float(equity_df["Exposure"].median())
    max_pos = int(equity_df["OpenPositions"].max())
    avg_pos = float(equity_df["OpenPositions"].mean())

    trade_metrics = {}
    if not trades_df.empty:
        wins = trades_df["PnL"] > 0
        losses = trades_df["PnL"] < 0
        gp = float(trades_df.loc[wins, "PnL"].sum())
        gl = float(-trades_df.loc[losses, "PnL"].sum())
        trade_metrics = {
            "trades": int(len(trades_df)),
            "wins": int(wins.sum()),
            "losses": int(losses.sum()),
            "breakeven": int((trades_df["PnL"] == 0).sum()),
            "win_rate": float(wins.mean()),
            "avg_trade_return": float(trades_df["ReturnPct"].mean()),
            "median_trade_return": float(trades_df["ReturnPct"].median()),
            "avg_win_return": float(trades_df.loc[wins, "ReturnPct"].mean()) if wins.any() else None,
            "avg_loss_return": float(trades_df.loc[losses, "ReturnPct"].mean()) if losses.any() else None,
            "best_trade_return": float(trades_df["ReturnPct"].max()),
            "worst_trade_return": float(trades_df["ReturnPct"].min()),
            "gross_profit": gp,
            "gross_loss_abs": gl,
            "profit_factor": (gp / gl) if gl > 0 else None,
            "expectancy_rupees_per_trade": float(trades_df["PnL"].mean()),
            "avg_holding_calendar_days": float(trades_df["HoldingCalendarDays"].mean()),
            "median_holding_calendar_days": float(trades_df["HoldingCalendarDays"].median()),
            "exit_reason_counts": {str(k): int(v) for k, v in trades_df["ExitReason"].value_counts().items()},
        }

    summary = {
        "assumptions": {
            "initial_capital_inr": INITIAL_CAPITAL,
            "wma_fast": 5,
            "wma_slow": 45,
            "indicator_price": "Low",
            "entry": "same-day close on bullish WMA5/WMA45 crossover",
            "profit_target_pct": TARGET_PCT,
            "atr_period": ATR_PERIOD,
            "atr_multiple": ATR_MULT,
            "max_stop_pct": MAX_STOP_PCT,
            "bearish_exit": "same-day close on bearish WMA5/WMA45 crossover",
            "both_stop_and_target_same_bar": "stop assumed first",
            "position_sizing": "whole shares; available cash split equally among same-day new signals",
            "costs": "no brokerage, taxes, slippage, dividends, or interest",
            "universe": "current top 300 NSE listings by market cap as captured 2026-09-18; survivorship-biased",
        },
        "period": {
            "start": str(start_date.date()),
            "end": str(end_date.date()),
            "years": years,
        },
        "coverage": {
            "requested_symbols": int(len(coverage)),
            "matched_symbols": int(coverage["Matched"].sum()),
            "missing_symbols": coverage.loc[~coverage["Matched"], "Symbol"].tolist(),
            "matched_but_too_short": coverage.loc[coverage["Matched"] & ~coverage["Usable"], "Symbol"].tolist(),
            "usable_symbols": int(coverage["Usable"].sum()),
        },
        "portfolio": {
            "start_capital_inr": INITIAL_CAPITAL,
            "end_capital_inr": final,
            "net_profit_inr": final - INITIAL_CAPITAL,
            "total_return": total_ret,
            "cagr": cagr,
            "max_drawdown": max_dd,
            "max_drawdown_trading_days": max_dd_days,
            "annualized_volatility": ann_vol,
            "sharpe_like_rf0": sharpe,
            "sortino_like_rf0": sortino,
            "calmar": calmar,
            "avg_exposure": exp_mean,
            "median_exposure": exp_median,
            "max_concurrent_positions": max_pos,
            "avg_open_positions": avg_pos,
        },
        "trades": trade_metrics,
    }
    return summary


def periodic_returns(equity_df: pd.DataFrame):
    s = equity_df.set_index("Date")["Equity"].astype(float)
    monthly_end = s.resample("ME").last().dropna()
    monthly = monthly_end.pct_change()
    if len(monthly_end):
        monthly.iloc[0] = monthly_end.iloc[0] / INITIAL_CAPITAL - 1.0
    monthly = monthly.dropna()

    yearly_end = s.resample("YE").last().dropna()
    yearly = yearly_end.pct_change()
    if len(yearly_end):
        yearly.iloc[0] = yearly_end.iloc[0] / INITIAL_CAPITAL - 1.0
    yearly = yearly.dropna()

    yearly_df = pd.DataFrame({"Year": yearly.index.year, "ReturnPct": yearly.to_numpy()})
    monthly_df = pd.DataFrame(
        {"Month": monthly.index.strftime("%Y-%m"), "ReturnPct": monthly.to_numpy()}
    )
    return monthly, yearly_df, monthly_df


def monte_carlo_block_bootstrap(monthly: pd.Series, n_paths=MC_PATHS, seed=RNG_SEED):
    vals = monthly.to_numpy(dtype=float)
    vals = vals[np.isfinite(vals)]
    if len(vals) < 12:
        raise RuntimeError(f"Need >=12 monthly returns for Monte Carlo, got {len(vals)}")

    block = 3 if len(vals) >= 15 else 1
    if block == 3:
        blocks = np.stack([vals[i:i + block] for i in range(len(vals) - block + 1)], axis=0)
    else:
        blocks = vals[:, None]

    rng = np.random.default_rng(seed)

    def simulate(months: int):
        n_blocks = int(math.ceil(months / block))
        thresholds = np.array([1.0, 2.0, 3.0, 4.0, 5.0])
        counts = np.zeros(len(thresholds), dtype=np.int64)
        profitable = 0
        terminals = np.empty(n_paths, dtype=np.float64)
        done = 0
        chunk = 20_000

        while done < n_paths:
            m = min(chunk, n_paths - done)
            idx = rng.integers(0, len(blocks), size=(m, n_blocks))
            sampled = blocks[idx].reshape(m, n_blocks * block)[:, :months]
            terminal_mult = np.prod(1.0 + sampled, axis=1)
            terminals[done:done + m] = terminal_mult
            profitable += int(np.sum(terminal_mult > 1.0))
            counts += np.array([(terminal_mult >= t).sum() for t in thresholds], dtype=np.int64)
            done += m

        qs = np.quantile(terminals, [0.01, 0.05, 0.10, 0.25, 0.50, 0.75, 0.90, 0.95, 0.99])
        return {
            "paths": int(n_paths),
            "months": int(months),
            "bootstrap_block_months": int(block),
            "prob_profitable": float(profitable / n_paths),
            "prob_at_least_1x": float(counts[0] / n_paths),
            "prob_at_least_2x": float(counts[1] / n_paths),
            "prob_at_least_3x": float(counts[2] / n_paths),
            "prob_at_least_4x": float(counts[3] / n_paths),
            "prob_at_least_5x": float(counts[4] / n_paths),
            "terminal_multiple_mean": float(np.mean(terminals)),
            "terminal_multiple_std": float(np.std(terminals, ddof=1)),
            "terminal_multiple_percentiles": {
                "p01": float(qs[0]), "p05": float(qs[1]), "p10": float(qs[2]),
                "p25": float(qs[3]), "p50": float(qs[4]), "p75": float(qs[5]),
                "p90": float(qs[6]), "p95": float(qs[7]), "p99": float(qs[8]),
            },
            "terminal_inr_percentiles": {
                "p01": float(qs[0] * INITIAL_CAPITAL),
                "p05": float(qs[1] * INITIAL_CAPITAL),
                "p10": float(qs[2] * INITIAL_CAPITAL),
                "p25": float(qs[3] * INITIAL_CAPITAL),
                "p50": float(qs[4] * INITIAL_CAPITAL),
                "p75": float(qs[5] * INITIAL_CAPITAL),
                "p90": float(qs[6] * INITIAL_CAPITAL),
                "p95": float(qs[7] * INITIAL_CAPITAL),
                "p99": float(qs[8] * INITIAL_CAPITAL),
            },
        }

    return {
        "method": "empirical monthly-return bootstrap, contiguous 3-month blocks sampled with replacement",
        "seed": int(seed),
        "source_months": int(len(vals)),
        "one_year": simulate(12),
        "five_year": simulate(60),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", required=True)
    ap.add_argument("--out-dir", required=True)
    args = ap.parse_args()

    data_dir = Path(args.data_dir)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    files = list(data_dir.glob("*.csv"))
    if not files:
        raise RuntimeError(f"No CSV files found under {data_dir}")

    file_map = {}
    for p in files:
        file_map.setdefault(norm_symbol(p.stem), p)

    coverage_rows = []
    frames = []
    for i, sym in enumerate(SYMBOLS, 1):
        key = norm_symbol(sym)
        path = file_map.get(key)
        matched = path is not None
        usable = False
        first_date = last_date = None
        rows = 0
        if path is not None:
            try:
                df = prepare_symbol(path, sym)
                if not df.empty:
                    usable = True
                    first_date = str(df["Date"].min().date())
                    last_date = str(df["Date"].max().date())
                    rows = int(len(df))
                    frames.append(df)
            except Exception as exc:
                print(f"WARN {sym}: {exc}")

        coverage_rows.append(
            {
                "Rank": i,
                "Symbol": sym,
                "Matched": matched,
                "Usable": usable,
                "File": path.name if path else None,
                "FirstDate": first_date,
                "LastDate": last_date,
                "Rows": rows,
            }
        )

    coverage = pd.DataFrame(coverage_rows)
    coverage.to_csv(out_dir / "universe_coverage.csv", index=False)
    if not frames:
        raise RuntimeError("None of the top-300 symbols could be loaded.")

    all_data = pd.concat(frames, ignore_index=True)
    print(
        f"Loaded {coverage['Usable'].sum()} usable symbols, "
        f"{len(all_data):,} daily rows, "
        f"{all_data['Date'].min().date()} -> {all_data['Date'].max().date()}"
    )

    equity_df, trades_df = backtest(all_data, coverage)
    summary = metric_summary(equity_df, trades_df, coverage)
    monthly, yearly_df, monthly_df = periodic_returns(equity_df)
    mc = monte_carlo_block_bootstrap(monthly)

    equity_df.to_csv(out_dir / "equity_curve.csv", index=False)
    trades_df.to_csv(out_dir / "trades.csv", index=False)
    yearly_df.to_csv(out_dir / "yearly_returns.csv", index=False)
    monthly_df.to_csv(out_dir / "monthly_returns.csv", index=False)

    with open(out_dir / "summary.json", "w") as f:
        json.dump(summary, f, indent=2, allow_nan=False)
    with open(out_dir / "monte_carlo.json", "w") as f:
        json.dump(mc, f, indent=2, allow_nan=False)

    combined = {"summary": summary, "monte_carlo": mc}
    with open(out_dir / "result.json", "w") as f:
        json.dump(combined, f, indent=2, allow_nan=False)

    print(json.dumps(combined, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
