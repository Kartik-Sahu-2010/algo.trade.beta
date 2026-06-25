"""
Integration tests for the BacktestEngine.

Tests verify:
  - Trade opens at close of signal candle
  - Stop loss fills correctly
  - Target fills correctly
  - Force exit fills at candle close
  - Conservative fill policy: stop wins over target in same candle
  - Metrics are non-empty for completed backtest
"""
import pytest
import pytz
import pandas as pd
from datetime import datetime, date

from config.settings import StrategyConfig
from src.core.enums import TradingMode, FillPolicy, ExitReason, TradeStatus
from src.engine.backtest_engine import BacktestEngine
from src.strategies.daily_reset_ema_pullback import DailyResetEMAPullbackStrategy

IST = pytz.timezone("Asia/Kolkata")


def _ts(date_str: str, time_str: str) -> datetime:
    return IST.localize(datetime.strptime(f"{date_str} {time_str}", "%Y-%m-%d %H:%M"))


def _cfg(**kwargs) -> StrategyConfig:
    defaults = dict(
        symbol="TEST",
        fast_ema_length=3,
        slow_ema_length=5,
        risk_reward=2.0,
        use_date_filter=True,
        from_date=date(2025, 1, 1),
        to_date=date(2025, 12, 31),
        session_start_hour=9,
        session_start_minute=15,
        wait_minutes_after_open=0,
        force_exit_hour=15,
        force_exit_minute=10,
        mode=TradingMode.BACKTEST,
        quantity=1,
        instrument_token=0,
        max_trades_per_day=5,
        max_daily_loss=999999,
        max_capital_per_trade=9999999,
        # These engine tests use single-clean-candle setups and predate the
        # consecutive-clean-candle pullback gate; keep them on the permissive
        # threshold. The gate itself is covered by test_pullback_clean_candle_gate.py.
        min_clean_candles_before_pullback=1,
    )
    defaults.update(kwargs)
    return StrategyConfig(**defaults)


def _make_scenario_df() -> pd.DataFrame:
    """
    Builds a minimal valid scenario where strategy generates one BUY signal.

    Candle 0: clean above EMA3=100 (lo=103 > ema3=100) → READY
    Candle 1: pullback (lo=95 < ema3=100, lo=95 > ema5=90) → SETUP (ph=107, sl=95)
    Candle 2: close=109 > pullback_high=107 → BUY at 109, SL=95, Target=109+(14*2)=137
    Candle 3+: check exits
    """
    rows = [
        {"timestamp": _ts("2025-01-02", "09:15"), "open": 105, "high": 110, "low": 103, "close": 108, "ema3": 100.0, "ema5": 90.0, "volume": 1000},
        {"timestamp": _ts("2025-01-02", "09:20"), "open": 105, "high": 107, "low": 95,  "close": 96,  "ema3": 100.0, "ema5": 90.0, "volume": 1000},
        {"timestamp": _ts("2025-01-02", "09:25"), "open": 105, "high": 112, "low": 104, "close": 109, "ema3": 102.0, "ema5": 91.0, "volume": 1000},
    ]
    return pd.DataFrame(rows)


