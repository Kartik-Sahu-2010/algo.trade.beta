"""Offline tests for the per-day rolling ATM sweep orchestration.

The Kite provider, credentials, and Streamlit surface are all mocked so the
strike-planning, per-day bucketing, and verdict aggregation run deterministically
without a live session.
"""
from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from src.ui.backtest import rolling_sweep
from src.ui.backtest.rolling_sweep import (
    _bucket_variants,
    _daily_open_by_date,
    _offset_label,
    _plan_day_strikes,
    _series_pnls_by_date,
    run_rolling_atm_sweep,
)

STRIKES = [23000, 23050, 23100, 23150, 23200, 23250, 23300, 23350, 23400]


# --------------------------------------------------------------------------- #
# Pure helpers
# --------------------------------------------------------------------------- #
def test_offset_label():
    assert _offset_label(0) == "ATM"
    assert _offset_label(1) == "ATM+1"
    assert _offset_label(-2) == "ATM-2"


def test_plan_snaps_open_to_nearest_strike():
    atm, plan = _plan_day_strikes(23205, STRIKES, 1)
    assert atm == 23200
    assert plan == [(23150, -1), (23200, 0), (23250, 1)]


def test_plan_clips_at_chain_boundary():
    atm, plan = _plan_day_strikes(23010, STRIKES, 2)
    assert atm == 23000
    # No strikes below 23000, so only ATM and the two above survive.
    assert plan == [(23000, 0), (23050, 1), (23100, 2)]


def test_plan_empty_when_no_strikes():
    assert _plan_day_strikes(23000, [], 1) == (0, [])


def test_series_pnls_grouped_by_entry_date_and_filtered_by_status():
    trades = pd.DataFrame(
        {
            "pnl": [5.0, -3.0, 2.0, 99.0],
            "status": ["CLOSED", "CLOSED", "AMBIGUOUS", "OPEN"],
            "entry_time": pd.to_datetime(
                ["2026-06-09 09:30", "2026-06-09 10:30", "2026-06-10 09:30", "2026-06-10 11:00"]
            ),
            "entry_price": [100.0, 100.0, 100.0, 100.0],
            "exit_price": [105.0, 97.0, 102.0, 199.0],
            "quantity": [1, 1, 1, 1],
        }
    )
    by_date = _series_pnls_by_date(trades)
    assert sorted(by_date) == [date(2026, 6, 9), date(2026, 6, 10)]
    # Each date now maps to {"pnls": ndarray, "cost": float}.
    assert list(by_date[date(2026, 6, 9)]["pnls"]) == [5.0, -3.0]
    assert "cost" in by_date[date(2026, 6, 9)]
    # OPEN trade is dropped; only the AMBIGUOUS one remains for 06-10.
    assert list(by_date[date(2026, 6, 10)]["pnls"]) == [2.0]


def test_bucket_variants_ordered_ce_then_pe():
    buckets = {(-1, "CE"): [1.0], (0, "CE"): [2.0], (1, "PE"): [-1.0], (0, "PE"): [3.0]}
    variants = _bucket_variants(buckets, 1)
    labels = [v["label"] for v in variants]
    assert labels == ["ATM-1 CE", "ATM CE", "ATM PE", "ATM+1 PE"]


def test_daily_open_by_date():
    candles = pd.DataFrame(
        {
            "timestamp": pd.to_datetime(["2026-06-09 09:15", "2026-06-10 09:15"]),
            "open": [23205.0, 23255.0],
        }
    )
    assert _daily_open_by_date(candles) == {date(2026, 6, 9): 23205.0, date(2026, 6, 10): 23255.0}


# --------------------------------------------------------------------------- #
# End-to-end orchestration with mocked provider / Streamlit
# --------------------------------------------------------------------------- #
class _FakeProgress:
    def progress(self, *_args, **_kwargs):
        return self

    def empty(self):
        return None


class _FakeStreamlit:
    def __init__(self):
        self.errors: list[str] = []
        self.warnings: list[str] = []

    def error(self, msg):
        self.errors.append(msg)

    def warning(self, msg):
        self.warnings.append(msg)

    def progress(self, *_args, **_kwargs):
        return _FakeProgress()


class _FakeProvider:
    """Returns index daily candles; option series come from the patched _run_series_trades."""

    def get_instrument_token(self, symbol, exchange="NSE"):
        return 256265  # NIFTY 50 spot token

    def get_historical_candles(self, token, from_date, to_date, interval):
        assert interval == "day"
        return pd.DataFrame(
            {
                "timestamp": pd.to_datetime(["2026-06-09 09:15", "2026-06-10 09:15", "2026-06-11 09:15"]),
                "open": [23205.0, 23255.0, 23150.0],
            }
        )


