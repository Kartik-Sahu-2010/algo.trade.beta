"""Strategy registry and configuration detail page."""
from __future__ import annotations

import html
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

import streamlit as st

from config.settings import StrategyConfig
from src.core.enums import TradingMode
from src.data import persistence as _db
from src.strategies.registry import (
    DEFAULT_STRATEGY_KEY,
    StrategyDefinition,
    StrategyDetails,
    list_strategy_definitions,
)


def render() -> None:
    st.title("Strategy Configuration")
    st.caption("Review registered strategies and the parameters currently used by backtests.")

    definition = _selected_definition()
    config = StrategyConfig(strategy_key=definition.key)
    details = definition.details

    st.html(
        f"""
        <section class="empty-state-panel">
            <i class="fa-solid fa-diagram-project" aria-hidden="true"></i>
            <span><strong>{definition.name}</strong> - {details.summary}</span>
        </section>
        """
    )

    tab_params, tab_rules, tab_logic, tab_extend = st.tabs(
        ["\uf1de  Parameters", "\uf132  Rules", "\uf2f1  Logic", "\uf0ad  Extend"]
    )

    with tab_params:
        _render_parameter_overview(config, details)

    with tab_rules:
        _render_rules(details)

    with tab_logic:
        _render_logic(details)

    with tab_extend:
        _render_extension_guide()


def _selected_definition() -> StrategyDefinition:
    definitions = list_strategy_definitions()
    if not definitions:
        st.error("No strategies are registered.")
        st.stop()

    definition_by_key = {definition.key: definition for definition in definitions}
    selected_key = _saved_strategy_key(definition_by_key)
    key = st.selectbox(
        "Strategy",
        list(definition_by_key),
        index=list(definition_by_key).index(selected_key),
        format_func=lambda item: definition_by_key[item].name,
        help="This list is populated from src.strategies.registry.",
    )
    return definition_by_key[key]


def _saved_strategy_key(definition_by_key: dict[str, StrategyDefinition]) -> str:
    saved_key = st.session_state.get("bt_strategy_key")
    if not saved_key:
        _db.init_db()
        saved_key = _db.load_setting("bt_form", {}).get("strategy_key")
    if saved_key in definition_by_key:
        return str(saved_key)
    if DEFAULT_STRATEGY_KEY in definition_by_key:
        return DEFAULT_STRATEGY_KEY
    return next(iter(definition_by_key))


def _render_parameter_overview(config: StrategyConfig, details: StrategyDetails) -> None:
    session_open = f"{config.session_start_hour:02d}:{config.session_start_minute:02d}"
    trade_start_minute = config.session_start_minute + config.wait_minutes_after_open
    trade_start = f"{config.session_start_hour + trade_start_minute // 60:02d}:{trade_start_minute % 60:02d}"
    force_exit = f"{config.force_exit_hour:02d}:{config.force_exit_minute:02d}"
    _section_title("Core Setup", "fa-gauge-high")
    _metric_grid(
        [
            ("Fast EMA", str(config.fast_ema_length), "Short-term trend", "#0d6efd"),
            ("Slow EMA", str(config.slow_ema_length), "Trend filter", "#6f42c1"),
            ("Risk : Reward", f"{config.risk_reward}x", "Target multiple", "#fd7e14"),
            ("Symbol", config.symbol, config.exchange, "#20c997"),
            ("Timeframe", config.timeframe, config.timezone, "#6c757d"),
            ("Trade Window", f"{trade_start} -> {force_exit}", f"Open {session_open}", "#dc3545"),
        ]
    )

    _section_title("Strategy Parameters", "fa-sliders")
    rows = [
        _kv_row(item.label, item.value)
        for item in details.parameters
    ]
    st.html(f'<div class="compact-kv-table">{"".join(rows)}</div>')


