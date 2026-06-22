"""
Tests for the consecutive-clean-candle gate before a pullback is accepted.

Rule: a dip only counts as a valid pullback (READY_FOR_PULLBACK → SETUP_ACTIVE)
when it was preceded by at least `min_clean_candles_before_pullback` consecutive
candles fully above the fast EMA (low > fast EMA). The count resets when a candle
is not fully above the fast EMA, the trend turns invalid, or a new day begins.

The strategy is driven directly with precomputed ema columns (fast=ema3, slow=ema5)
so EMA values are deterministic and independent of the daily-reset recompute.
"""
import pytz
import pandas as pd
from datetime import datetime, date

from config.settings import StrategyConfig
from src.core.enums import TradingMode, Side, StrategyState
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
    )
    defaults.update(kwargs)
    return StrategyConfig(**defaults)


def _clean(t):
    """Candle fully above fast EMA (low 103 > ema3 100), uptrend."""
    return {"timestamp": t, "open": 105, "high": 110, "low": 103, "close": 108,
            "ema3": 100.0, "ema5": 90.0, "volume": 1000}


def _pullback(t, high=107, low=95):
    """Dip below fast EMA but above slow EMA (95 < 100, 95 > 90)."""
    return {"timestamp": t, "open": 105, "high": high, "low": low, "close": 96,
            "ema3": 100.0, "ema5": 90.0, "volume": 1000}


def _run(strat, rows):
    df = pd.DataFrame(rows)
    last = None
    for i in range(len(df)):
        last = strat.on_candle(df, i, 0)
    return df, last


def _at(strat, rows, upto):
    df = pd.DataFrame(rows)
    sig = None
    for i in range(upto + 1):
        sig = strat.on_candle(df, i, 0)
    return sig


class TestCleanCandleGate:
    def test_two_clean_then_pullback_arms_setup(self):
        strat = DailyResetEMAPullbackStrategy(_cfg())  # default threshold = 2
        rows = [
            _clean(_ts("2025-01-02", "09:15")),
            _clean(_ts("2025-01-02", "09:16")),
            _pullback(_ts("2025-01-02", "09:17")),
        ]
        _run(strat, rows)
        assert strat.state == StrategyState.SETUP_ACTIVE

    def test_one_clean_then_pullback_does_not_arm_setup(self):
        strat = DailyResetEMAPullbackStrategy(_cfg())
        rows = [
            _clean(_ts("2025-01-02", "09:15")),
            _pullback(_ts("2025-01-02", "09:16")),
        ]
        _run(strat, rows)
        assert strat.state == StrategyState.READY_FOR_PULLBACK

    def test_premature_pullback_resets_count(self):
        strat = DailyResetEMAPullbackStrategy(_cfg())
        rows = [
            _clean(_ts("2025-01-02", "09:15")),       # count 1, READY
            _pullback(_ts("2025-01-02", "09:16")),    # count 1 < 2 → no setup, resets to 0
            _clean(_ts("2025-01-02", "09:17")),       # count 1
            _clean(_ts("2025-01-02", "09:18")),       # count 2
            _pullback(_ts("2025-01-02", "09:19")),    # count 2 → SETUP
        ]
        # after the first (premature) pullback it must still be READY, not SETUP
        s = DailyResetEMAPullbackStrategy(_cfg())
        assert _at(s, rows, 1) is None
        assert s.state == StrategyState.READY_FOR_PULLBACK
        # after the second pullback (preceded by two cleans) it must be SETUP
        _run(strat, rows)
        assert strat.state == StrategyState.SETUP_ACTIVE

    def test_touch_slow_ema_resets_count(self):
        strat = DailyResetEMAPullbackStrategy(_cfg())
        rows = [
            _clean(_ts("2025-01-02", "09:15")),                  # count 1
            _clean(_ts("2025-01-02", "09:16")),                  # count 2
            # touches slow EMA (low 89 <= ema5 90) → reset to IDLE, count 0
            {"timestamp": _ts("2025-01-02", "09:17"), "open": 91, "high": 95,
             "low": 89, "close": 92, "ema3": 100.0, "ema5": 90.0, "volume": 1000},
            _clean(_ts("2025-01-02", "09:18")),                  # count 1
            _pullback(_ts("2025-01-02", "09:19")),               # count 1 < 2 → no setup
        ]
        _run(strat, rows)
        assert strat.state == StrategyState.READY_FOR_PULLBACK

    def test_new_day_resets_count(self):
        strat = DailyResetEMAPullbackStrategy(_cfg())
        rows = [
            _clean(_ts("2025-01-02", "09:15")),       # day1 count 1
            _clean(_ts("2025-01-02", "09:16")),       # day1 count 2
            _clean(_ts("2025-01-03", "09:15")),       # new day → count reset to 1
            _pullback(_ts("2025-01-03", "09:16")),    # count 1 < 2 → no setup
        ]
        _run(strat, rows)
        assert strat.state == StrategyState.READY_FOR_PULLBACK

    def test_threshold_is_configurable(self):
        # threshold 3: two cleans then pullback is NOT enough
        rows_two = [
            _clean(_ts("2025-01-02", "09:15")),
            _clean(_ts("2025-01-02", "09:16")),
            _pullback(_ts("2025-01-02", "09:17")),
        ]
        s2 = DailyResetEMAPullbackStrategy(_cfg(min_clean_candles_before_pullback=3))
        _run(s2, rows_two)
        assert s2.state == StrategyState.READY_FOR_PULLBACK

        # three cleans then pullback IS enough
        rows_three = [
            _clean(_ts("2025-01-02", "09:15")),
            _clean(_ts("2025-01-02", "09:16")),
            _clean(_ts("2025-01-02", "09:17")),
            _pullback(_ts("2025-01-02", "09:18")),
        ]
        s3 = DailyResetEMAPullbackStrategy(_cfg(min_clean_candles_before_pullback=3))
        _run(s3, rows_three)
        assert s3.state == StrategyState.SETUP_ACTIVE

    def test_full_entry_after_two_cleans(self):
        strat = DailyResetEMAPullbackStrategy(_cfg())
        rows = [
            _clean(_ts("2025-01-02", "09:15")),
            _clean(_ts("2025-01-02", "09:16")),
            _pullback(_ts("2025-01-02", "09:17"), high=107, low=95),  # SETUP: ph=107, sl=95
            # breakout: close 109 > pullback_high 107, low above slow EMA
            {"timestamp": _ts("2025-01-02", "09:18"), "open": 105, "high": 112,
             "low": 104, "close": 109, "ema3": 102.0, "ema5": 91.0, "volume": 1000},
        ]
        _, sig = _run(strat, rows)
        assert sig is not None
        assert sig.side == Side.BUY
        assert sig.entry_price == 109
        assert sig.stop_loss == 95          # setup_low
        assert sig.target == 109 + (109 - 95) * 2.0
