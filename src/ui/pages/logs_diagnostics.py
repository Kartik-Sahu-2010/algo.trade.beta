"""
Logs & Diagnostics page — live log tail + system info.
"""
from __future__ import annotations

import os
import platform
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

import streamlit as st

_LOG_DIR  = Path("logs")
_MAX_LINES = 500


def _latest_log_file() -> Path | None:
    if not _LOG_DIR.exists():
        return None
    logs = sorted(_LOG_DIR.glob("algo_trade*.log"), reverse=True)
    return logs[0] if logs else None


def _read_tail(path: Path, n: int) -> list[str]:
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        lines = f.readlines()
    return lines[-n:]


def _level_badge(line: str) -> tuple[str, str]:
    """Return (level_label, css_color) for a log line."""
    if "CRITICAL" in line or "ERROR" in line:
        return "ERR", "#dc3545"
    if "WARNING" in line:
        return "WRN", "#ffc107"
    if "SUCCESS" in line:
        return "OK", "#28a745"
    if "DEBUG" in line:
        return "DBG", "#6c757d"
    return "INF", "#0d6efd"


def _lines_to_html(lines: list[str]) -> str:
    """Render log lines as color-coded HTML."""
    parts = []
    for line in lines:
        label, color = _level_badge(line)
        escaped = (
            line.rstrip()
            .replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
        )
        parts.append(
            f'<div style="display:flex;gap:8px;padding:1px 0;font-size:0.8rem;'
            f'font-family:monospace;line-height:1.5">'
            f'<span style="color:{color};font-weight:700;min-width:28px">{label}</span>'
            f'<span style="color:#ccc">{escaped}</span>'
            f"</div>"
        )
    return "\n".join(parts)


def render() -> None:
    st.title("Logs & Diagnostics")

    log_path = _latest_log_file()

    # ── Controls row ──────────────────────────────────────────────────────────
    ctrl1, ctrl2, ctrl3, ctrl4 = st.columns([2, 1, 1, 1])
    with ctrl1:
        search = st.text_input(
            "Search", placeholder="symbol / trade_id / keyword…",
            label_visibility="collapsed",
        )
    with ctrl2:
        level_filter = st.selectbox(
            "Level",
            ["ALL", "DEBUG", "INFO", "WARNING", "ERROR"],
            label_visibility="collapsed",
        )
    with ctrl3:
        n_lines = st.number_input(
            "Lines", min_value=20, max_value=2000, value=200, step=50,
            label_visibility="collapsed",
        )
    with ctrl4:
        auto_refresh = st.toggle("Auto-refresh", value=False)

    if auto_refresh:
        import time
        time.sleep(5)
        st.rerun()

    if log_path is None:
        st.info(
            "No log file found in `logs/`.  \n"
            "Run a backtest or start the live monitor to generate logs.",
        )
    else:
        # ── Log viewer ─────────────────────────────────────────────────────────
        lines = _read_tail(log_path, int(n_lines))

        if level_filter != "ALL":
            lines = [l for l in lines if level_filter in l]
        if search:
            lines = [l for l in lines if search.lower() in l.lower()]

        cap1, cap2 = st.columns([6, 1])
        with cap1:
            st.caption(f"`{log_path}` · {len(lines)} lines shown")
        with cap2:
            st.download_button(
                "\uf019  Download",
                data=log_path.read_bytes(),
                file_name=log_path.name,
                mime="text/plain",
            )

        if lines:
            html = _lines_to_html(lines)
            st.markdown(
                f"""
<div style="background:#0f1117;border-radius:8px;padding:14px 16px;
     max-height:500px;overflow-y:auto;border:1px solid rgba(255,255,255,0.08)">
{html}
</div>
""",
                unsafe_allow_html=True,
            )
        else:
            st.info("No log lines match the current filter.")

    # ── System info ───────────────────────────────────────────────────────────
    st.divider()
    st.markdown("##### System")
    s1, s2, s3, s4 = st.columns(4)
    s1.metric("Python",   platform.python_version())
    s2.metric("Platform", platform.system())
    s3.metric(
        "Log Size",
        f"{log_path.stat().st_size // 1024} KB" if log_path and log_path.exists() else "—",
    )
    s4.metric("Log Level", os.environ.get("LOG_LEVEL", "DEBUG"))

    with st.expander("Environment"):
        env_vars = {
            "LOG_LEVEL":           os.environ.get("LOG_LEVEL", "DEBUG"),
            "LOG_FILE":            os.environ.get("LOG_FILE", "logs/algo_trade.log"),
            "ENABLE_LIVE_TRADING": os.environ.get("ENABLE_LIVE_TRADING", "false"),
            "DEFAULT_MODE":        os.environ.get("DEFAULT_MODE", "BACKTEST"),
            "KITE_API_KEY":        (os.environ.get("KITE_API_KEY") or "")[:4] + "••••" if os.environ.get("KITE_API_KEY") else "not set",
        }
        for k, v in env_vars.items():
            st.code(f"{k}={v}", language="bash")
