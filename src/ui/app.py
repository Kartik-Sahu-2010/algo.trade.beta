"""
Streamlit app — top-navigation layout.
Run with: streamlit run src/ui/app.py
"""
from __future__ import annotations

import importlib
import os
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from src.core.logger import setup_logging
setup_logging(
    log_level=os.environ.get("LOG_LEVEL", "DEBUG"),
    log_file=os.environ.get("LOG_FILE", "logs/algo_trade.log"),
)

import streamlit as st

from src.ui.pages import (
    backtest,
    kite_auth,
    live_monitor,
    live_sim,
    logs_diagnostics,
    ml_lab,
    rnd_tick_lab,
    strategy_config,
    test_order,
    trade_journal,
)
from src.ui.strategy_registry_sync import apply_persisted_registry_state

# Replay persisted Strategy Manager choices before any page reads the registry,
# so an unregistered strategy does not reappear after a restart.
apply_persisted_registry_state()

st.set_page_config(
    page_title="AlgoTrade Beta",
    layout="wide",
    initial_sidebar_state="auto",
)

# ─────────────────────────────────────────────────────────────────────────────
# Global CSS
# ─────────────────────────────────────────────────────────────────────────────
st.markdown("""
<style>
@import url("https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.5.2/css/all.min.css");

/* ── Hide unused Streamlit chrome ───────────────────────────────── */
[data-testid="stSidebarNav"],
footer { display: none !important; }

/* ── Full-width layout below Streamlit toolbar ──────────────────── */
.stApp { background: var(--background-color); }
.block-container {
    padding-top: 3.5rem !important;
    padding-bottom: 2rem !important;
    padding-left: 2rem !important;
    padding-right: 2rem !important;
    max-width: 100% !important;
}

/* ── App navigation ─────────────────────────────────────────────── */
.algo-nav-shell {
    position: sticky;
    top: 2.875rem;
    z-index: 99;
    display: flex;
    flex-direction: column;
    align-items: stretch;
    gap: 12px;
    min-height: 104px;
    margin: 0 0 20px 0;
    padding: 14px 16px 12px 16px;
    border: 1px solid color-mix(in srgb, var(--text-color) 12%, transparent);
    border-radius: 8px;
    background: color-mix(in srgb, var(--background-color) 96%, var(--text-color) 4%);
    box-shadow: 0 1px 2px rgba(0,0,0,0.04);
}
.algo-nav-top,
.algo-nav-bottom {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
}
.algo-nav-bottom {
    border-top: 1px solid color-mix(in srgb, var(--text-color) 10%, transparent);
    padding-top: 10px;
}
.algo-brand {
    display: flex;
    align-items: center;
    gap: 11px;
    min-width: 220px;
    color: var(--text-color);
    text-decoration: none !important;
}
.algo-brand-mark {
    display: inline-grid;
    place-items: center;
    width: 38px;
    height: 38px;
    border-radius: 8px;
    background: rgba(255,75,75,0.12);
    color: #ff4b4b;
    font-size: 1.05rem;
}
.algo-brand-title {
    display: block;
    font-size: 1.12rem;
    font-weight: 750;
    line-height: 1.05;
    letter-spacing: 0;
    white-space: nowrap;
}
.algo-brand-subtitle {
    display: block;
    margin-top: 2px;
    color: color-mix(in srgb, var(--text-color) 58%, transparent);
    font-size: 0.68rem;
    font-weight: 650;
    letter-spacing: 0.06em;
    line-height: 1;
    text-transform: uppercase;
    white-space: nowrap;
}
.algo-nav-links {
    display: flex;
    align-items: center;
    gap: 6px;
    flex: 1;
    min-width: 0;
}
.algo-nav-link {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 7px;
    min-width: 76px;
    height: 38px;
    padding: 0 10px;
    border-radius: 7px;
    color: color-mix(in srgb, var(--text-color) 72%, transparent) !important;
    font-size: 0.88rem;
    font-weight: 650;
    text-decoration: none !important;
    white-space: nowrap;
    transition: background 0.15s ease, color 0.15s ease;
}
.algo-nav-link i {
    width: 14px;
    text-align: center;
    color: color-mix(in srgb, var(--text-color) 52%, transparent);
    font-size: 0.85rem;
}
.algo-nav-link:hover {
    background: rgba(255,75,75,0.08);
    color: var(--text-color) !important;
}
.algo-nav-link.active {
    background: #ff0000;
    color: #ffffff !important;
    box-shadow: 0 1px 6px rgba(255,0,0,0.18);
}
.algo-nav-link.active i { color: #ffffff; }
.algo-status {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 6px;
    min-width: 104px;
    height: 34px;
    border-radius: 999px;
    padding: 0 13px;
    font-size: 0.75rem;
    font-weight: 750;
    white-space: nowrap;
}
.algo-status.ok {
    background: rgba(15,157,88,0.12);
    color: #0f9d58;
}
.algo-status.err {
    background: rgba(220,53,69,0.12);
    color: #d32f2f;
}
[data-testid="stSidebar"] [data-testid="stVerticalBlock"] {
    gap: 0.85rem;
}
.sidebar-panel-title {
    display: flex;
    align-items: center;
    gap: 10px;
    margin: 0 0 14px 0;
    padding: 12px 13px;
    border: 1px solid color-mix(in srgb, var(--text-color) 10%, transparent);
    border-radius: 8px;
    background: color-mix(in srgb, var(--background-color) 94%, var(--text-color) 6%);
}
.sidebar-panel-title i {
    color: #ff0000;
}
.sidebar-panel-title strong {
    display: block;
    color: var(--text-color);
    font-size: 0.92rem;
    line-height: 1.1;
}
.sidebar-panel-title span {
    display: block;
    margin-top: 2px;
    color: color-mix(in srgb, var(--text-color) 58%, transparent);
    font-size: 0.72rem;
    font-weight: 650;
    letter-spacing: 0.04em;
    text-transform: uppercase;
}
.sidebar-section-heading {
    display: flex;
    align-items: center;
    gap: 8px;
    margin: 18px 0 8px 0;
    color: var(--text-color);
    font-size: 0.9rem;
    font-weight: 750;
}
.sidebar-section-heading i {
    width: 16px;
    color: #ff0000;
    text-align: center;
}
[data-testid="stSidebar"] [data-testid="stExpander"] summary p::first-letter {
    font-family: "Font Awesome 6 Free";
    font-weight: 900;
    color: #ff0000;
}
[data-testid="stTabs"] [role="tab"] p::first-letter,
[data-testid="stButton"] button p::first-letter,
[data-testid="stDownloadButton"] button p::first-letter,
[data-testid="stFormSubmitButton"] button p::first-letter {
    font-family: "Font Awesome 6 Free";
    font-weight: 900;
}
.backtest-hero {
    display: flex;
    align-items: flex-start;
    gap: 18px;
    margin: 4px 0 22px 0;
}
.backtest-hero-icon {
    display: inline-grid;
    place-items: center;
    width: 58px;
    height: 58px;
    border-radius: 8px;
    background: rgba(255,75,75,0.10);
    color: #ff0000;
    font-size: 1.45rem;
}
.backtest-hero h1 {
    margin: 0;
    color: var(--text-color);
    font-size: 2.4rem;
    line-height: 1.05;
    letter-spacing: 0;
}
.backtest-hero p {
    margin: 8px 0 0 0;
    color: color-mix(in srgb, var(--text-color) 62%, transparent);
    font-size: 0.98rem;
}
.empty-state-panel {
    display: flex;
    align-items: center;
    gap: 12px;
    margin-bottom: 16px;
    padding: 16px 18px;
    border: 1px solid rgba(21,101,192,0.14);
    border-radius: 8px;
    background: rgba(25,118,210,0.08);
    color: #0d4778;
    font-size: 0.98rem;
    font-weight: 600;
}
.empty-state-panel i {
    color: #1565c0;
}
.compact-metric-grid {
    display: grid;
    grid-template-columns: repeat(6, minmax(118px, 1fr));
    gap: 8px;
    margin: 8px 0 12px 0;
}
.compact-metric-card {
    min-height: 70px;
    padding: 9px 10px;
    border: 1px solid color-mix(in srgb, var(--text-color) 10%, transparent);
    border-left: 3px solid var(--accent, #ff0000);
    border-radius: 7px;
    background: color-mix(in srgb, var(--background-color) 96%, var(--text-color) 4%);
}
.compact-metric-label {
    color: color-mix(in srgb, var(--text-color) 58%, transparent);
    font-size: 0.68rem;
    font-weight: 750;
    letter-spacing: 0.04em;
    line-height: 1.1;
    text-transform: uppercase;
}
.compact-metric-value {
    margin-top: 5px;
    color: var(--text-color);
    font-size: 1.02rem;
    font-weight: 780;
    line-height: 1.08;
}
.compact-metric-help {
    margin-top: 4px;
    color: color-mix(in srgb, var(--text-color) 52%, transparent);
    font-size: 0.68rem;
    font-weight: 600;
    line-height: 1.15;
}
.compact-section-title {
    display: flex;
    align-items: center;
    gap: 8px;
    margin: 14px 0 8px 0;
    color: var(--text-color);
    font-size: 0.9rem;
    font-weight: 800;
}
.compact-section-title i {
    color: #ff0000;
}
.compact-two-col {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 10px;
}
.compact-rule-list {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 6px 10px;
    margin: 6px 0 10px 0;
}
.compact-rule-item,
.compact-state-row {
    display: flex;
    align-items: flex-start;
    gap: 9px;
    padding: 7px 9px;
    border: 1px solid color-mix(in srgb, var(--text-color) 9%, transparent);
    border-left: 3px solid var(--accent, #ff0000);
    border-radius: 7px;
    background: color-mix(in srgb, var(--background-color) 97%, var(--text-color) 3%);
    font-size: 0.82rem;
    line-height: 1.25;
}
.compact-rule-item i,
.compact-state-row i {
    margin-top: 2px;
    color: var(--accent, #ff0000);
}
.compact-state-name {
    min-width: 150px;
    color: var(--accent, #ff0000);
    font-weight: 800;
}
.compact-kv-table {
    display: grid;
    grid-template-columns: repeat(3, minmax(0, 1fr));
    gap: 4px 8px;
    margin: 6px 0 10px 0;
}
.compact-kv-row {
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 8px;
    padding: 5px 8px;
    border-bottom: 1px solid color-mix(in srgb, var(--text-color) 8%, transparent);
    font-size: 0.78rem;
    line-height: 1.12;
}
.compact-kv-row span:first-child {
    color: #667085;
    font-weight: 780;
    text-transform: uppercase;
    letter-spacing: 0.02em;
}
.compact-kv-row span:last-child {
    color: var(--value-color, var(--text-color));
    font-weight: 780;
    text-align: right;
    white-space: nowrap;
}
/* ── Advanced Quant Tests ───────────────────────────────────────── */
.quant-legend {
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
    margin: 4px 0 12px 0;
}
.quant-legend-chip {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 3px 10px;
    border-radius: 999px;
    border: 1px solid color-mix(in srgb, var(--c) 45%, transparent);
    background: color-mix(in srgb, var(--c) 12%, transparent);
    color: var(--c);
    font-size: 0.66rem;
    font-weight: 800;
    letter-spacing: 0.04em;
}
.quant-legend-chip::before {
    content: "";
    width: 9px;
    height: 9px;
    border-radius: 50%;
    background: var(--c);
}
.quant-overall {
    display: flex;
    align-items: center;
    gap: 18px;
    padding: 16px 20px;
    margin: 4px 0 14px 0;
    border: 1px solid color-mix(in srgb, var(--text-color) 10%, transparent);
    border-left: 5px solid var(--accent, #6b7280);
    border-radius: 10px;
    background: color-mix(in srgb, var(--accent) 8%, var(--background-color));
}
.quant-overall-score {
    font-size: 2.4rem;
    font-weight: 850;
    line-height: 1;
    color: var(--text-color);
}
.quant-overall-score span {
    font-size: 1rem;
    font-weight: 700;
    color: color-mix(in srgb, var(--text-color) 50%, transparent);
}
.quant-overall-grade {
    font-size: 1.05rem;
    font-weight: 850;
    letter-spacing: 0.05em;
}
.quant-overall-sub {
    margin-top: 3px;
    font-size: 0.76rem;
    font-weight: 600;
    color: color-mix(in srgb, var(--text-color) 55%, transparent);
}
.quant-grid {
    display: grid;
    grid-template-columns: repeat(3, minmax(0, 1fr));
    gap: 10px;
    margin: 6px 0 12px 0;
}
.quant-card {
    display: flex;
    flex-direction: column;
    padding: 11px 13px;
    border: 1px solid color-mix(in srgb, var(--text-color) 10%, transparent);
    border-top: 3px solid var(--accent, #6b7280);
    border-radius: 8px;
    background: color-mix(in srgb, var(--background-color) 96%, var(--text-color) 4%);
}
.quant-card-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
}
.quant-card-label {
    color: color-mix(in srgb, var(--text-color) 68%, transparent);
    font-size: 0.68rem;
    font-weight: 800;
    letter-spacing: 0.03em;
    text-transform: uppercase;
    line-height: 1.15;
}
.quant-card-pill {
    flex-shrink: 0;
    padding: 2px 8px;
    border-radius: 999px;
    color: #ffffff;
    font-size: 0.58rem;
    font-weight: 850;
    letter-spacing: 0.05em;
    white-space: nowrap;
}
.quant-card-value {
    margin-top: 8px;
    color: var(--text-color);
    font-size: 1.45rem;
    font-weight: 830;
    line-height: 1.02;
}
.quant-card-detail {
    margin-top: 4px;
    color: color-mix(in srgb, var(--text-color) 55%, transparent);
    font-size: 0.7rem;
    font-weight: 700;
    line-height: 1.2;
}
.quant-card-explain {
    margin-top: 8px;
    padding-top: 8px;
    border-top: 1px dashed color-mix(in srgb, var(--text-color) 12%, transparent);
    color: color-mix(in srgb, var(--text-color) 62%, transparent);
    font-size: 0.72rem;
    font-weight: 500;
    line-height: 1.35;
}
@media (max-width: 1100px) {
    .quant-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
@media (max-width: 760px) {
    .quant-grid { grid-template-columns: 1fr; }
    .quant-overall-score { font-size: 1.9rem; }
}
@media (max-width: 900px) {
    .algo-nav-top,
    .algo-nav-bottom { align-items: flex-start; flex-direction: column; }
    .algo-nav-links { flex-wrap: wrap; width: 100%; }
    .algo-status { align-self: flex-start; }
    .compact-metric-grid { grid-template-columns: repeat(3, minmax(0, 1fr)); }
    .compact-rule-list,
    .compact-two-col,
    .compact-kv-table { grid-template-columns: 1fr; }
}
@media (max-width: 720px) {
    .block-container { padding-left: 1rem !important; padding-right: 1rem !important; }
    .algo-nav-link { min-width: auto; flex: 1 1 calc(50% - 6px); }
    .compact-metric-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}

/* ── Page content area ──────────────────────────────────────────── */
.page-content {
    padding: 24px 32px;
    max-width: 1400px;
    margin: 0 auto;
}

/* ── Metric cards ────────────────────────────────────────────────── */
[data-testid="metric-container"] {
    border: 1px solid rgba(49,51,63,0.12);
    border-radius: 10px;
    padding: 14px 18px 10px 18px;
    background: rgba(49,51,63,0.025);
}
[data-testid="stMetricLabel"] > div {
    font-size: 0.72rem;
    font-weight: 600;
    letter-spacing: 0.05em;
    text-transform: uppercase;
    color: rgba(49,51,63,0.65) !important;
}
[data-testid="stMetricValue"] { font-size: 1.45rem; font-weight: 700; }
[data-testid="stMetricDelta"]  { font-size: 0.8rem; }

/* ── Inner tabs ─────────────────────────────────────────────────── */
[data-testid="stTabs"] [role="tablist"] {
    border-bottom: 1px solid rgba(49,51,63,0.12);
    gap: 0;
}
[data-testid="stTabs"] [role="tab"] {
    font-size: 0.88rem;
    font-weight: 500;
    padding: 10px 20px;
    border-radius: 0;
    border-bottom: 2px solid transparent;
    color: rgba(49,51,63,0.7);
}
[data-testid="stTabs"] [role="tab"][aria-selected="true"] {
    font-weight: 700;
    color: #262730;
    border-bottom-color: #ff4b4b;
}

/* ── Primary action button ──────────────────────────────────────── */
[data-testid="baseButton-primary"] {
    border-radius: 7px !important;
    font-weight: 600 !important;
    letter-spacing: 0.02em !important;
}

/* ── Expanders ──────────────────────────────────────────────────── */
[data-testid="stExpander"] {
    border: 1px solid rgba(49,51,63,0.12) !important;
    border-radius: 8px !important;
    background: rgba(49,51,63,0.025);
}

/* ── Bordered containers ────────────────────────────────────────── */
[data-testid="stVerticalBlockBorderWrapper"] > div {
    border-radius: 10px !important;
    border-color: rgba(49,51,63,0.12) !important;
    background: rgba(49,51,63,0.02) !important;
}

/* ── Status badge helpers (used inside page content) ────────────── */
.badge-ok  { display:inline-block; background:rgba(40,167,69,0.15); color:#5cb85c;
             border-radius:20px; padding:2px 10px; font-size:0.75rem; font-weight:600; }
.badge-err { display:inline-block; background:rgba(220,53,69,0.15);  color:#ff6b6b;
             border-radius:20px; padding:2px 10px; font-size:0.75rem; font-weight:600; }
.badge-warn{ display:inline-block; background:rgba(255,193,7,0.15);  color:#ffc107;
             border-radius:20px; padding:2px 10px; font-size:0.75rem; font-weight:600; }

/* ── Dataframes ─────────────────────────────────────────────────── */
[data-testid="stDataFrameResizable"] {
    border: 1px solid rgba(49,51,63,0.12);
    border-radius: 8px;
    overflow: hidden;
}
</style>
""", unsafe_allow_html=True)