class TestBacktestEngine:
    def test_engine_runs_without_error(self):
        df = _make_scenario_df()
        cfg = _cfg()
        # Add more candles so the engine has something to close the trade on
        extra = [
            {"timestamp": _ts("2025-01-02", "09:30"), "open": 109, "high": 111, "low": 108, "close": 110, "ema3": 103.0, "ema5": 92.0, "volume": 1000},
            {"timestamp": _ts("2025-01-02", "09:35"), "open": 110, "high": 112, "low": 109, "close": 111, "ema3": 104.0, "ema5": 93.0, "volume": 1000},
        ]
        df = pd.concat([df, pd.DataFrame(extra)], ignore_index=True)
        strategy = DailyResetEMAPullbackStrategy(cfg)
        engine = BacktestEngine(strategy, cfg)
        result = engine.run(df)
        assert result is not None
        assert result.candles_df is not None

    def test_stop_loss_exit(self):
        """Next candle low ≤ SL → trade closes at SL price."""
        base = _make_scenario_df()
        # entry at candle 2: entry=109, SL=95, target=109+14*2=137
        # candle 3: low=94 ≤ 95 → SL hit
        extra = [
            {"timestamp": _ts("2025-01-02", "09:30"), "open": 108, "high": 110, "low": 94, "close": 95, "ema3": 100.0, "ema5": 90.0, "volume": 1000},
        ]
        df = pd.concat([base, pd.DataFrame(extra)], ignore_index=True)

        cfg = _cfg(fill_policy=FillPolicy.CONSERVATIVE)
        strategy = DailyResetEMAPullbackStrategy(cfg)
        engine = BacktestEngine(strategy, cfg)
        result = engine.run(df)

        assert len(result.trades) == 1
        row = result.trades.iloc[0]
        assert row["exit_reason"] == ExitReason.STOP_LOSS.value
        assert float(row["exit_price"]) == pytest.approx(95.0)
        assert float(row["pnl"]) < 0

    def test_target_hit(self):
        """Next candle high ≥ target → trade closes at target."""
        base = _make_scenario_df()
        # entry=109, SL=95, target=137 (risk=14, rr=2 → target=109+28=137)
        extra = [
            {"timestamp": _ts("2025-01-02", "09:30"), "open": 110, "high": 138, "low": 109, "close": 135, "ema3": 103.0, "ema5": 92.0, "volume": 1000},
        ]
        df = pd.concat([base, pd.DataFrame(extra)], ignore_index=True)

        cfg = _cfg(fill_policy=FillPolicy.CONSERVATIVE)
        strategy = DailyResetEMAPullbackStrategy(cfg)
        engine = BacktestEngine(strategy, cfg)
        result = engine.run(df)

        assert len(result.trades) == 1
        row = result.trades.iloc[0]
        assert row["exit_reason"] == ExitReason.TARGET.value
        assert float(row["exit_price"]) == pytest.approx(137.0)
        assert float(row["pnl"]) > 0

    def test_force_exit_at_1510(self):
        """Trade open past 15:10 → force exit at the open of that candle (time-driven)."""
        base = _make_scenario_df()
        extra = [
            # Safe candles that don't trigger SL/target
            {"timestamp": _ts("2025-01-02", "09:30"), "open": 109, "high": 111, "low": 108, "close": 110, "ema3": 103.0, "ema5": 92.0, "volume": 1000},
            # Force exit candle at 15:10
            {"timestamp": _ts("2025-01-02", "15:10"), "open": 110, "high": 112, "low": 109, "close": 111, "ema3": 104.0, "ema5": 93.0, "volume": 1000},
        ]
        df = pd.concat([base, pd.DataFrame(extra)], ignore_index=True)

        cfg = _cfg()
        strategy = DailyResetEMAPullbackStrategy(cfg)
        engine = BacktestEngine(strategy, cfg)
        result = engine.run(df)

        assert len(result.trades) == 1
        row = result.trades.iloc[0]
        assert row["exit_reason"] == ExitReason.FORCE_EXIT.value

    def test_dual_target_partial_then_force_exit(self):
        """dual_target=True → ONE trade, 2 lots: 1 booked at R/2, 1 force-exited."""
        base = _make_scenario_df()
        # entry=109, SL=95, risk=14, rr=2 → full target=137, half (R/2) target=123
        extra = [
            {"timestamp": _ts("2025-01-02", "09:30"), "open": 110, "high": 124, "low": 120, "close": 122, "ema3": 103.0, "ema5": 92.0, "volume": 1000},
            {"timestamp": _ts("2025-01-02", "15:10"), "open": 124, "high": 126, "low": 123, "close": 125, "ema3": 104.0, "ema5": 93.0, "volume": 1000},
        ]
        df = pd.concat([base, pd.DataFrame(extra)], ignore_index=True)

        cfg = _cfg(dual_target=True)
        result = BacktestEngine(DailyResetEMAPullbackStrategy(cfg), cfg).run(df)

        assert len(result.trades) == 1            # dual target must NOT add trades
        row = result.trades.iloc[0]
        assert int(row["quantity"]) == 2
        assert bool(row["scaled_out"]) is True
        assert float(row["first_target"]) == pytest.approx(123.0)
        assert float(row["partial_exit_price"]) == pytest.approx(123.0)
        assert float(row["partial_pnl"]) == pytest.approx(14.0)     # (123-109)*1
        assert row["exit_reason"] == ExitReason.FORCE_EXIT.value
        assert float(row["final_exit_price"]) == pytest.approx(124.0)  # open of force-exit candle
        assert float(row["pnl"]) == pytest.approx(29.0)             # 14 + (124-109)*1

    def test_dual_target_both_lots_hit_full_target(self):
        """Candle reaching the full target books R/2 lot + full-target lot in one trade."""
        base = _make_scenario_df()
        extra = [
            {"timestamp": _ts("2025-01-02", "09:30"), "open": 110, "high": 138, "low": 109, "close": 135, "ema3": 103.0, "ema5": 92.0, "volume": 1000},
        ]
        df = pd.concat([base, pd.DataFrame(extra)], ignore_index=True)
        cfg = _cfg(dual_target=True)
        result = BacktestEngine(DailyResetEMAPullbackStrategy(cfg), cfg).run(df)

        assert len(result.trades) == 1
        row = result.trades.iloc[0]
        assert row["exit_reason"] == ExitReason.TARGET.value
        assert float(row["pnl"]) == pytest.approx(42.0)             # +14 (R/2) + 28 (R)
        assert float(row["r_multiple"]) == pytest.approx(1.5)

    def test_dual_target_stop_before_partial(self):
        """If stop is hit before R/2, both lots exit at stop — no partial booked."""
        base = _make_scenario_df()
        extra = [
            {"timestamp": _ts("2025-01-02", "09:30"), "open": 108, "high": 110, "low": 94, "close": 95, "ema3": 100.0, "ema5": 90.0, "volume": 1000},
        ]
        df = pd.concat([base, pd.DataFrame(extra)], ignore_index=True)
        cfg = _cfg(dual_target=True, fill_policy=FillPolicy.CONSERVATIVE)
        result = BacktestEngine(DailyResetEMAPullbackStrategy(cfg), cfg).run(df)

        assert len(result.trades) == 1
        row = result.trades.iloc[0]
        assert bool(row["scaled_out"]) is False
        assert row["exit_reason"] == ExitReason.STOP_LOSS.value
        assert float(row["pnl"]) == pytest.approx(-28.0)           # (95-109)*2

    def test_dual_target_off_single_lot(self):
        """dual_target default off → single lot, not scaled out."""
        df = _make_scenario_df()
        extra = [
            {"timestamp": _ts("2025-01-02", "09:30"), "open": 110, "high": 138, "low": 109, "close": 135, "ema3": 103.0, "ema5": 92.0, "volume": 1000},
        ]
        df = pd.concat([df, pd.DataFrame(extra)], ignore_index=True)
        cfg = _cfg()
        result = BacktestEngine(DailyResetEMAPullbackStrategy(cfg), cfg).run(df)
        assert len(result.trades) == 1
        row = result.trades.iloc[0]
        assert int(row["quantity"]) == 1
        assert bool(row["scaled_out"]) is False

    def test_dual_target_breakeven_protects_second_lot(self):
        """After R/2 fills, the remaining lot's stop moves to entry (breakeven)."""
        base = _make_scenario_df()
        # entry=109, SL=95, risk=14, rr=2 → full target=137, R/2 target=123
        extra = [
            # Hits 123 → first lot books, stop moves to entry 109
            {"timestamp": _ts("2025-01-02", "09:30"), "open": 110, "high": 124, "low": 120, "close": 122, "ema3": 103.0, "ema5": 92.0, "volume": 1000},
            # Drops to 108 (< entry 109 but > original SL 95) → remaining lot exits at BE 109
            {"timestamp": _ts("2025-01-02", "09:35"), "open": 120, "high": 121, "low": 108, "close": 109, "ema3": 104.0, "ema5": 93.0, "volume": 1000},
        ]
        df = pd.concat([base, pd.DataFrame(extra)], ignore_index=True)
        cfg = _cfg(dual_target=True, dual_target_breakeven=True)
        result = BacktestEngine(DailyResetEMAPullbackStrategy(cfg), cfg).run(df)

        assert len(result.trades) == 1
        row = result.trades.iloc[0]
        assert bool(row["scaled_out"]) is True
        assert bool(row["breakeven_applied"]) is True
        assert float(row["breakeven_stop"]) == pytest.approx(109.0)
        assert row["exit_reason"] == ExitReason.BREAKEVEN.value
        assert float(row["final_exit_price"]) == pytest.approx(109.0)
        # First lot +14 (123), second lot 0 (exited at entry) → total 14.
        assert float(row["pnl"]) == pytest.approx(14.0)
        # Original stop is retained as the risk basis (not overwritten).
        assert float(row["stop_loss"]) == pytest.approx(95.0)

    def test_dual_target_breakeven_buffer(self):
        """Breakeven buffer lifts the protected stop above entry."""
        base = _make_scenario_df()
        extra = [
            {"timestamp": _ts("2025-01-02", "09:30"), "open": 110, "high": 124, "low": 120, "close": 122, "ema3": 103.0, "ema5": 92.0, "volume": 1000},
            {"timestamp": _ts("2025-01-02", "09:35"), "open": 120, "high": 121, "low": 108, "close": 110, "ema3": 104.0, "ema5": 93.0, "volume": 1000},
        ]
        df = pd.concat([base, pd.DataFrame(extra)], ignore_index=True)
        cfg = _cfg(dual_target=True, dual_target_breakeven=True, breakeven_buffer_points=2.0)
        result = BacktestEngine(DailyResetEMAPullbackStrategy(cfg), cfg).run(df)

        row = result.trades.iloc[0]
        assert float(row["breakeven_stop"]) == pytest.approx(111.0)   # entry 109 + 2
        assert row["exit_reason"] == ExitReason.BREAKEVEN.value
        # First lot +14, second lot +2 (exit 111 vs entry 109) → total 16.
        assert float(row["pnl"]) == pytest.approx(16.0)

    def test_dual_target_breakeven_buffer_r_converts_from_trade_risk(self):
        """R-based breakeven buffer is converted to points from each signal's risk."""
        base = _make_scenario_df()
        extra = [
            {"timestamp": _ts("2025-01-02", "09:30"), "open": 110, "high": 124, "low": 120, "close": 122, "ema3": 103.0, "ema5": 92.0, "volume": 1000},
            {"timestamp": _ts("2025-01-02", "09:35"), "open": 120, "high": 117, "low": 115, "close": 116, "ema3": 104.0, "ema5": 93.0, "volume": 1000},
        ]
        df = pd.concat([base, pd.DataFrame(extra)], ignore_index=True)
        cfg = _cfg(dual_target=True, dual_target_breakeven=True, breakeven_buffer_r=0.5)
        result = BacktestEngine(DailyResetEMAPullbackStrategy(cfg), cfg).run(df)

        row = result.trades.iloc[0]
        assert float(row["breakeven_stop"]) == pytest.approx(116.0)   # entry 109 + 0.5R (7 points)
        assert row["exit_reason"] == ExitReason.BREAKEVEN.value
        assert float(row["pnl"]) == pytest.approx(21.0)               # +14 partial, +7 runner

    def test_dual_target_breakeven_stop_before_partial_is_stop_loss(self):
        """Breakeven on, but stop hit before R/2 → full 2-lot stop loss, BE never engages."""
        base = _make_scenario_df()
        extra = [
            {"timestamp": _ts("2025-01-02", "09:30"), "open": 108, "high": 110, "low": 94, "close": 95, "ema3": 100.0, "ema5": 90.0, "volume": 1000},
        ]
        df = pd.concat([base, pd.DataFrame(extra)], ignore_index=True)
        cfg = _cfg(dual_target=True, dual_target_breakeven=True)
        result = BacktestEngine(DailyResetEMAPullbackStrategy(cfg), cfg).run(df)

        row = result.trades.iloc[0]
        assert bool(row["scaled_out"]) is False
        assert bool(row["breakeven_applied"]) is False
        assert row["exit_reason"] == ExitReason.STOP_LOSS.value
        assert float(row["pnl"]) == pytest.approx(-28.0)        # (95-109)*2

    def test_dual_target_breakeven_off_uses_original_stop(self):
        """Without breakeven, a post-R/2 dip below entry does NOT stop the second lot."""
        base = _make_scenario_df()
        extra = [
            {"timestamp": _ts("2025-01-02", "09:30"), "open": 110, "high": 124, "low": 120, "close": 122, "ema3": 103.0, "ema5": 92.0, "volume": 1000},
            # Dips to 108 (above original SL 95) — second lot survives, then full target
            {"timestamp": _ts("2025-01-02", "09:35"), "open": 120, "high": 121, "low": 108, "close": 118, "ema3": 104.0, "ema5": 93.0, "volume": 1000},
            {"timestamp": _ts("2025-01-02", "09:40"), "open": 118, "high": 138, "low": 117, "close": 137, "ema3": 105.0, "ema5": 94.0, "volume": 1000},
        ]
        df = pd.concat([base, pd.DataFrame(extra)], ignore_index=True)
        cfg = _cfg(dual_target=True, dual_target_breakeven=False)
        result = BacktestEngine(DailyResetEMAPullbackStrategy(cfg), cfg).run(df)

        row = result.trades.iloc[0]
        assert bool(row["breakeven_applied"]) is False
        assert row["exit_reason"] == ExitReason.TARGET.value
        assert float(row["pnl"]) == pytest.approx(42.0)              # +14 (R/2) + 28 (R)

    def test_time_rebracket_reduced_target_hit_abandons_original(self):
        """After the threshold the target drops to entry+buffer; original full target is gone."""
        base = _make_scenario_df()
        # entry 09:25=109, original SL=95, original target=137. buffer 2 → new target 111, new stop 109.
        extra = [
            {"timestamp": _ts("2025-01-02", "09:30"), "open": 110, "high": 120, "low": 110, "close": 115, "ema3": 103.0, "ema5": 92.0, "volume": 1000},
            {"timestamp": _ts("2025-01-02", "09:35"), "open": 115, "high": 118, "low": 112, "close": 116, "ema3": 104.0, "ema5": 93.0, "volume": 1000},
            # 15 min: re-bracket → target 111, stop 109. high 110 < 111, low 110 > 109 → no exit yet.
            {"timestamp": _ts("2025-01-02", "09:40"), "open": 110, "high": 110, "low": 110, "close": 110, "ema3": 105.0, "ema5": 94.0, "volume": 1000},
            # Candle ranges up to 138 (past the OLD 137 target) but exits at the NEW target 111.
            {"timestamp": _ts("2025-01-02", "09:45"), "open": 110, "high": 138, "low": 110, "close": 130, "ema3": 106.0, "ema5": 95.0, "volume": 1000},
        ]
        df = pd.concat([base, pd.DataFrame(extra)], ignore_index=True)
        cfg = _cfg(time_breakeven_enabled=True, time_breakeven_minutes=15, breakeven_buffer_points=2.0)
        result = BacktestEngine(DailyResetEMAPullbackStrategy(cfg), cfg).run(df)

        row = result.trades.iloc[0]
        assert bool(row["time_breakeven_applied"]) is True
        assert float(row["time_breakeven_target"]) == pytest.approx(111.0)
        assert float(row["time_breakeven_stop"]) == pytest.approx(109.0)
        assert row["exit_reason"] == ExitReason.TARGET.value
        # Exits at the reduced target 111 (+2), NOT the abandoned 137 (+28).
        assert float(row["exit_price"]) == pytest.approx(111.0)
        assert float(row["pnl"]) == pytest.approx(2.0)
        # Original target/stop preserved as the return/risk basis.
        assert float(row["target"]) == pytest.approx(137.0)
        assert float(row["stop_loss"]) == pytest.approx(95.0)

    def test_time_rebracket_breakeven_stop_hit(self):
        """After the threshold, a dip to entry exits at break-even (scratch)."""
        base = _make_scenario_df()
        extra = [
            {"timestamp": _ts("2025-01-02", "09:30"), "open": 110, "high": 112, "low": 110, "close": 110, "ema3": 103.0, "ema5": 92.0, "volume": 1000},
            {"timestamp": _ts("2025-01-02", "09:35"), "open": 110, "high": 112, "low": 110, "close": 110, "ema3": 104.0, "ema5": 93.0, "volume": 1000},
            # 15 min: re-bracket → target 111, stop 109. flat at 110 → no exit yet.
            {"timestamp": _ts("2025-01-02", "09:40"), "open": 110, "high": 110, "low": 110, "close": 110, "ema3": 105.0, "ema5": 94.0, "volume": 1000},
            # Dip to 108 (≤ new stop 109) and high 110 (< new target 111) → break-even at 109.
            {"timestamp": _ts("2025-01-02", "09:45"), "open": 110, "high": 110, "low": 108, "close": 109, "ema3": 106.0, "ema5": 95.0, "volume": 1000},
        ]
        df = pd.concat([base, pd.DataFrame(extra)], ignore_index=True)
        cfg = _cfg(time_breakeven_enabled=True, time_breakeven_minutes=15, breakeven_buffer_points=2.0)
        result = BacktestEngine(DailyResetEMAPullbackStrategy(cfg), cfg).run(df)

        row = result.trades.iloc[0]
        assert bool(row["time_breakeven_applied"]) is True
        assert float(row["time_breakeven_stop"]) == pytest.approx(109.0)
        assert row["exit_reason"] == ExitReason.BREAKEVEN.value
        assert float(row["exit_price"]) == pytest.approx(109.0)
        assert float(row["pnl"]) == pytest.approx(0.0)

    def test_time_rebracket_same_candle_conflict_is_conservative(self):
        """A candle touching both new target and new stop → CONSERVATIVE picks break-even."""
        base = _make_scenario_df()
        extra = [
            {"timestamp": _ts("2025-01-02", "09:30"), "open": 110, "high": 112, "low": 110, "close": 110, "ema3": 103.0, "ema5": 92.0, "volume": 1000},
            {"timestamp": _ts("2025-01-02", "09:35"), "open": 110, "high": 112, "low": 110, "close": 110, "ema3": 104.0, "ema5": 93.0, "volume": 1000},
            # 15 min: re-bracket → target 111, stop 109. flat → no exit yet.
            {"timestamp": _ts("2025-01-02", "09:40"), "open": 110, "high": 110, "low": 110, "close": 110, "ema3": 105.0, "ema5": 94.0, "volume": 1000},
            # Touches both 111 (target) and 109 (stop) → CONSERVATIVE → break-even at 109.
            {"timestamp": _ts("2025-01-02", "09:45"), "open": 110, "high": 113, "low": 107, "close": 110, "ema3": 106.0, "ema5": 95.0, "volume": 1000},
        ]
        df = pd.concat([base, pd.DataFrame(extra)], ignore_index=True)
        cfg = _cfg(time_breakeven_enabled=True, time_breakeven_minutes=15, breakeven_buffer_points=2.0, fill_policy=FillPolicy.CONSERVATIVE)
        result = BacktestEngine(DailyResetEMAPullbackStrategy(cfg), cfg).run(df)

        row = result.trades.iloc[0]
        assert row["exit_reason"] == ExitReason.BREAKEVEN.value
        assert float(row["exit_price"]) == pytest.approx(109.0)
        assert float(row["pnl"]) == pytest.approx(0.0)

    def test_time_breakeven_not_applied_when_target_hits_first(self):
        """Target reached before the threshold → no time-based shift."""
        base = _make_scenario_df()
        extra = [
            {"timestamp": _ts("2025-01-02", "09:30"), "open": 110, "high": 138, "low": 109, "close": 135, "ema3": 103.0, "ema5": 92.0, "volume": 1000},
        ]
        df = pd.concat([base, pd.DataFrame(extra)], ignore_index=True)
        cfg = _cfg(time_breakeven_enabled=True, time_breakeven_minutes=15)
        result = BacktestEngine(DailyResetEMAPullbackStrategy(cfg), cfg).run(df)

        row = result.trades.iloc[0]
        assert bool(row["time_breakeven_applied"]) is False
        assert row["exit_reason"] == ExitReason.TARGET.value

    def test_time_breakeven_skipped_after_t1_booked(self):
        """Dual-target trade that booked T1 is left to the dual-target breakeven."""
        base = _make_scenario_df()
        # R/2 target = (109 + 137) / 2 = 123.
        extra = [
            # T1 books at 123 → scale_out_done.
            {"timestamp": _ts("2025-01-02", "09:30"), "open": 110, "high": 124, "low": 120, "close": 122, "ema3": 103.0, "ema5": 92.0, "volume": 1000},
            {"timestamp": _ts("2025-01-02", "09:35"), "open": 120, "high": 121, "low": 110, "close": 115, "ema3": 104.0, "ema5": 93.0, "volume": 1000},
            # 15 min out, but T1 already booked → time-based shift must not engage; full target hit.
            {"timestamp": _ts("2025-01-02", "09:40"), "open": 115, "high": 138, "low": 114, "close": 137, "ema3": 105.0, "ema5": 94.0, "volume": 1000},
        ]
        df = pd.concat([base, pd.DataFrame(extra)], ignore_index=True)
        cfg = _cfg(dual_target=True, time_breakeven_enabled=True, time_breakeven_minutes=15)
        result = BacktestEngine(DailyResetEMAPullbackStrategy(cfg), cfg).run(df)

        row = result.trades.iloc[0]
        assert bool(row["scaled_out"]) is True
        assert bool(row["time_breakeven_applied"]) is False
        assert row["exit_reason"] == ExitReason.TARGET.value
        assert float(row["pnl"]) == pytest.approx(42.0)        # +14 (R/2) + 28 (R)

    def test_dual_target_configurable_t1_level(self):
        """dual_target_t1_r moves where the first lot books (default RR/2)."""
        base = _make_scenario_df()
        # entry=109, SL=95, risk=14, rr=2 → full target=137. t1_r=1.5 → T1 = 109 + 1.5*14 = 130.
        extra = [
            {"timestamp": _ts("2025-01-02", "09:30"), "open": 110, "high": 131, "low": 120, "close": 128, "ema3": 103.0, "ema5": 92.0, "volume": 1000},
            {"timestamp": _ts("2025-01-02", "09:35"), "open": 128, "high": 138, "low": 127, "close": 136, "ema3": 104.0, "ema5": 93.0, "volume": 1000},
        ]
        df = pd.concat([base, pd.DataFrame(extra)], ignore_index=True)
        cfg = _cfg(dual_target=True, dual_target_t1_r=1.5)
        result = BacktestEngine(DailyResetEMAPullbackStrategy(cfg), cfg).run(df)

        row = result.trades.iloc[0]
        assert float(row["first_target"]) == pytest.approx(130.0)
        assert bool(row["scaled_out"]) is True
        assert row["exit_reason"] == ExitReason.TARGET.value
        # T1 lot +21 (130) + runner +28 (137) = 49.
        assert float(row["pnl"]) == pytest.approx(49.0)

    def test_breakeven_buffer_capped_at_configured_t1(self):
        """Break-even buffer is capped at the (configurable) T1 level, not RR/2."""
        base = _make_scenario_df()
        # t1_r=1.5 → T1=130. buffer_r=5.0 is capped at t1_r=1.5 → BE stop = 109 + 1.5*14 = 130.
        extra = [
            {"timestamp": _ts("2025-01-02", "09:30"), "open": 110, "high": 131, "low": 120, "close": 128, "ema3": 103.0, "ema5": 92.0, "volume": 1000},
            {"timestamp": _ts("2025-01-02", "09:35"), "open": 128, "high": 129, "low": 129, "close": 129, "ema3": 104.0, "ema5": 93.0, "volume": 1000},
        ]
        df = pd.concat([base, pd.DataFrame(extra)], ignore_index=True)
        cfg = _cfg(dual_target=True, dual_target_breakeven=True, dual_target_t1_r=1.5, breakeven_buffer_r=5.0)
        result = BacktestEngine(DailyResetEMAPullbackStrategy(cfg), cfg).run(df)

        row = result.trades.iloc[0]
        assert float(row["first_target"]) == pytest.approx(130.0)
        # Buffer (5.0 R) clamps to T1 (1.5 R) → BE stop at 130, not entry+5R.
        assert float(row["breakeven_stop"]) == pytest.approx(130.0)
        assert row["exit_reason"] == ExitReason.BREAKEVEN.value
        # T1 lot +21 (130) + runner +21 (BE 130) = 42.
        assert float(row["pnl"]) == pytest.approx(42.0)

    def test_conservative_fill_policy_stop_wins(self):
        """When both SL and target in same candle, CONSERVATIVE = stop first."""
        base = _make_scenario_df()
        # entry=109, SL=95, target=137
        # next candle: low=94 ≤ SL AND high=140 ≥ target → both triggered
        extra = [
            {"timestamp": _ts("2025-01-02", "09:30"), "open": 109, "high": 140, "low": 94, "close": 110, "ema3": 103.0, "ema5": 92.0, "volume": 1000},
        ]
        df = pd.concat([base, pd.DataFrame(extra)], ignore_index=True)

        cfg = _cfg(fill_policy=FillPolicy.CONSERVATIVE)
        strategy = DailyResetEMAPullbackStrategy(cfg)
        engine = BacktestEngine(strategy, cfg)
        result = engine.run(df)

        assert len(result.trades) == 1
        row = result.trades.iloc[0]
        assert row["exit_reason"] == ExitReason.STOP_LOSS.value

    def test_optimistic_fill_policy_target_wins(self):
        """OPTIMISTIC fill: target wins when both SL and target in same candle."""
        base = _make_scenario_df()
        extra = [
            {"timestamp": _ts("2025-01-02", "09:30"), "open": 109, "high": 140, "low": 94, "close": 110, "ema3": 103.0, "ema5": 92.0, "volume": 1000},
        ]
        df = pd.concat([base, pd.DataFrame(extra)], ignore_index=True)

        cfg = _cfg(fill_policy=FillPolicy.OPTIMISTIC)
        strategy = DailyResetEMAPullbackStrategy(cfg)
        engine = BacktestEngine(strategy, cfg)
        result = engine.run(df)

        assert len(result.trades) == 1
        row = result.trades.iloc[0]
        assert row["exit_reason"] == ExitReason.TARGET.value

    def test_metrics_calculated_for_closed_trade(self):
        base = _make_scenario_df()
        extra = [
            {"timestamp": _ts("2025-01-02", "09:30"), "open": 110, "high": 138, "low": 109, "close": 135, "ema3": 103.0, "ema5": 92.0, "volume": 1000},
        ]
        df = pd.concat([base, pd.DataFrame(extra)], ignore_index=True)

        cfg = _cfg()
        strategy = DailyResetEMAPullbackStrategy(cfg)
        engine = BacktestEngine(strategy, cfg)
        result = engine.run(df)

        m = result.metrics
        assert m["total_trades"] == 1
        assert m["winning_trades"] == 1
        assert m["win_rate"] == pytest.approx(100.0)
        assert m["total_pnl"] > 0
