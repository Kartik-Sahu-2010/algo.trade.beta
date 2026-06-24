"""
Strategy registry and factory.

Add a new strategy by creating a BaseStrategy subclass and registering a
StrategyDefinition here. UI pages and execution code should depend on this
registry instead of importing concrete strategy classes directly.
"""
from __future__ import annotations

import importlib
import inspect
import pkgutil
import re
import sys
from dataclasses import dataclass, field, replace
from typing import Callable, Iterable

from config.settings import StrategyConfig
from src.strategies.base import BaseStrategy
from src.strategies.daily_reset_ema_pullback import DailyResetEMAPullbackStrategy
from src.strategies.daily_reset_ema_pullback_close_exit import (
    DailyResetEMAPullbackCloseExitStrategy,
)
from src.strategies.ema_crossover_breakout import EMACrossoverBreakoutStrategy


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
    uses_risk_reward: bool = True
    supports_live: bool = True

    def create(self, config: StrategyConfig) -> BaseStrategy:
        return self.factory(config)


@dataclass(frozen=True)
class StrategyCandidate:
    key: str
    name: str
    module: str
    class_name: str
    class_path: str
    factory: type[BaseStrategy]
    registered_key: str | None = None

    @property
    def is_registered(self) -> bool:
        return self.registered_key is not None


_REGISTRY: dict[str, StrategyDefinition] = {}
_KNOWN_DEFINITIONS: dict[str, StrategyDefinition] = {}


def register_strategy(definition: StrategyDefinition, *, replace_existing: bool = False) -> None:
    existing = _REGISTRY.get(definition.key)
    if existing and not replace_existing and _factory_path(existing.factory) != _factory_path(definition.factory):
        raise ValueError(f"Strategy already registered: {definition.key}")
    if existing and not replace_existing and _factory_path(existing.factory) == _factory_path(definition.factory):
        _REGISTRY[definition.key] = definition
        _KNOWN_DEFINITIONS[definition.key] = definition
        return
    _REGISTRY[definition.key] = definition
    _KNOWN_DEFINITIONS[definition.key] = definition


def unregister_strategy(key: str, *, allow_default: bool = False) -> StrategyDefinition:
    if key == DEFAULT_STRATEGY_KEY and not allow_default:
        raise ValueError("The default strategy cannot be unregistered from the UI.")
    if len(_REGISTRY) <= 1:
        raise ValueError("At least one strategy must remain registered.")
    try:
        definition = _REGISTRY.pop(key)
    except KeyError as exc:
        raise ValueError(f"Strategy is not registered: {key}") from exc
    _KNOWN_DEFINITIONS[key] = definition
    return definition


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


def discover_strategy_candidates(*, reload_modules: bool = False) -> list[StrategyCandidate]:
    if reload_modules:
        importlib.invalidate_caches()

    candidates: list[StrategyCandidate] = []
    seen_keys: set[str] = set()
    package = importlib.import_module(__package__ or "src.strategies")
    package_paths = list(getattr(package, "__path__", []))
    module_names = [
        module_info.name
        for module_info in pkgutil.iter_modules(package_paths)
        if not module_info.ispkg and module_info.name not in {"base", "registry"} and not module_info.name.startswith("_")
    ]

    for module_stem in sorted(module_names):
        module_name = f"{__package__}.{module_stem}"
        try:
            module = _load_strategy_module(module_name, reload_modules=reload_modules)
        except Exception:
            continue
        for _, strategy_class in inspect.getmembers(module, _is_strategy_class):
            base_key = module_stem
            key = base_key if base_key not in seen_keys else f"{base_key}_{_to_snake(strategy_class.__name__)}"
            seen_keys.add(key)
            class_path = _factory_path(strategy_class)
            registered_key = _registered_key_for(class_path, key)
            registered_definition = _REGISTRY.get(registered_key or "")
            name = registered_definition.name if registered_definition else _human_name(strategy_class.__name__)
            candidates.append(
                StrategyCandidate(
                    key=key,
                    name=name,
                    module=module_name,
                    class_name=strategy_class.__name__,
                    class_path=class_path,
                    factory=strategy_class,
                    registered_key=registered_key,
                )
            )

    if reload_modules:
        _refresh_registered_factories(candidates)
        candidates = [
            replace(candidate, registered_key=_registered_key_for(candidate.class_path, candidate.key))
            for candidate in candidates
        ]
    return sorted(candidates, key=lambda item: (item.name, item.key))


def register_discovered_strategy(key: str) -> StrategyDefinition:
    candidates = {candidate.key: candidate for candidate in discover_strategy_candidates(reload_modules=False)}
    if key not in candidates:
        raise ValueError(f"No discovered strategy candidate found for key: {key}")
    candidate = candidates[key]
    definition = _definition_from_candidate(candidate)
    register_strategy(definition, replace_existing=True)
    return definition


