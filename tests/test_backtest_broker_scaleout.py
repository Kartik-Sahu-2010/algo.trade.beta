"""
Direct unit tests for BacktestBroker.check_exit_on_candle scale-out / breakeven paths.

These hit branches that the BUY-only, CONSERVATIVE engine integration tests cannot
reach: OPTIMISTIC / INTRABAR_UNKNOWN same-candle conflicts, the close-exit policy with
a partial fill, breakeven timing across candles, multi-lot quantities, and the
stop+R/2 same-candle case.

Reference trade: entry=100, stop=90 (risk=10), full target=140, R/2 scale target=120,
two lots (scale out one lot at 120, ride one lot to 140).
"""
import pytz
from datetime import datetime

import pytest

from src.brokers.backtest_broker import BacktestBroker, TARGET_OR_SLOW_EMA_CLOSE_EXIT
from src.core.enums import ExitReason, FillPolicy, Side, TradeStatus
from src.core.models import Trade

IST = pytz.timezone("Asia/Kolkata")
TS = IST.localize(datetime(2025, 1, 2, 9, 30))


def _scaled_trade(
    *,
    entry=100.0,
    stop=90.0,
    target=140.0,
    qty=2,
    scale_target=120.0,
    scale_qty=1,
    breakeven=False,
    buffer=0.0,
    exit_policy=None,
) -> Trade:
    meta = {
        "scale_out_target": scale_target,
        "scale_out_qty": scale_qty,
        "scale_out_done": False,
        "breakeven_on_partial": breakeven,
        "breakeven_buffer": buffer,
    }
    if exit_policy:
        meta["exit_policy"] = exit_policy
    return Trade(
        symbol="T",
        entry_time=TS,
        side=Side.BUY,
        entry_price=entry,
        quantity=qty,
        stop_loss=stop,
        target=target,
        status=TradeStatus.OPEN,
        metadata=meta,
    )


# --------------------------------------------------------------------------- #
# Partial fill bookkeeping
# --------------------------------------------------------------------------- #
def test_partial_books_and_trade_stays_open():
    b = BacktestBroker()
    t = _scaled_trade()
    closed = b.check_exit_on_candle(t, candle_high=125, candle_low=115, candle_close=122, candle_timestamp=TS)
    assert closed is False
    assert t.is_open
    assert t.metadata["scale_out_done"] is True
    assert t.metadata["partial_pnl"] == pytest.approx(20.0)   # (120-100)*1
    assert t.metadata["partial_exit_price"] == pytest.approx(120.0)


def test_partial_only_books_once_across_candles():
    b = BacktestBroker()
    t = _scaled_trade()
    b.check_exit_on_candle(t, candle_high=125, candle_low=115, candle_close=122, candle_timestamp=TS)
    # A second candle that again pierces the scale target must not re-book the partial.
    assert b._partial_target_hit(t, 130) is False


def test_multi_lot_partial_qty():
    b = BacktestBroker()
    t = _scaled_trade(qty=4, scale_qty=2)
    b.check_exit_on_candle(t, candle_high=125, candle_low=115, candle_close=122, candle_timestamp=TS)
    assert t.metadata["partial_pnl"] == pytest.approx(40.0)    # (120-100)*2
    closed = b.check_exit_on_candle(t, candle_high=145, candle_low=130, candle_close=142, candle_timestamp=TS)
    assert closed
    assert t.exit_reason == ExitReason.TARGET
    assert t.pnl == pytest.approx(120.0)                       # 40 + (140-100)*2


# --------------------------------------------------------------------------- #
# Same-candle fill-policy conflicts (stop AND full target)
# --------------------------------------------------------------------------- #
def test_conservative_same_candle_stop_no_partial():
    b = BacktestBroker(fill_policy=FillPolicy.CONSERVATIVE)
    t = _scaled_trade()
    closed = b.check_exit_on_candle(t, candle_high=145, candle_low=88, candle_close=100, candle_timestamp=TS)
    assert closed
    assert t.exit_reason == ExitReason.STOP_LOSS
    assert not t.metadata.get("scale_out_done")
    assert t.pnl == pytest.approx(-20.0)                       # (90-100)*2


def test_optimistic_same_candle_books_partial_and_target():
    b = BacktestBroker(fill_policy=FillPolicy.OPTIMISTIC)
    t = _scaled_trade()
    closed = b.check_exit_on_candle(t, candle_high=145, candle_low=88, candle_close=100, candle_timestamp=TS)
    assert closed
    assert t.exit_reason == ExitReason.TARGET
    assert t.metadata["scale_out_done"]
    assert t.pnl == pytest.approx(60.0)                        # 20 + (140-100)*1


def test_intrabar_unknown_marks_ambiguous():
    b = BacktestBroker(fill_policy=FillPolicy.INTRABAR_UNKNOWN)
    t = _scaled_trade()
    closed = b.check_exit_on_candle(t, candle_high=145, candle_low=88, candle_close=100, candle_timestamp=TS)
    assert closed
    assert t.status == TradeStatus.AMBIGUOUS
    assert t.exit_reason == ExitReason.STOP_LOSS


def test_stop_and_r2_same_candle_conservative_stops_without_partial():
    """Candle hits the stop and the R/2 level (but not the full target) → stop wins, no partial."""
    b = BacktestBroker(fill_policy=FillPolicy.CONSERVATIVE)
    t = _scaled_trade()
    closed = b.check_exit_on_candle(t, candle_high=122, candle_low=88, candle_close=95, candle_timestamp=TS)
    assert closed
    assert t.exit_reason == ExitReason.STOP_LOSS
    assert not t.metadata.get("scale_out_done")
    assert t.pnl == pytest.approx(-20.0)