def _fake_run_series_trades(_provider, _cfg, strike, opt_type, _underlying, dual_target=False):
    """Every needed strike trades once on each of the three days; PnL encodes the leg.

    The dual-target variant returns a different PnL/qty so the with vs without ledgers
    are distinguishable in the end-to-end test.
    """
    base_pnl = 10.0 if opt_type == "CE" else -4.0
    if dual_target:
        base_pnl *= 1.5
    qty = 2 if dual_target else 1
    rows = []
    for d in ("2026-06-09", "2026-06-10", "2026-06-11"):
        rows.append(
            {
                "pnl": base_pnl,
                "status": "CLOSED",
                "entry_time": pd.Timestamp(f"{d} 10:00"),
                "entry_price": 100.0,
                "exit_price": 100.0 + base_pnl,
                "quantity": qty,
            }
        )
    return pd.DataFrame(rows)


@pytest.fixture
def _patched(monkeypatch):
    fake_st = _FakeStreamlit()
    monkeypatch.setattr(rolling_sweep, "st", fake_st)
    monkeypatch.setattr(rolling_sweep, "kite_credentials", lambda: ("key", "token"))
    monkeypatch.setattr(rolling_sweep, "_build_provider", lambda *_: _FakeProvider())
    monkeypatch.setattr(rolling_sweep, "fetch_nfo_strikes", lambda *_: STRIKES)
    monkeypatch.setattr(rolling_sweep, "resolve_nfo_token", lambda *a, **k: 12345)
    monkeypatch.setattr(rolling_sweep, "_run_series_trades", _fake_run_series_trades)
    from types import SimpleNamespace

    monkeypatch.setattr(
        rolling_sweep,
        "_sweep_config",
        lambda values, n: SimpleNamespace(expiry=values.opt_expiry, dual_target=False),
    )
    return fake_st


def _values():
    from types import SimpleNamespace

    return SimpleNamespace(
        asset_type="Option",
        data_source="Kite Connect",
        opt_underlying="NIFTY",
        opt_expiry=date(2026, 6, 25),
        from_date=date(2026, 6, 9),
        to_date=date(2026, 6, 11),
    )


def test_rolling_sweep_end_to_end(_patched):
    result = run_rolling_atm_sweep(_values(), offset_count=1)
    assert result is not None
    assert _patched.errors == []

    # Three trading days, all traded, 3 strikes/day (ATM ±1).
    assert result.days_traded == 3
    assert result.strikes_per_day == 3
    # Per-day rows + a trailing TOTAL row.
    days = result.daily[result.daily["Date"] != "TOTAL"]
    assert len(days) == 3
    assert set(days["ATM Strike"].dropna().astype(int)) == {23200, 23250, 23150}
    # 3 strikes × CE(win)/PE(loss) per day → 6 trades, 3 winners each day.
    assert set(days["Trades"]) == {6}
    assert set(days["Wins"]) == {3}

    # Comparison ledger: primary is "without dual" (cfg.dual_target=False), alt is "with dual".
    assert result.primary_dual_target is False
    assert result.alt_dual_target is True
    assert result.daily_alt is not None
    alt_days = result.daily_alt[result.daily_alt["Date"] != "TOTAL"]
    assert len(alt_days) == 3
    # The dual-target variant returns different PnL, so the ledgers must differ.
    primary_total = float(result.daily[result.daily["Date"] == "TOTAL"]["Gross PnL (₹)"].iloc[0])
    alt_total = float(result.daily_alt[result.daily_alt["Date"] == "TOTAL"]["Gross PnL (₹)"].iloc[0])
    assert primary_total != alt_total

    # Buckets pool by relative moneyness for both legs: 3 offsets × CE/PE = 6 variants.
    labels = {v.label for v in result.verdict.variants}
    assert labels == {
        "ATM-1 CE", "ATM CE", "ATM+1 CE",
        "ATM-1 PE", "ATM PE", "ATM+1 PE",
    }
    assert result.verdict.confidence_level != "NO DATA"


def test_rolling_sweep_requires_index_mapping(_patched):
    vals = _values()
    vals.opt_underlying = "RELIANCE"
    result = run_rolling_atm_sweep(vals, offset_count=1)
    assert result is None
    assert any("index spot mapping" in e for e in _patched.errors)
