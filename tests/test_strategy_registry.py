from __future__ import annotations

import pytest

from src.strategies.registry import (
    DEFAULT_STRATEGY_KEY,
    discover_strategy_candidates,
    register_discovered_strategy,
    strategy_keys,
    unregister_strategy,
)


def test_discovery_marks_registered_strategies() -> None:
    candidates = {candidate.key: candidate for candidate in discover_strategy_candidates(reload_modules=True)}

    assert candidates["daily_reset_ema_pullback"].registered_key == "daily_reset_ema_pullback"
    assert candidates["daily_reset_ema_pullback_close_exit"].registered_key == "daily_reset_ema_pullback_close_exit"


def test_runtime_unregister_and_register_discovered_strategy() -> None:
    key = "daily_reset_ema_pullback_close_exit"
    restored = False
    try:
        unregister_strategy(key)
        assert key not in strategy_keys()

        candidates = {candidate.key: candidate for candidate in discover_strategy_candidates(reload_modules=False)}
        assert candidates[key].registered_key is None

        definition = register_discovered_strategy(key)
        restored = True
        assert definition.key == key
        assert key in strategy_keys()
    finally:
        if not restored and key not in strategy_keys():
            register_discovered_strategy(key)


def test_default_strategy_cannot_be_unregistered_from_ui_path() -> None:
    with pytest.raises(ValueError, match="default strategy"):
        unregister_strategy(DEFAULT_STRATEGY_KEY)