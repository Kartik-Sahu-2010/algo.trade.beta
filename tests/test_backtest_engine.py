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
        """Trade open past 15:10 → force exit at close of that candle."""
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
