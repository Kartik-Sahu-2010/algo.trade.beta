"""
Unit tests for DailyResetEMAPullbackStrategy state machine.

Tests verify:
  - No entry before wait window
  - No entry if EMA20 ≤ EMA50
  - No entry if candle touches EMA50
  - State transitions: IDLE → READY → SETUP → SIGNAL
  - Entry on same pullback candle is NOT allowed (bar_index guard)
  - Setup resets on new day
  - Stop loss equals setup_low
  - Target equals entry + risk * RR
"""
import pytest
import pandas as pd
import pytz
from datetime import datetime, timedelta, date

from config.settings import StrategyConfig
from src.core.enums import TradingMode, SignalType, StrategyState
from src.strategies.daily_reset_ema_pullback import DailyResetEMAPullbackStrategy

IST = pytz.timezone("Asia/Kolkata")


def _ts(date_str: str, time_str: str) -> datetime:
    dt = datetime.strptime(f"{date_str} {time_str}", "%Y-%m-%d %H:%M")
    return IST.localize(dt)


def _make_cfg(**kwargs) -> StrategyConfig:
    defaults = dict(
        symbol="TEST",
        fast_ema_length=3,
        slow_ema_length=5,
        risk_reward=4.0,
        use_date_filter=True,
        from_date=date(2025, 1, 1),
        to_date=date(2025, 12, 31),
        session_start_hour=9,
        session_start_minute=15,
        wait_minutes_after_open=0,  # no wait for simplicity
        force_exit_hour=15,
        force_exit_minute=10,
        mode=TradingMode.BACKTEST,
        quantity=1,
        instrument_token=0,
        # These mechanics tests use single-clean-candle setups and predate the
        # consecutive-clean-candle pullback gate; keep them on the permissive
        # threshold. The gate itself is covered by test_pullback_clean_candle_gate.py.
        min_clean_candles_before_pullback=1,
    )
    defaults.update(kwargs)
    return StrategyConfig(**defaults)


def _make_df(rows: list) -> pd.DataFrame:
    """
    rows: list of dicts with keys:
      timestamp, open, high, low, close, ema3, ema5
    """
    return pd.DataFrame(rows)


