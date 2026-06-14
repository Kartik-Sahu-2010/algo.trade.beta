"""
Strategy registry and factory.

Add a new strategy by creating a BaseStrategy subclass and registering a
StrategyDefinition here. UI pages and execution code should depend on this
registry instead of importing concrete strategy classes directly.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Iterable

from config.settings import StrategyConfig
from src.strategies.base import BaseStrategy
from src.strategies.daily_reset_ema_pullback import DailyResetEMAPullbackStrategy


DEFAULT_STRATEGY_KEY = "daily_reset_ema_pullback"


@dataclass(frozen=True)
class StrategyStateDoc:
    name: str
    description: str
    color: str = "#6c757d"


@dataclass(frozen=True)
class StrategyRuleDoc:
    label: str
    value: str


@dataclass(frozen=True)
class StrategyDetails:
    summary: str
    description: str
    indicator_notes: tuple[str, ...] = field(default_factory=tuple)
    parameters: tuple[StrategyRuleDoc, ...] = field(default_factory=tuple)
    entry_rules: tuple[str, ...] = field(default_factory=tuple)
    reset_rules: tuple[str, ...] = field(default_factory=tuple)
    states: tuple[StrategyStateDoc, ...] = field(default_factory=tuple)
    trade_rules: tuple[StrategyRuleDoc, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class StrategyDefinition:
    key: str
    name: str
    factory: Callable[[StrategyConfig], BaseStrategy]
    details: StrategyDetails

    def create(self, config: StrategyConfig) -> BaseStrategy:
        return self.factory(config)


_REGISTRY: dict[str, StrategyDefinition] = {}


def register_strategy(definition: StrategyDefinition) -> None:
    if definition.key in _REGISTRY:
        raise ValueError(f"Strategy already registered: {definition.key}")
    _REGISTRY[definition.key] = definition


def get_strategy_definition(key: str) -> StrategyDefinition:
    try:
        return _REGISTRY[key]
    except KeyError as exc:
        available = ", ".join(sorted(_REGISTRY))
        raise ValueError(f"Unknown strategy '{key}'. Available strategies: {available}") from exc


def get_default_strategy_definition() -> StrategyDefinition:
    return get_strategy_definition(DEFAULT_STRATEGY_KEY)


def list_strategy_definitions() -> list[StrategyDefinition]:
    return sorted(_REGISTRY.values(), key=lambda item: item.name)


def strategy_keys() -> list[str]:
    return [definition.key for definition in list_strategy_definitions()]


def create_strategy(key: str, config: StrategyConfig) -> BaseStrategy:
    return get_strategy_definition(key).create(config)


def _as_tuple(values: Iterable[str]) -> tuple[str, ...]:
    return tuple(values)


register_strategy(
    StrategyDefinition(
        key=DEFAULT_STRATEGY_KEY,
        name="Daily Reset EMA Pullback",
        factory=DailyResetEMAPullbackStrategy,
        details=StrategyDetails(
            summary="Pine Script-compatible daily-reset EMA pullback strategy.",
            description=(
                "Looks for a clean uptrend above the fast daily-reset EMA, waits for a "
                "controlled pullback that stays above the slow EMA, and enters when price "
                "closes back above the pullback high."
            ),
            indicator_notes=(
                "Fast and slow EMAs reset at the first candle of each trading day.",
                "EMA values are calculated sequentially and never use future candles.",
                "The default configuration uses EMA20 and EMA50, matching the Pine Script port.",
            ),
            parameters=(
                StrategyRuleDoc("Fast EMA", "Short-term daily-reset trend line"),
                StrategyRuleDoc("Slow EMA", "Long-term daily-reset trend filter"),
                StrategyRuleDoc("Risk : Reward", "Target distance as a multiple of entry risk"),
                StrategyRuleDoc("Wait After Open", "Blocks setups until the opening noise window passes"),
                StrategyRuleDoc("Force Exit", "Closes open trades at or after the configured time"),
            ),
            entry_rules=_as_tuple(
                [
                    "Trading window is active and date filter allows the candle.",
                    "Fast EMA is above slow EMA.",
                    "A clean candle forms fully above the fast EMA.",
                    "A later pullback dips below the fast EMA but remains above the slow EMA.",
                    "Entry triggers when a later close breaks the pullback high.",
                    "No open position exists when the signal is generated.",
                ]
            ),
            reset_rules=_as_tuple(
                [
                    "New trading day starts.",
                    "Fast EMA is less than or equal to slow EMA.",
                    "Candle low touches or breaks the slow EMA.",
                    "Candle is outside the allowed trading window.",
                    "An open position already exists.",
                ]
            ),
            states=(
                StrategyStateDoc("IDLE", "Waiting for an uptrend and a clean candle above fast EMA", "#6c757d"),
                StrategyStateDoc("READY FOR PULLBACK", "Clean trend candle detected; waiting for valid pullback", "#0d6efd"),
                StrategyStateDoc("SETUP ACTIVE", "Valid pullback found; tracking setup low and breakout high", "#fd7e14"),
                StrategyStateDoc("BUY SIGNAL", "Close breaks pullback high on a later candle", "#28a745"),
            ),
            trade_rules=(
                StrategyRuleDoc("Entry", "Close of the signal candle"),
                StrategyRuleDoc("Stop Loss", "Lowest low of the pullback setup"),
                StrategyRuleDoc("Risk", "Entry price minus setup low"),
                StrategyRuleDoc("Target", "Entry plus risk multiplied by Risk : Reward"),
                StrategyRuleDoc("Same-candle Exit", "Resolved by the selected broker fill policy"),
            ),
        ),
    )
)