# ─────────────────────────────────────────────────────────────────────────────
# Pages registry
# ─────────────────────────────────────────────────────────────────────────────
_NAV = [
    ("backtest", "Backtest", "fa-chart-line", backtest),
    ("mllab", "ML Lab", "fa-robot", ml_lab),
    ("strategy", "Strategy", "fa-sliders", strategy_config),
    ("journal", "Journal", "fa-book-open", trade_journal),
    ("live", "Live", "fa-desktop", live_monitor),
    ("testorder", "Test Order", "fa-vial", test_order),
    ("livesim", "Live Sim", "fa-stopwatch-20", live_sim),
    ("kite", "Kite", "fa-key", kite_auth),
    ("logs", "Logs", "fa-file-lines", logs_diagnostics),
    ("rndlab", "R&D Lab", "fa-flask", rnd_tick_lab),
]
_DEFAULT_PAGE = "backtest"

# ─────────────────────────────────────────────────────────────────────────────
# Kite auth state
# ─────────────────────────────────────────────────────────────────────────────
def _kite_state() -> tuple[str, str]:
    ak = st.session_state.get("kite_api_key") or os.environ.get("KITE_API_KEY", "")
    at = st.session_state.get("kite_access_token") or os.environ.get("KITE_ACCESS_TOKEN", "")
    env_path = Path(".env")
    if env_path.exists() and (not ak or not at):
        for line in env_path.read_text().splitlines():
            line = line.strip()
            if "=" in line and not line.startswith("#"):
                k, _, v = line.partition("=")
                k, v = k.strip(), v.strip()
                if k == "KITE_API_KEY" and not ak:
                    ak = v
                if k == "KITE_ACCESS_TOKEN" and not at:
                    at = v
    return ak, at