class TestStrategyStateTransitions:
    def test_idle_to_ready_on_clean_candle(self):
        cfg = _make_cfg()
        strat = DailyResetEMAPullbackStrategy(cfg)

        df = _make_df([
            {
                "timestamp": _ts("2025-01-02", "09:15"),
                "open": 105, "high": 110, "low": 103, "close": 108,
                "ema3": 100.0, "ema5": 90.0,  # uptrend, lo(103) > ema3(100) → clean
                "volume": 1000,
            }
        ])

        signal = strat.on_candle(df, 0, 0)
        assert signal is None  # no entry yet — just moved to READY
        assert strat.state == StrategyState.READY_FOR_PULLBACK

    def test_ready_to_setup_on_valid_pullback(self):
        cfg = _make_cfg()
        strat = DailyResetEMAPullbackStrategy(cfg)

        df = _make_df([
            # Candle 0: clean above EMA20 → READY
            {
                "timestamp": _ts("2025-01-02", "09:15"),
                "open": 105, "high": 110, "low": 103, "close": 108,
                "ema3": 100.0, "ema5": 90.0,
                "volume": 1000,
            },
            # Candle 1: pullback (low < ema3 AND low > ema5) → SETUP
            {
                "timestamp": _ts("2025-01-02", "09:20"),
                "open": 105, "high": 107, "low": 95, "close": 106,
                "ema3": 100.0, "ema5": 90.0,
                "volume": 1000,
            },
        ])

        strat.on_candle(df, 0, 0)
        assert strat.state == StrategyState.READY_FOR_PULLBACK

        strat.on_candle(df, 1, 0)
        assert strat.state == StrategyState.SETUP_ACTIVE

    def test_entry_when_close_breaks_pullback_high(self):
        cfg = _make_cfg()
        strat = DailyResetEMAPullbackStrategy(cfg)

        df = _make_df([
            # Candle 0: clean → READY
            {"timestamp": _ts("2025-01-02", "09:15"), "open": 105, "high": 110, "low": 103, "close": 108, "ema3": 100.0, "ema5": 90.0, "volume": 1000},
            # Candle 1: pullback → SETUP (pullback_high = 107)
            {"timestamp": _ts("2025-01-02", "09:20"), "open": 105, "high": 107, "low": 95, "close": 96, "ema3": 100.0, "ema5": 90.0, "volume": 1000},
            # Candle 2: close > pullback_high(107) → BUY signal
            {"timestamp": _ts("2025-01-02", "09:25"), "open": 105, "high": 112, "low": 104, "close": 109, "ema3": 102.0, "ema5": 91.0, "volume": 1000},
        ])

        strat.on_candle(df, 0, 0)
        strat.on_candle(df, 1, 0)
        signal = strat.on_candle(df, 2, 0)

        assert signal is not None
        assert signal.signal_type == SignalType.ENTRY
        assert signal.entry_price == pytest.approx(109.0)
        assert signal.stop_loss == pytest.approx(95.0)  # setup_low = pullback low

    def test_no_entry_on_same_pullback_candle(self):
        """Entry must not happen on the same bar as the pullback."""
        cfg = _make_cfg()
        strat = DailyResetEMAPullbackStrategy(cfg)

        # A candle that is BOTH a valid pullback AND close > pullback_high
        # This should NOT trigger an entry because bar_index == pullback_bar_index
        df = _make_df([
            # Candle 0: clean → READY
            {"timestamp": _ts("2025-01-02", "09:15"), "open": 105, "high": 110, "low": 103, "close": 108, "ema3": 100.0, "ema5": 90.0, "volume": 1000},
            # Candle 1: pullback (high=120 > pullback_high=N/A, close=115 > ema3), but this is the setup bar
            # Actually this won't happen in practice because close > pullback_high check uses
            # the stored pullback_high which is only set WHEN we enter SETUP state on that bar.
            # The bar_index guard prevents entry on the same bar.
            {"timestamp": _ts("2025-01-02", "09:20"), "open": 95, "high": 115, "low": 95, "close": 110, "ema3": 100.0, "ema5": 90.0, "volume": 1000},
        ])

        strat.on_candle(df, 0, 0)
        # On candle 1: enters SETUP with pullback_bar_index=1, then checks entry: bar_index(1) > pullback_bar_index(1) is False
        signal = strat.on_candle(df, 1, 0)
        assert signal is None, "Must NOT enter on the same candle as pullback setup"

    def test_no_entry_if_trend_invalid(self):
        cfg = _make_cfg()
        strat = DailyResetEMAPullbackStrategy(cfg)

        df = _make_df([
            # EMA3 < EMA5 → downtrend → should stay IDLE
            {"timestamp": _ts("2025-01-02", "09:15"), "open": 105, "high": 110, "low": 103, "close": 108, "ema3": 85.0, "ema5": 90.0, "volume": 1000},
            {"timestamp": _ts("2025-01-02", "09:20"), "open": 105, "high": 112, "low": 104, "close": 109, "ema3": 87.0, "ema5": 90.0, "volume": 1000},
        ])

        s1 = strat.on_candle(df, 0, 0)
        s2 = strat.on_candle(df, 1, 0)
        assert s1 is None
        assert s2 is None
        assert strat.state == StrategyState.IDLE

    def test_reset_on_new_day(self):
        cfg = _make_cfg()
        strat = DailyResetEMAPullbackStrategy(cfg)

        df = _make_df([
            # Day 1: reach SETUP_ACTIVE
            {"timestamp": _ts("2025-01-02", "09:15"), "open": 105, "high": 110, "low": 103, "close": 108, "ema3": 100.0, "ema5": 90.0, "volume": 1000},
            {"timestamp": _ts("2025-01-02", "09:20"), "open": 105, "high": 107, "low": 95, "close": 96, "ema3": 100.0, "ema5": 90.0, "volume": 1000},
            # Day 2: first candle should reset state
            {"timestamp": _ts("2025-01-03", "09:15"), "open": 105, "high": 110, "low": 103, "close": 108, "ema3": 100.0, "ema5": 90.0, "volume": 1000},
        ])

        strat.on_candle(df, 0, 0)
        strat.on_candle(df, 1, 0)
        assert strat.state == StrategyState.SETUP_ACTIVE

        strat.on_candle(df, 2, 0)
        # After new day, state resets then checks clean_above_20
        assert strat.state in (StrategyState.IDLE, StrategyState.READY_FOR_PULLBACK)

    def test_reset_when_touches_ema50(self):
        cfg = _make_cfg()
        strat = DailyResetEMAPullbackStrategy(cfg)

        df = _make_df([
            {"timestamp": _ts("2025-01-02", "09:15"), "open": 105, "high": 110, "low": 103, "close": 108, "ema3": 100.0, "ema5": 90.0, "volume": 1000},
            {"timestamp": _ts("2025-01-02", "09:20"), "open": 105, "high": 107, "low": 95, "close": 96, "ema3": 100.0, "ema5": 90.0, "volume": 1000},
            # Touches EMA50 (low <= ema5=90) → reset
            {"timestamp": _ts("2025-01-02", "09:25"), "open": 91, "high": 95, "low": 89, "close": 92, "ema3": 99.0, "ema5": 90.0, "volume": 1000},
        ])

        strat.on_candle(df, 0, 0)
        strat.on_candle(df, 1, 0)
        assert strat.state == StrategyState.SETUP_ACTIVE
        strat.on_candle(df, 2, 0)
        assert strat.state == StrategyState.IDLE

    def test_stop_loss_equals_setup_low(self):
        cfg = _make_cfg(risk_reward=3.0)
        strat = DailyResetEMAPullbackStrategy(cfg)

        pullback_low = 94.0
        df = _make_df([
            {"timestamp": _ts("2025-01-02", "09:15"), "open": 105, "high": 110, "low": 103, "close": 108, "ema3": 100.0, "ema5": 90.0, "volume": 1000},
            {"timestamp": _ts("2025-01-02", "09:20"), "open": 105, "high": 107, "low": pullback_low, "close": 96, "ema3": 100.0, "ema5": 90.0, "volume": 1000},
            {"timestamp": _ts("2025-01-02", "09:25"), "open": 105, "high": 112, "low": 104, "close": 109, "ema3": 102.0, "ema5": 91.0, "volume": 1000},
        ])

        strat.on_candle(df, 0, 0)
        strat.on_candle(df, 1, 0)
        signal = strat.on_candle(df, 2, 0)

        assert signal is not None
        assert signal.stop_loss == pytest.approx(pullback_low)

    def test_target_equals_entry_plus_risk_times_rr(self):
        cfg = _make_cfg(risk_reward=4.0)
        strat = DailyResetEMAPullbackStrategy(cfg)

        df = _make_df([
            {"timestamp": _ts("2025-01-02", "09:15"), "open": 105, "high": 110, "low": 103, "close": 108, "ema3": 100.0, "ema5": 90.0, "volume": 1000},
            {"timestamp": _ts("2025-01-02", "09:20"), "open": 105, "high": 107, "low": 95, "close": 96, "ema3": 100.0, "ema5": 90.0, "volume": 1000},
            {"timestamp": _ts("2025-01-02", "09:25"), "open": 105, "high": 112, "low": 104, "close": 109, "ema3": 102.0, "ema5": 91.0, "volume": 1000},
        ])

        strat.on_candle(df, 0, 0)
        strat.on_candle(df, 1, 0)
        signal = strat.on_candle(df, 2, 0)

        assert signal is not None
        risk = signal.entry_price - signal.stop_loss
        expected_target = signal.entry_price + risk * 4.0
        assert signal.target == pytest.approx(expected_target, rel=1e-6)

    def test_no_entry_before_wait_window(self):
        """wait_minutes_after_open=50 → no trades before 10:05."""
        cfg = _make_cfg(wait_minutes_after_open=50)
        strat = DailyResetEMAPullbackStrategy(cfg)

        df = _make_df([
            # 09:30 — before 10:05 wait window
            {"timestamp": _ts("2025-01-02", "09:30"), "open": 105, "high": 110, "low": 103, "close": 108, "ema3": 100.0, "ema5": 90.0, "volume": 1000},
        ])

        signal = strat.on_candle(df, 0, 0)
        assert signal is None
        assert strat.state == StrategyState.IDLE

    def test_no_entry_with_open_position(self):
        cfg = _make_cfg()
        strat = DailyResetEMAPullbackStrategy(cfg)

        df = _make_df([
            {"timestamp": _ts("2025-01-02", "09:15"), "open": 105, "high": 110, "low": 103, "close": 108, "ema3": 100.0, "ema5": 90.0, "volume": 1000},
            {"timestamp": _ts("2025-01-02", "09:20"), "open": 105, "high": 107, "low": 95, "close": 96, "ema3": 100.0, "ema5": 90.0, "volume": 1000},
            {"timestamp": _ts("2025-01-02", "09:25"), "open": 105, "high": 112, "low": 104, "close": 109, "ema3": 102.0, "ema5": 91.0, "volume": 1000},
        ])

        strat.on_candle(df, 0, 0)
        strat.on_candle(df, 1, 0)
        # position_size=1 → open trade exists → no entry
        signal = strat.on_candle(df, 2, 1)
        assert signal is None


