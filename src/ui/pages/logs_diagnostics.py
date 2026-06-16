"""
Logs & Diagnostics page — live log tail + system info.
"""
from __future__ import annotations

import os
import platform
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

import streamlit as st

from src.core.log_maintenance import collect_old_logs, purge_logs

_REPO_ROOT = Path(__file__).resolve().parents[3]
_LOG_DIR  = Path("logs")
_MAX_LINES = 500


def _human_bytes(num: int) -> str:
    value = float(num)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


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


def _render_log_maintenance() -> None:
    st.markdown("##### Log Maintenance")
    today = date.today()
    targets = collect_old_logs(_REPO_ROOT, today)
    total_bytes = sum(t.size_bytes for t in targets)

    info_col, btn_col = st.columns([3, 1])
    with info_col:
        if targets:
            st.caption(
                f"**{len(targets)}** item(s) older than today ({today.isoformat()}) · "
                f"**{_human_bytes(total_bytes)}** reclaimable. "
                "Today's logs and any running session are kept."
            )
        else:
            st.caption(f"No logs older than today ({today.isoformat()}). Nothing to clean.")
    with btn_col:
        clear = st.button(
            "  Clear old logs",
            type="secondary",
            disabled=not targets,
            help="Delete rotated logs, live audit folders, and live session folders dated before today.",
        )

    if targets:
        with st.expander(f"Preview — {len(targets)} item(s) to delete"):
            for t in targets:
                kind = "📁" if t.is_dir else "📄"
                st.text(f"{kind} [{t.label}] {t.path}  ·  {_human_bytes(t.size_bytes)}")

    if clear:
        result = purge_logs(targets)
        if result["count"]:
            st.success(
                f"Removed {result['count']} item(s), freed {_human_bytes(result['freed_bytes'])}."
            )
        if result["errors"]:
            st.error("Some items could not be removed:")
            for err in result["errors"]:
                st.text(err)
        st.rerun()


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

    # ── Log maintenance ───────────────────────────────────────────────────────
    st.divider()
    _render_log_maintenance()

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