# ─────────────────────────────────────────────────────────────────────────────
# Session defaults
# ─────────────────────────────────────────────────────────────────────────────
_valid_pages = {slug for slug, _, _, _ in _NAV}
requested_page = st.query_params.get("page", _DEFAULT_PAGE)
if requested_page not in _valid_pages:
    requested_page = _DEFAULT_PAGE
st.session_state.page = requested_page

ak, at = _kite_state()
kite_ok = bool(ak and at)

# ─────────────────────────────────────────────────────────────────────────────
# Top navbar
# ─────────────────────────────────────────────────────────────────────────────
nav_links = "".join(
    f'<a class="algo-nav-link {"active" if slug == st.session_state.page else ""}" '
    f'href="?page={slug}" aria-current="{"page" if slug == st.session_state.page else "false"}">'
    f'<i class="fa-solid {icon}" aria-hidden="true"></i><span>{label}</span></a>'
    for slug, label, icon, _ in _NAV
)
status_class = "ok" if kite_ok else "err"
status_icon = "fa-circle-check" if kite_ok else "fa-circle-xmark"
status_label = "Connected" if kite_ok else "Offline"
st.html(
    f"""
    <nav class="algo-nav-shell" aria-label="Primary navigation">
        <div class="algo-nav-top">
            <a class="algo-brand" href="?page={_DEFAULT_PAGE}" aria-label="AlgoTrade Beta home">
                <span class="algo-brand-mark"><i class="fa-solid fa-arrow-trend-up" aria-hidden="true"></i></span>
                <span>
                    <span class="algo-brand-title">AlgoTrade Beta</span>
                    <span class="algo-brand-subtitle">EMA Pullback Strategy</span>
                </span>
            </a>
            <span class="algo-status {status_class}">
                <i class="fa-solid {status_icon}" aria-hidden="true"></i>{status_label}
            </span>
        </div>
        <div class="algo-nav-bottom">
            <div class="algo-nav-links">{nav_links}</div>
        </div>
    </nav>
    """
)

# ─────────────────────────────────────────────────────────────────────────────
# Page content
# ─────────────────────────────────────────────────────────────────────────────
_page_map = {slug: mod for slug, _, _, mod in _NAV}
active_page = importlib.reload(_page_map[st.session_state.page])
active_page.render()
