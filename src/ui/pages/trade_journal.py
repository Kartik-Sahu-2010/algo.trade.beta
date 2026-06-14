"""
Trade Journal — manual entries stored in SQLite + CSV upload analysis.
"""
from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

import pandas as pd
import streamlit as st

from src.data import persistence as _db
from src.ui.components.tables import render_trade_table


# ── helpers ───────────────────────────────────────────────────────────────────

def _parse_pnl(series: pd.Series) -> pd.Series:
    return pd.to_numeric(
        series.astype(str)
        .str.replace("₹", "", regex=False)
        .str.replace(",", "", regex=False),
        errors="coerce",
    )


def _star_html(n: int) -> str:
    full = "".join("<i class='fa-solid fa-star'></i>" for _ in range(n))
    empty = "".join("<i class='fa-regular fa-star'></i>" for _ in range(5 - n))
    return f"<span style='color:#f59e0b;letter-spacing:1px'>{full}{empty}</span>"


def _pnl_color(val: float | None) -> str:
    if val is None:
        return ""
    return "color:#28a745;font-weight:600" if val >= 0 else "color:#dc3545;font-weight:600"


# ── sub-pages ─────────────────────────────────────────────────────────────────

def _tab_entries() -> None:
    """Show all stored journal entries."""
    _db.init_db()
    entries = _db.load_journal_entries()

    if not entries:
        st.info("No journal entries yet. Use **Add Entry** to log your first trade.")
        return

    # Quick summary strip
    df = pd.DataFrame(entries)
    pnl_col = pd.to_numeric(df["pnl"], errors="coerce")
    wins  = int((pnl_col > 0).sum())
    loss  = int((pnl_col <= 0).sum())
    total = float(pnl_col.sum())
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Entries",   len(entries))
    c2.metric("Total PnL", f"₹{total:,.0f}")
    c3.metric("Wins",      wins)
    c4.metric("Losses",    loss)

    st.divider()

    # Filter bar
    fa, fb, fc = st.columns([2, 2, 2])
    with fa:
        sym_filter = st.text_input("Filter symbol", placeholder="NIFTY…", key="_jf_sym")
    with fb:
        reason_opts = ["All"] + sorted(df["exit_reason"].dropna().unique().tolist())
        reason_filter = st.selectbox("Exit reason", reason_opts, key="_jf_reason")
    with fc:
        tags_filter = st.text_input("Filter tag", placeholder="options, breakout…", key="_jf_tag")

    filtered = entries
    if sym_filter:
        filtered = [e for e in filtered if sym_filter.lower() in (e.get("symbol") or "").lower()]
    if reason_filter != "All":
        filtered = [e for e in filtered if e.get("exit_reason") == reason_filter]
    if tags_filter:
        filtered = [e for e in filtered if tags_filter.lower() in (e.get("tags") or "").lower()]

    if not filtered:
        st.warning("No entries match the current filters.")
        return

    for entry in filtered:
        pnl = entry.get("pnl")
        pnl_str = f"₹{pnl:,.0f}" if pnl is not None else "—"
        pnl_color = "#28a745" if (pnl or 0) >= 0 else "#dc3545"
        rating_html = _star_html(entry.get("rating") or 3)
        tags_str = entry.get("tags") or ""
        reason = entry.get("exit_reason") or "—"

        with st.container(border=True):
            h1, h2, h3, h4 = st.columns([3, 2, 2, 1])
            with h1:
                st.markdown(
                    f"**{entry.get('symbol','?')}** · "
                    f"{entry.get('trade_date','?')} · "
                    f"{entry.get('trade_type','LONG')}"
                )
                if tags_str:
                    for tag in [t.strip() for t in tags_str.split(",") if t.strip()]:
                        st.markdown(
                            f'<span style="background:rgba(0,100,255,0.1);'
                            f'border-radius:20px;padding:1px 8px;font-size:0.75rem">{tag}</span> ',
                            unsafe_allow_html=True,
                        )
            with h2:
                st.markdown(
                    f"<span style='{_pnl_color(pnl)};font-size:1.1rem'>{pnl_str}</span>",
                    unsafe_allow_html=True,
                )
                st.caption(f"Reason: {reason}")
            with h3:
                entry_p = entry.get("entry_price")
                exit_p  = entry.get("exit_price")
                if entry_p:
                    st.caption(f"Entry: {entry_p:.2f}  Exit: {exit_p:.2f if exit_p else '—'}")
                st.markdown(f"<span title='Rating'>{rating_html}</span>", unsafe_allow_html=True)
            with h4:
                if st.button("Edit", key=f"_jedit_{entry['id']}"):
                    st.session_state["_j_edit_id"] = entry["id"]
                    st.rerun()
                if st.button("Del", key=f"_jdel_{entry['id']}"):
                    _db.delete_journal_entry(entry["id"])
                    st.rerun()

            # Expandable details
            with st.expander("Details"):
                d1, d2 = st.columns(2)
                with d1:
                    if entry.get("setup"):
                        st.markdown(f"**Setup:** {entry['setup']}")
                    if entry.get("pre_analysis"):
                        st.markdown(f"**Pre-trade analysis:** {entry['pre_analysis']}")
                    if entry.get("emotions"):
                        st.markdown(f"**Emotions:** {entry['emotions']}")
                with d2:
                    if entry.get("mistakes"):
                        st.markdown(f"**Mistakes:** {entry['mistakes']}")
                    if entry.get("lessons"):
                        st.markdown(f"**Lessons:** {entry['lessons']}")
                    if entry.get("notes"):
                        st.markdown(f"**Notes:** {entry['notes']}")


