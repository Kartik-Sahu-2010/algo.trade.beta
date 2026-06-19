"""A tab selector whose active tab survives reruns.

``st.tabs`` keeps the selected tab only in browser state, so any full rerun
(e.g. clicking a button inside a tab) snaps the view back to the first tab.
``sticky_tabs`` renders a horizontal radio backed by a ``session_state`` key, so
the selection persists across reruns the way a normal Streamlit widget does.

Usage mirrors a label-driven ``st.tabs`` but returns the active label::

    active = sticky_tabs(["Fixed Strikes", "Rolling ATM (per-day)"], key="quant_tabs")
    if active == "Fixed Strikes":
        ...
    else:
        ...
"""
from __future__ import annotations

import streamlit as st

# Style the horizontal radio so it reads as an underlined tab bar rather than
# bullet options. Scoped to the keyed container's ``st-key-<key>`` class so it
# only affects this widget, not other radios on the page.
_CSS_TEMPLATE = """
<style>
.st-key-{cls} div[role="radiogroup"] {{
    gap: 1.5rem;
    border-bottom: 1px solid rgba(128, 128, 128, 0.25);
    margin-bottom: 0.75rem;
}}
.st-key-{cls} div[role="radiogroup"] > label {{
    margin: 0;
    padding: 0.35rem 0.1rem 0.55rem 0.1rem;
    border-bottom: 2px solid transparent;
}}
.st-key-{cls} div[role="radiogroup"] > label:has(input:checked) {{
    border-bottom-color: currentColor;
    font-weight: 600;
}}
.st-key-{cls} div[role="radiogroup"] > label > div:first-child {{
    display: none;
}}
</style>
"""


def sticky_tabs(options: list[str], key: str, *, default: str | None = None) -> str:
    """Render a rerun-persistent tab bar and return the active option label."""
    if not options:
        raise ValueError("sticky_tabs requires at least one option")

    if key not in st.session_state and default in options:
        st.session_state[key] = default

    container_key = f"{key}_bar"
    st.html(_CSS_TEMPLATE.format(cls=container_key))
    with st.container(key=container_key):
        return st.radio(
            label=key,
            options=options,
            key=key,
            horizontal=True,
            label_visibility="collapsed",
        )
