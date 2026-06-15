from __future__ import annotations

import pytest

from src.data import persistence as _db
from src.strategies import registry as strategy_registry
from src.ui import strategy_registry_sync as sync

CLOSE_EXIT_KEY = "daily_reset_ema_pullback_close_exit"


@pytest.fixture
def isolated_db(tmp_path, monkeypatch):
    monkeypatch.setattr(_db, "_DB_PATH", tmp_path / "test_settings.db")
    _db.init_db()
    yield


@pytest.fixture
def restore_registry():
    """Keep the process-wide registry at its default built-ins after each test."""
    yield
    if CLOSE_EXIT_KEY not in strategy_registry.strategy_keys():
        strategy_registry.register_discovered_strategy(CLOSE_EXIT_KEY)


def test_record_register_then_unregister_round_trips_in_db(isolated_db):
    sync.record_register("foo")
    assert "foo" in sync.load_registry_state()["registered"]

    sync.record_unregister("foo")
    state = sync.load_registry_state()
    assert "foo" in state["unregistered"]
    assert "foo" not in state["registered"]


def test_unregister_is_persisted_and_replayed_on_restart(isolated_db, restore_registry):
    # Built-in close-exit strategy is registered by default at import.
    assert CLOSE_EXIT_KEY in strategy_registry.strategy_keys()

    # User unregisters it in the Strategy Manager -> recorded to SQLite.
    strategy_registry.unregister_strategy(CLOSE_EXIT_KEY)
    sync.record_unregister(CLOSE_EXIT_KEY)
    assert CLOSE_EXIT_KEY in sync.load_registry_state()["unregistered"]

    # Simulate a fresh process: registry re-registers its built-ins at import.
    strategy_registry.register_discovered_strategy(CLOSE_EXIT_KEY)
    assert CLOSE_EXIT_KEY in strategy_registry.strategy_keys()

    # Startup replay removes it again so it does not reappear.
    sync.apply_persisted_registry_state()
    assert CLOSE_EXIT_KEY not in strategy_registry.strategy_keys()


def test_apply_skips_strategy_missing_from_disk(isolated_db, restore_registry):
    sync.record_register("strategy_that_does_not_exist")

    # Must not raise even though the strategy file is absent.
    sync.apply_persisted_registry_state()

    assert "strategy_that_does_not_exist" not in strategy_registry.strategy_keys()


def test_apply_never_unregisters_default_strategy(isolated_db, restore_registry):
    sync.record_unregister(strategy_registry.DEFAULT_STRATEGY_KEY)

    sync.apply_persisted_registry_state()

    assert strategy_registry.DEFAULT_STRATEGY_KEY in strategy_registry.strategy_keys()