def _as_tuple(values: Iterable[str]) -> tuple[str, ...]:
    return tuple(values)


def _load_strategy_module(module_name: str, *, reload_modules: bool):
    if module_name in sys.modules:
        return importlib.reload(sys.modules[module_name]) if reload_modules else sys.modules[module_name]
    return importlib.import_module(module_name)


def _is_strategy_class(value: object) -> bool:
    return (
        inspect.isclass(value)
        and issubclass(value, BaseStrategy)
        and value is not BaseStrategy
        and not inspect.isabstract(value)
    )


def _factory_path(factory: Callable[[StrategyConfig], BaseStrategy] | type[BaseStrategy]) -> str:
    return f"{factory.__module__}.{factory.__qualname__}"


def _registered_key_for(class_path: str, candidate_key: str) -> str | None:
    if candidate_key in _REGISTRY and _factory_path(_REGISTRY[candidate_key].factory) == class_path:
        return candidate_key
    for key, definition in _REGISTRY.items():
        if _factory_path(definition.factory) == class_path:
            return key
    return None


def _definition_from_candidate(candidate: StrategyCandidate) -> StrategyDefinition:
    known = _KNOWN_DEFINITIONS.get(candidate.key)
    if known:
        return replace(known, factory=candidate.factory)
    return StrategyDefinition(
        key=candidate.key,
        name=candidate.name,
        factory=candidate.factory,
        details=StrategyDetails(
            summary=f"Runtime-discovered strategy from {candidate.class_name}.",
            description=(
                f"{candidate.class_path} was discovered from the strategies folder. "
                "Add a full StrategyDefinition in the registry when this strategy needs rich documentation."
            ),
            parameters=(
                StrategyRuleDoc("Fast EMA", "Uses the value selected in Backtest controls"),
                StrategyRuleDoc("Slow EMA", "Uses the value selected in Backtest controls"),
                StrategyRuleDoc("Risk : Reward", "Uses the value selected in Backtest controls"),
            ),
        ),
    )


def _refresh_registered_factories(candidates: list[StrategyCandidate]) -> None:
    by_class_path = {candidate.class_path: candidate for candidate in candidates}
    for key, definition in list(_REGISTRY.items()):
        candidate = by_class_path.get(_factory_path(definition.factory))
        if candidate is None:
            continue
        refreshed = replace(definition, factory=candidate.factory)
        _REGISTRY[key] = refreshed
        _KNOWN_DEFINITIONS[key] = refreshed


def _to_snake(value: str) -> str:
    value = re.sub(r"(.)([A-Z][a-z]+)", r"\1_\2", value)
    value = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", value)
    return value.lower().replace("_strategy", "")


def _human_name(class_name: str) -> str:
    text = class_name.removesuffix("Strategy")
    text = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", text)
    return text.replace("E M A", "EMA")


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


register_strategy(
    StrategyDefinition(
        key="daily_reset_ema_pullback_close_exit",
        name="Daily Reset EMA Pullback - Close Exit",
        factory=DailyResetEMAPullbackCloseExitStrategy,
        details=StrategyDetails(
            summary="EMA pullback variant that exits on target or close below slow EMA.",
            description=(
                "Uses the same daily-reset EMA pullback entry and target calculation, but "
                "a setup is invalidated only when price closes below the slow EMA. Open "
                "trades ignore the setup-low stop fill and exit on target, slow-EMA close, "
                "or the intraday force-exit safety."
            ),
            indicator_notes=(
                "Fast and slow EMAs reset at the first candle of each trading day.",
                "The setup-low value is retained as the risk reference for target calculation.",
                "Stop-loss fills are disabled for this variant; close below slow EMA is the exit trigger.",
            ),
            parameters=(
                StrategyRuleDoc("Fast EMA", "Short-term daily-reset trend line"),
                StrategyRuleDoc("Slow EMA", "Long-term daily-reset trend and close-exit line"),
                StrategyRuleDoc("Risk : Reward", "Target distance as a multiple of entry-to-setup-low risk"),
                StrategyRuleDoc("Wait After Open", "Blocks setups until the opening noise window passes"),
                StrategyRuleDoc("Force Exit", "Closes open trades at or after the configured time"),
            ),
            entry_rules=_as_tuple(
                [
                    "Trading window is active and date filter allows the candle.",
                    "Fast EMA is above slow EMA.",
                    "A clean candle forms fully above the fast EMA.",
                    "A later pullback dips below the fast EMA and closes at or above the slow EMA.",
                    "Entry triggers when a later close breaks the pullback high.",
                    "No open position exists when the signal is generated.",
                ]
            ),
            reset_rules=_as_tuple(
                [
                    "New trading day starts.",
                    "Fast EMA is less than or equal to slow EMA.",
                    "Candle closes below the slow EMA.",
                    "Candle is outside the allowed trading window.",
                    "An open position already exists.",
                ]
            ),
            states=(
                StrategyStateDoc("IDLE", "Waiting for an uptrend and a clean candle above fast EMA", "#6c757d"),
                StrategyStateDoc("READY FOR PULLBACK", "Clean trend candle detected; waiting for pullback", "#0d6efd"),
                StrategyStateDoc("SETUP ACTIVE", "Pullback found; tracking setup low and breakout high", "#fd7e14"),
                StrategyStateDoc("BUY SIGNAL", "Close breaks pullback high on a later candle", "#28a745"),
            ),
            trade_rules=(
                StrategyRuleDoc("Entry", "Close of the signal candle"),
                StrategyRuleDoc("Risk Reference", "Lowest low of the pullback setup"),
                StrategyRuleDoc("Risk", "Entry price minus setup low"),
                StrategyRuleDoc("Target", "Entry plus risk multiplied by Risk : Reward"),
                StrategyRuleDoc("Exit", "Target hit or candle closes below slow EMA"),
            ),
        ),
    )
)