def _render_rules(details: StrategyDetails) -> None:
    _section_title("Entry Rules", "fa-arrow-right-to-bracket")
    _render_bullets(details.entry_rules, "fa-arrow-right-to-bracket", "#28a745")

    _section_title("Reset / Invalidation Rules", "fa-rotate-left")
    _render_bullets(details.reset_rules, "fa-rotate-left", "#dc3545")

    _section_title("Trade Rules", "fa-scale-balanced")
    rows = [_kv_row(item.label, item.value) for item in details.trade_rules]
    st.html(f'<div class="compact-kv-table">{"".join(rows)}</div>')

    if StrategyConfig().mode == TradingMode.LIVE:
        st.error("Live trading is active. All risk checks are enforced on every signal.")
    else:
        st.info("Backtest mode is active. Risk checks apply to simulated trades.")


def _render_logic(details: StrategyDetails) -> None:
    _section_title("Strategy Summary", "fa-circle-info")
    st.write(details.description)

    if details.indicator_notes:
        _section_title("Indicator Notes", "fa-chart-simple")
        _render_bullets(details.indicator_notes, "fa-chart-simple", "#0d6efd")

    if details.states:
        _section_title("State Overview", "fa-diagram-project")
        for state in details.states:
            st.html(
                '<div class="compact-state-row" '
                f'style="--accent:{html.escape(state.color)}">'
                '<i class="fa-solid fa-circle-nodes" aria-hidden="true"></i>'
                f'<span class="compact-state-name">{html.escape(state.name)}</span>'
                f'<span>{html.escape(state.description)}</span>'
                '</div>'
            )


def _render_extension_guide() -> None:
    st.markdown("##### Add a New Strategy")
    st.markdown(
        "Create a `BaseStrategy` subclass, then register it in `src/strategies/registry.py`. "
        "The Backtest and Strategy pages will pick it up automatically."
    )
    st.code(
        """
from src.strategies.base import BaseStrategy
from src.strategies.registry import StrategyDefinition, StrategyDetails, register_strategy

class MyStrategy(BaseStrategy):
    def on_candle(self, candles, current_idx, position_size=0):
        ...

register_strategy(
    StrategyDefinition(
        key="my_strategy",
        name="My Strategy",
        factory=MyStrategy,
        details=StrategyDetails(
            summary="Short summary shown in the UI.",
            description="Detailed strategy behavior and assumptions.",
        ),
    )
)
        """.strip(),
        language="python",
    )


def _render_bullets(items: tuple[str, ...], icon: str, color: str) -> None:
    rows = []
    for item in items:
        rows.append(
            '<div class="compact-rule-item" '
            f'style="--accent:{html.escape(color)}">'
            f'<i class="fa-solid {html.escape(icon)}" aria-hidden="true"></i>'
            f'<span>{html.escape(item)}</span>'
            '</div>'
        )
    st.html(f'<div class="compact-rule-list">{"".join(rows)}</div>')


def _section_title(label: str, icon: str) -> None:
    st.html(
        '<div class="compact-section-title">'
        f'<i class="fa-solid {html.escape(icon)}" aria-hidden="true"></i>'
        f'<span>{html.escape(label)}</span>'
        '</div>'
    )


def _metric_grid(cards: list[tuple[str, str, str, str]]) -> None:
    html_cards = []
    for label, value, help_text, accent in cards:
        html_cards.append(
            '<div class="compact-metric-card" '
            f'style="--accent:{html.escape(accent)}">'
            f'<div class="compact-metric-label">{html.escape(label)}</div>'
            f'<div class="compact-metric-value">{html.escape(value)}</div>'
            f'<div class="compact-metric-help">{html.escape(help_text)}</div>'
            '</div>'
        )
    st.html(f'<div class="compact-metric-grid">{"".join(html_cards)}</div>')


def _kv_row(label: str, value: str) -> str:
    return (
        '<div class="compact-kv-row">'
        f'<span>{html.escape(label)}</span><span>{html.escape(value)}</span>'
        '</div>'
    )