def _entry_form(prefill: dict | None = None) -> None:
    """Add / Edit journal entry form."""
    is_edit = prefill is not None
    heading = f"Edit Entry #{prefill['id']}" if is_edit else "New Journal Entry"
    st.markdown(f"##### {heading}")

    def _v(key, default=None):
        return prefill.get(key, default) if prefill else default

    with st.form("journal_form", clear_on_submit=True):
        # ── Trade Info ───────────────────────────────────────────────
        st.markdown("**Trade Details**")
        r1a, r1b, r1c = st.columns(3)
        with r1a:
            j_date = st.date_input("Date", value=date.fromisoformat(_v("trade_date", str(date.today()))))
        with r1b:
            j_symbol = st.text_input("Symbol", value=_v("symbol", ""), placeholder="NIFTY")
        with r1c:
            j_trade_type = st.radio(
                "Direction", ["LONG", "SHORT"], horizontal=True,
                index=0 if _v("trade_type", "LONG") == "LONG" else 1,
            )

        r2a, r2b, r2c, r2d = st.columns(4)
        with r2a:
            j_entry = st.number_input("Entry Price", value=float(_v("entry_price") or 0.0), min_value=0.0, step=0.5)
        with r2b:
            j_exit = st.number_input("Exit Price",  value=float(_v("exit_price")  or 0.0), min_value=0.0, step=0.5)
        with r2c:
            j_qty = st.number_input("Quantity", value=int(_v("qty") or 1), min_value=1, step=1)
        with r2d:
            j_reason = st.selectbox(
                "Exit Reason",
                ["TARGET", "STOP_LOSS", "FORCE_EXIT", "MANUAL", "OTHER"],
                index=["TARGET", "STOP_LOSS", "FORCE_EXIT", "MANUAL", "OTHER"].index(
                    _v("exit_reason", "TARGET")
                ) if _v("exit_reason") in ["TARGET", "STOP_LOSS", "FORCE_EXIT", "MANUAL", "OTHER"] else 0,
            )

        # Auto PnL
        if j_entry > 0 and j_exit > 0:
            raw_pnl = (j_exit - j_entry) * j_qty * (1 if j_trade_type == "LONG" else -1)
            st.caption(
                f"Computed PnL: "
                f"{'**₹{:.0f}**'.format(raw_pnl) if raw_pnl >= 0 else '**-₹{:.0f}**'.format(abs(raw_pnl))}"
            )
        else:
            raw_pnl = float(_v("pnl") or 0.0)

        st.divider()
        # ── Analysis ─────────────────────────────────────────────────
        st.markdown("**Trade Analysis**")
        j_setup = st.text_area(
            "Setup Description",
            value=_v("setup", ""),
            placeholder="Describe the setup — e.g. EMA pullback with clean uptrend, entered after close > pullback_high",
            height=80,
        )
        j_pre = st.text_area(
            "Pre-trade Analysis",
            value=_v("pre_analysis", ""),
            placeholder="What did you see? Why did you take this trade?",
            height=80,
        )

        pa, pb = st.columns(2)
        with pa:
            j_emotions = st.text_area(
                "Emotions / Mindset",
                value=_v("emotions", ""),
                placeholder="Confident, anxious, FOMO, calm…",
                height=80,
            )
            j_execution = st.text_area(
                "Execution Quality",
                value=_v("execution", ""),
                placeholder="Did you follow the plan? Entry/exit timing?",
                height=80,
            )
        with pb:
            j_mistakes = st.text_area(
                "Mistakes",
                value=_v("mistakes", ""),
                placeholder="What went wrong? What would you do differently?",
                height=80,
            )
            j_lessons = st.text_area(
                "Key Lessons",
                value=_v("lessons", ""),
                placeholder="What did you learn from this trade?",
                height=80,
            )

        st.divider()
        # ── Meta ─────────────────────────────────────────────────────
        st.markdown("**Meta**")
        mc, md, me = st.columns([2, 2, 3])
        with mc:
            j_rating = st.slider(
                "Execution Rating", 1, 5, value=int(_v("rating") or 3),
                help="1 = poor execution, 5 = perfect",
            )
            st.markdown(_star_html(j_rating), unsafe_allow_html=True)
        with md:
            j_tags = st.text_input(
                "Tags (comma-separated)",
                value=_v("tags", ""),
                placeholder="options, breakout, good-setup",
            )
        with me:
            j_notes = st.text_area(
                "Additional Notes",
                value=_v("notes", ""),
                placeholder="Screenshots, links, context…",
                height=80,
            )

        submitted = st.form_submit_button(
            "\uf0c7  Save Entry" if is_edit else "\uf067  Add to Journal",
            type="primary", width="stretch",
        )

    if submitted:
        entry_data = {
            "trade_date":  str(j_date),
            "symbol":      j_symbol.upper().strip(),
            "trade_type":  j_trade_type,
            "entry_price": j_entry if j_entry > 0 else None,
            "exit_price":  j_exit  if j_exit  > 0 else None,
            "qty":         j_qty,
            "pnl":         raw_pnl if (j_entry > 0 and j_exit > 0) else None,
            "exit_reason": j_reason,
            "setup":       j_setup,
            "pre_analysis": j_pre,
            "emotions":    j_emotions,
            "execution":   j_execution,
            "mistakes":    j_mistakes,
            "lessons":     j_lessons,
            "rating":      j_rating,
            "tags":        j_tags,
            "notes":       j_notes,
        }
        if is_edit:
            _db.update_journal_entry(prefill["id"], entry_data)
            st.session_state.pop("_j_edit_id", None)
            st.success("Entry updated.")
        else:
            _db.save_journal_entry(entry_data)
            st.success("Entry saved to journal.")
        st.rerun()