# --------------------------------------------------------------------------- #
# Close-exit policy (TARGET_OR_SLOW_EMA_CLOSE) with scale-out
# --------------------------------------------------------------------------- #
def test_close_exit_policy_partial_then_trend_invalid():
    b = BacktestBroker()
    t = _scaled_trade(exit_policy=TARGET_OR_SLOW_EMA_CLOSE_EXIT)
    closed = b.check_exit_on_candle(
        t, candle_high=125, candle_low=115, candle_close=118, candle_timestamp=TS, candle_slow_ema=119.0
    )
    assert closed
    assert t.metadata["scale_out_done"]
    assert t.exit_reason == ExitReason.TREND_INVALID
    assert t.pnl == pytest.approx(38.0)                        # 20 + (118-100)*1


def test_close_exit_policy_partial_then_target():
    b = BacktestBroker()
    t = _scaled_trade(exit_policy=TARGET_OR_SLOW_EMA_CLOSE_EXIT)
    closed = b.check_exit_on_candle(
        t, candle_high=145, candle_low=120, candle_close=142, candle_timestamp=TS, candle_slow_ema=119.0
    )
    assert closed
    assert t.exit_reason == ExitReason.TARGET
    assert t.pnl == pytest.approx(60.0)                        # 20 + (140-100)*1


# --------------------------------------------------------------------------- #
# Breakeven timing across candles
# --------------------------------------------------------------------------- #
def test_breakeven_set_on_partial_applies_from_next_candle():
    b = BacktestBroker()
    t = _scaled_trade(breakeven=True)
    # Candle 1: tags the R/2 target AND dips to 95 (below entry 100 but above original
    # stop 90). The partial books and the stop moves to breakeven, but the same candle's
    # dip must NOT stop the remaining lot.
    c1 = b.check_exit_on_candle(t, candle_high=125, candle_low=95, candle_close=110, candle_timestamp=TS)
    assert c1 is False
    assert t.is_open
    assert t.metadata["breakeven_applied"] is True
    assert t.metadata["active_stop"] == pytest.approx(100.0)
    # Candle 2: dips to 99 → breakeven stop hit, exits at entry.
    c2 = b.check_exit_on_candle(t, candle_high=101, candle_low=99, candle_close=100, candle_timestamp=TS)
    assert c2
    assert t.exit_reason == ExitReason.BREAKEVEN
    assert t.metadata["final_exit_price"] == pytest.approx(100.0)   # remaining lot exits at entry
    assert t.pnl == pytest.approx(20.0)                        # partial only; second lot scratch
    assert t.stop_loss == pytest.approx(90.0)                  # original stop unchanged (risk basis)


def test_breakeven_buffer_lifts_protected_stop():
    b = BacktestBroker()
    t = _scaled_trade(breakeven=True, buffer=2.0)
    b.check_exit_on_candle(t, candle_high=125, candle_low=115, candle_close=120, candle_timestamp=TS)
    assert t.metadata["active_stop"] == pytest.approx(102.0)
    closed = b.check_exit_on_candle(t, candle_high=103, candle_low=101, candle_close=102, candle_timestamp=TS)
    assert closed
    assert t.exit_reason == ExitReason.BREAKEVEN
    assert t.pnl == pytest.approx(22.0)                        # 20 + (102-100)*1


def test_force_exit_after_breakeven():
    b = BacktestBroker()
    t = _scaled_trade(breakeven=True)
    b.check_exit_on_candle(t, candle_high=125, candle_low=115, candle_close=122, candle_timestamp=TS)
    assert t.metadata["breakeven_applied"]
    closed = b.check_exit_on_candle(
        t, candle_high=130, candle_low=120, candle_close=128, candle_timestamp=TS, is_force_exit=True
    )
    assert closed
    assert t.exit_reason == ExitReason.FORCE_EXIT
    assert t.pnl == pytest.approx(48.0)                        # 20 + (128-100)*1


# --------------------------------------------------------------------------- #
# Non-scaled trades are unaffected (regression)
# --------------------------------------------------------------------------- #
def test_non_scaled_trade_plain_target_unchanged():
    b = BacktestBroker()
    t = Trade(
        symbol="T", entry_time=TS, side=Side.BUY, entry_price=100.0, quantity=1,
        stop_loss=90.0, target=140.0, status=TradeStatus.OPEN, metadata={},
    )
    closed = b.check_exit_on_candle(t, candle_high=145, candle_low=95, candle_close=142, candle_timestamp=TS)
    assert closed
    assert t.exit_reason == ExitReason.TARGET
    assert t.pnl == pytest.approx(40.0)
    assert t.metadata.get("final_exit_price") == pytest.approx(140.0)
    assert not t.metadata.get("scale_out_done")


def test_non_scaled_trade_plain_stop_unchanged():
    b = BacktestBroker()
    t = Trade(
        symbol="T", entry_time=TS, side=Side.BUY, entry_price=100.0, quantity=1,
        stop_loss=90.0, target=140.0, status=TradeStatus.OPEN, metadata={},
    )
    closed = b.check_exit_on_candle(t, candle_high=105, candle_low=88, candle_close=92, candle_timestamp=TS)
    assert closed
    assert t.exit_reason == ExitReason.STOP_LOSS
    assert t.pnl == pytest.approx(-10.0)