register_strategy(
    StrategyDefinition(
        key="ema_crossover_breakout",
        name="EMA Crossover Breakout",
        factory=EMACrossoverBreakoutStrategy,
        uses_risk_reward=False,
        # Backtest-only: the bearish-crossover exit and T1 scale-out are not wired into
        # the live tick monitor, so this strategy is hidden from live/paper trading.
        supports_live=False,
        details=StrategyDetails(
            summary="Bullish EMA crossover confirmed by a breakout of the next candle's high.",
            description=(
                "Waits for the fast daily-reset EMA to cross above the slow daily-reset EMA, "
                "remembers the high of the candle that forms immediately after the crossover, and "
                "enters when a later candle closes above that reference high. Risk:Reward does not "
                "apply: the stop comes from Max Stop Loss (0 = no stop) and the trade stays open "
                "until a bearish crossover (fast EMA back at/below slow EMA) closes it, or the "
                "intraday force-exit safety squares it off. With dual target on, the first lot books "
                "at T1 (an R-multiple of the Max Stop) and the remaining lot rides until the crossover."
            ),
            indicator_notes=(
                "Fast and slow EMAs reset at the first candle of each trading day.",
                "Both EMAs start equal each morning; the day's first fast-over-slow cross arms a setup.",
                "EMA values are calculated sequentially and never use future candles.",
            ),
            parameters=(
                StrategyRuleDoc("Fast EMA", "Short-term daily-reset crossover line"),
                StrategyRuleDoc("Slow EMA", "Long-term daily-reset crossover line"),
                StrategyRuleDoc("Max Stop Loss", "Hard stop distance and risk basis (0 = no stop)"),
                StrategyRuleDoc("First target (T1)", "Dual-target scale-out: R-multiple of the Max Stop"),
                StrategyRuleDoc("Force Exit", "Closes open trades at or after the configured time"),
            ),
            entry_rules=_as_tuple(
                [
                    "Trading window is active and date filter allows the candle.",
                    "Fast EMA crosses above slow EMA (bullish crossover).",
                    "The candle immediately after the crossover sets the reference high.",
                    "Entry triggers when a later candle closes above the reference high.",
                    "No open position exists when the signal is generated.",
                ]
            ),
            reset_rules=_as_tuple(
                [
                    "New trading day starts.",
                    "Fast EMA falls back to or below slow EMA (bearish crossover) before entry.",
                    "Candle is outside the allowed trading window.",
                    "An open position already exists.",
                ]
            ),
            states=(
                StrategyStateDoc("IDLE", "Waiting for a bullish EMA crossover", "#6c757d"),
                StrategyStateDoc("READY FOR PULLBACK", "Crossover detected; capturing the next candle's high", "#0d6efd"),
                StrategyStateDoc("SETUP ACTIVE", "Reference high captured; waiting for a close above it", "#fd7e14"),
                StrategyStateDoc("BUY SIGNAL", "Close breaks the reference high on a later candle", "#28a745"),
            ),
            trade_rules=(
                StrategyRuleDoc("Entry", "Close of the breakout candle"),
                StrategyRuleDoc("Stop Loss", "Entry minus Max Stop Loss points (0 = no stop)"),
                StrategyRuleDoc("First target (T1)", "Books one lot at entry + T1 R-multiple × Max Stop"),
                StrategyRuleDoc("Target", "None — remaining lot runs to the crossover"),
                StrategyRuleDoc("Exit", "Bearish EMA crossover, hard stop, or force-exit safety"),
            ),
        ),
    )
)