class TestMaxStopLossCap:
    """entry=109, setup_low=95 → natural risk = 14 points, RR=4 → target = 165."""

    def _signal(self, **cfg_kwargs):
        cfg = _make_cfg(**cfg_kwargs)
        strat = DailyResetEMAPullbackStrategy(cfg)
        df = _make_df([
            {"timestamp": _ts("2025-01-02", "09:15"), "open": 105, "high": 110, "low": 103, "close": 108, "ema3": 100.0, "ema5": 90.0, "volume": 1000},
            {"timestamp": _ts("2025-01-02", "09:20"), "open": 105, "high": 107, "low": 95, "close": 96, "ema3": 100.0, "ema5": 90.0, "volume": 1000},
            {"timestamp": _ts("2025-01-02", "09:25"), "open": 105, "high": 112, "low": 104, "close": 109, "ema3": 102.0, "ema5": 91.0, "volume": 1000},
        ])
        strat.on_candle(df, 0, 0)
        strat.on_candle(df, 1, 0)
        return strat.on_candle(df, 2, 0)

    def test_cap_tightens_stop_but_keeps_target(self):
        signal = self._signal(risk_reward=4.0, max_stop_loss_points=10.5)
        assert signal is not None
        # Stop pulled up to entry - cap; target unchanged at entry + natural_risk * RR.
        assert signal.stop_loss == pytest.approx(98.5)  # 109 - 10.5
        assert signal.target == pytest.approx(165.0)    # 109 + 14 * 4
        assert signal.metadata["risk"] == pytest.approx(10.5)
        assert signal.metadata["natural_risk"] == pytest.approx(14.0)
        assert signal.metadata["stop_loss_capped"] is True
        # Realised reward:risk is now better than the configured RR.
        assert (signal.target - signal.entry_price) / (signal.entry_price - signal.stop_loss) > 4.0

    def test_cap_disabled_when_zero(self):
        signal = self._signal(risk_reward=4.0, max_stop_loss_points=0.0)
        assert signal is not None
        assert signal.stop_loss == pytest.approx(95.0)
        assert signal.target == pytest.approx(165.0)
        assert signal.metadata["stop_loss_capped"] is False

    def test_cap_not_triggered_when_risk_below_cap(self):
        signal = self._signal(risk_reward=4.0, max_stop_loss_points=20.0)
        assert signal is not None
        assert signal.stop_loss == pytest.approx(95.0)  # natural risk 14 < cap 20
        assert signal.target == pytest.approx(165.0)
        assert signal.metadata["stop_loss_capped"] is False
