"""Persist Strategy Manager register/unregister choices across restarts.

The in-memory registry re-registers its built-in strategies on every process
start (``register_strategy(...)`` runs at import). A user's unregister/register
actions therefore have to be recorded in SQLite and replayed on startup, or an
unregistered strategy reappears after every Streamlit restart.

This adapter lives in the UI layer so ``src/strategies/registry.py`` stays a pure
domain module with no dependency on the persistence layer.
"""
from __future__ import annotations

from src.core.logger import get_logger
from src.data import persistence as _db
from src.strategies import registry as strategy_registry

logger = get_logger(__name__)

SETTINGS_KEY = "strategy_registry"


def load_registry_state() -> dict[str, list[str]]:
    """Return the persisted {"unregistered": [...], "registered": [...]} choices."""
    _db.init_db()
    raw = _db.load_setting(SETTINGS_KEY, {}) or {}
    return {
        "unregistered": [str(key) for key in raw.get("unregistered", []) if key],
        "registered": [str(key) for key in raw.get("registered", []) if key],
    }


def _save_registry_state(unregistered: set[str], registered: set[str]) -> None:
    _db.init_db()
    _db.save_setting(
        SETTINGS_KEY,
        {"unregistered": sorted(unregistered), "registered": sorted(registered)},
    )


def record_unregister(key: str) -> None:
    """Remember that the user unregistered ``key`` so it stays gone after restart."""
    state = load_registry_state()
    registered = set(state["registered"]) - {key}
    unregistered = set(state["unregistered"]) | {key}
    _save_registry_state(unregistered, registered)


def record_register(key: str) -> None:
    """Remember that the user (re-)registered ``key`` so it survives restart."""
    state = load_registry_state()
    unregistered = set(state["unregistered"]) - {key}
    registered = set(state["registered"]) | {key}
    _save_registry_state(unregistered, registered)


def apply_persisted_registry_state() -> None:
    """Replay persisted register/unregister choices onto the in-memory registry.

    Idempotent: safe to call on every Streamlit rerun. Failures (e.g. a persisted
    strategy whose file was deleted) are logged and skipped rather than raised, so
    a stale entry can never crash app startup.
    """
    state = load_registry_state()

    for key in state["registered"]:
        if key in strategy_registry.strategy_keys():
            continue
        try:
            strategy_registry.register_discovered_strategy(key)
            logger.info("Re-registered persisted strategy {}", key)
        except Exception as exc:
            logger.warning("Could not re-register persisted strategy {}: {}", key, exc)

    for key in state["unregistered"]:
        if key not in strategy_registry.strategy_keys():
            continue
        try:
            strategy_registry.unregister_strategy(key)
            logger.info("Unregistered persisted strategy {} from saved state", key)
        except Exception as exc:
            logger.warning("Could not unregister persisted strategy {}: {}", key, exc)
