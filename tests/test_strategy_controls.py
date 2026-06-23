from __future__ import annotations

import pytest

from src.ui.backtest.strategy_controls import BREAKEVEN_BUFFER_STEP_R, breakeven_buffer_max_r


def test_breakeven_buffer_max_tracks_half_rr() -> None:
    assert breakeven_buffer_max_r(3.0) == pytest.approx(1.5)
    assert breakeven_buffer_max_r(4.0) == pytest.approx(2.0)


def test_breakeven_buffer_step_is_five_hundredths_r() -> None:
    assert BREAKEVEN_BUFFER_STEP_R == pytest.approx(0.05)