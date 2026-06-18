"""
Machine-learning lab for the AlgoTrade Beta dashboard.

This package is fully self-contained and **does not modify** any existing
strategy, engine, broker, or UI behaviour. It powers the dedicated
"ML Lab" page (`src/ui/pages/ml_lab.py`).

Approach (from-scratch directional ML on NIFTY option contracts):
  1. `contracts`  — discover cached NIFTY option (CE/PE) contracts and map
                    their instrument tokens to strike/type/expiry.
  2. `dataset`    — build causal (no-lookahead) features and triple-barrier
                    1:3 win/loss labels per contract and timeframe.
  3. `models`     — a registry of regularised classifiers (core ML +
                    famous paper-backed trading models) with a strict
                    chronological train / validation / test split.
  4. `trade_sim`  — turn model predictions into a non-overlapping trade
                    sequence and compute trading metrics (P&L, win rate,
                    Sharpe, max drawdown, profit factor).

Lookahead bias is forbidden here exactly as in the backtest engine: every
feature for row `i` is computed from rows `0..i` only, and every label is
resolved by walking *forward* from `i` using completed candles.
"""
from __future__ import annotations