def _tab_add() -> None:
    # If edit mode is active, show the edit form instead
    edit_id = st.session_state.get("_j_edit_id")
    if edit_id:
        prefill = _db.load_journal_entry(edit_id)
        if prefill:
            if st.button("← Cancel edit"):
                st.session_state.pop("_j_edit_id", None)
                st.rerun()
            _entry_form(prefill)
            return
    _entry_form()


def _tab_csv() -> None:
    """CSV upload analysis (existing feature)."""
    with st.container(border=True):
        uploaded = st.file_uploader(
            "Drop a trade CSV exported from the Backtest page",
            type=["csv"],
            label_visibility="collapsed",
        )
        if uploaded is None:
            st.markdown(
                "<div style='text-align:center;padding:12px 0;color:#8a8a8a;font-size:0.9rem'>"
                "<i class='fa-solid fa-folder-open' aria-hidden='true'></i> "
                "Drag & drop a trade CSV from the Backtest page"
                "</div>",
                unsafe_allow_html=True,
            )
            return

    trades_df = pd.read_csv(uploaded)
    if trades_df.empty:
        st.warning("File has no rows.")
        return

    has_pnl  = "pnl" in trades_df.columns
    pnl_vals = _parse_pnl(trades_df["pnl"]) if has_pnl else pd.Series(dtype=float)
    wins     = int((pnl_vals > 0).sum()) if has_pnl else 0
    losses   = int((pnl_vals <= 0).sum()) if has_pnl else 0
    total    = float(pnl_vals.sum()) if has_pnl else 0.0
    win_rate = wins / max(len(pnl_vals.dropna()), 1) * 100
    avg_win  = float(pnl_vals[pnl_vals > 0].mean()) if wins else 0.0
    avg_loss = float(pnl_vals[pnl_vals <= 0].mean()) if losses else 0.0
    gross_p  = float(pnl_vals[pnl_vals > 0].sum()) if wins else 0.0
    gross_l  = float(pnl_vals[pnl_vals <= 0].sum()) if losses else 0.0
    pf       = abs(gross_p / gross_l) if gross_l != 0 else float("inf")

    c1, c2, c3, c4, c5, c6 = st.columns(6)
    c1.metric("Trades",        len(trades_df))
    c2.metric("Total PnL",     f"₹{total:,.0f}")
    c3.metric("Win Rate",      f"{win_rate:.1f}%")
    c4.metric("Profit Factor", f"{pf:.2f}" if pf != float("inf") else "∞")
    c5.metric("Avg Win",       f"₹{avg_win:,.0f}")
    c6.metric("Avg Loss",      f"₹{avg_loss:,.0f}")

    st.divider()
    tab_t, tab_c, tab_d = st.tabs([
        "\uf03a  Trades", "\uf201  Equity", "\uf080  Distribution"
    ])

    with tab_t:
        render_trade_table(trades_df)
        st.download_button("\uf019  Download CSV", trades_df.to_csv(index=False),
                           "trade_journal.csv", "text/csv")

    with tab_c:
        if has_pnl and not pnl_vals.dropna().empty:
            import plotly.graph_objects as go
            from plotly.subplots import make_subplots
            equity = pnl_vals.dropna().cumsum().reset_index(drop=True)
            dd     = equity - equity.cummax()
            fig = make_subplots(rows=2, cols=1, row_heights=[0.65, 0.35],
                                shared_xaxes=True, vertical_spacing=0.06)
            clr = "#28a745" if total >= 0 else "#dc3545"
            fig.add_trace(go.Scatter(y=equity.tolist(), mode="lines", name="Equity",
                                     line=dict(color=clr, width=2),
                                     fill="tozeroy",
                                     fillcolor=f"rgba({'40,167,69' if total>=0 else '220,53,69'},0.08)"),
                          row=1, col=1)
            fig.add_trace(go.Scatter(y=dd.tolist(), mode="lines", name="Drawdown",
                                     line=dict(color="#dc3545", width=1.5),
                                     fill="tozeroy", fillcolor="rgba(220,53,69,0.1)"),
                          row=2, col=1)
            fig.update_layout(height=420, showlegend=False,
                              margin=dict(l=0,r=0,t=10,b=0),
                              paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)")
            fig.update_yaxes(gridcolor="rgba(128,128,128,0.1)")
            st.plotly_chart(fig, use_container_width=True)

    with tab_d:
        ca2, cb2 = st.columns(2)
        if "exit_reason" in trades_df.columns:
            with ca2:
                import plotly.express as px
                dist = trades_df["exit_reason"].value_counts()
                fig2 = px.pie(values=dist.values, names=dist.index,
                              color_discrete_sequence=["#28a745","#dc3545","#ffc107","#0d6efd"])
                fig2.update_layout(margin=dict(l=0,r=0,t=10,b=0), height=260,
                                   paper_bgcolor="rgba(0,0,0,0)")
                st.plotly_chart(fig2, use_container_width=True)
        if has_pnl and not pnl_vals.dropna().empty:
            with cb2:
                import plotly.graph_objects as go
                fig3 = go.Figure(go.Histogram(
                    x=pnl_vals.dropna().tolist(), nbinsx=20,
                    marker_color=["#28a745" if v>=0 else "#dc3545" for v in pnl_vals.dropna()],
                    opacity=0.8))
                fig3.update_layout(bargap=0.05, height=260,
                                   margin=dict(l=0,r=0,t=10,b=0),
                                   paper_bgcolor="rgba(0,0,0,0)",
                                   plot_bgcolor="rgba(0,0,0,0)",
                                   xaxis_title="PnL (₹)")
                st.plotly_chart(fig3, use_container_width=True)


# ── page entry ────────────────────────────────────────────────────────────────

def render() -> None:
    st.title("Trade Journal")
    st.caption("Log, review, and learn from every trade.")

    tab_log, tab_add, tab_csv = st.tabs(
        ["\uf02d  Journal", "\uf067  Add Entry", "\uf07c  CSV Analysis"]
    )

    with tab_log:
        _tab_entries()

    with tab_add:
        _tab_add()

    with tab_csv:
        _tab_csv()
