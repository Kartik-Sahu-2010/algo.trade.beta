from __future__ import annotations

import pytest

from src.ui.backtest.strategy_controls import BREAKEVEN_BUFFER_STEP_R, breakeven_buffer_max_r


def test_breakeven_buffer_max_tracks_t1() -> None:
    # Buffer is capped at the first-target (T1) R multiple it is given.
    assert breakeven_buffer_max_r(1.5) == pytest.approx(1.5)
    assert breakeven_buffer_max_r(2.0) == pytest.approx(2.0)
    assert breakeven_buffer_max_r(0.0) == pytest.approx(0.0)


def test_breakeven_buffer_step_is_five_hundredths_r() -> None:
    assert BREAKEVEN_BUFFER_STEP_R == pytest.approx(0.05)