"""
Kite Connect Authentication — manual browser-based OAuth flow.

1. Local callback server starts on port 9000
2. User clicks the Kite login link → browser opens Kite's login page
3. Kite redirects to http://localhost:9000/callback?request_token=XXX
4. App exchanges request_token -> access_token and writes it to .env
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from dotenv import load_dotenv
load_dotenv(override=True)

import streamlit as st

from src.auth import kite_callback_server as cb_server
from src.core.logger import get_logger

logger = get_logger(__name__)

_ENV_PATH = Path(".env")
_TIMEOUT_SECONDS = 120


def _write_env(updates: dict) -> None:
    lines = _ENV_PATH.read_text().splitlines() if _ENV_PATH.exists() else []
    written: set[str] = set()
    new_lines = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            k = stripped.partition("=")[0].strip()
            if k in updates:
                new_lines.append(f"{k}={updates[k]}")
                written.add(k)
                continue
        new_lines.append(line)
    for k, v in updates.items():
        if k not in written:
            new_lines.append(f"{k}={v}")
    _ENV_PATH.write_text("\n".join(new_lines) + "\n")


def _exchange_token(api_key: str, api_secret: str, request_token: str) -> str:
    from kiteconnect import KiteConnect  # type: ignore
    kite = KiteConnect(api_key=api_key)
    session_data = kite.generate_session(request_token, api_secret=api_secret)
    return session_data["access_token"]


def _test_connection(api_key: str, access_token: str) -> dict:
    from kiteconnect import KiteConnect  # type: ignore
    kite = KiteConnect(api_key=api_key)
    kite.set_access_token(access_token)
    return kite.profile()


def _field_ok(v: str) -> bool:
    return bool(v and v.strip())


def _mask(s: str, show: int = 4) -> str:
    if not s:
        return "—"
    return s[:show] + "•" * max(len(s) - show, 4)


def render() -> None:
    st.title("Kite Connect")
    st.caption("Authenticate with Zerodha to enable live data and order placement.")

    load_dotenv(override=True)
    api_key      = os.environ.get("KITE_API_KEY", "")
    api_secret   = os.environ.get("KITE_API_SECRET", "")
    existing_tok = (
        st.session_state.get("kite_access_token")
        or os.environ.get("KITE_ACCESS_TOKEN", "")
    )

    # ── Step 1 card — credentials ─────────────────────────────────────────────
    key_ok    = _field_ok(api_key)
    secret_ok = _field_ok(api_secret)

    with st.sidebar:
        st.html(
            """
            <div class="sidebar-panel-title">
                <i class="fa-solid fa-key" aria-hidden="true"></i>
                <div>
                    <strong>Kite Controls</strong>
                    <span>Login, verify token</span>
                </div>
            </div>
            """
        )
        st.caption("Use these controls to refresh and verify your Kite session.")

    with st.container(border=True):
        st.markdown("**Step 1 — API Credentials**")
        c1, c2 = st.columns(2)
        with c1:
            if key_ok:
                st.success(f"API Key: `{_mask(api_key)}`")
            else:
                st.error("API Key not set")
        with c2:
            if secret_ok:
                st.success("API Secret: `••••••••`")
            else:
                st.error("API Secret not set")

        if not (key_ok and secret_ok):
            st.info(
                "Open **`.env`** in the project root and fill in:  \n"
                "`KITE_API_KEY=your_key`  \n"
                "`KITE_API_SECRET=your_secret`  \n\n"
                "Get them from [developers.kite.trade](https://developers.kite.trade).",
            )
            return

    # ── Already authenticated ────────────────────────────────────────────────
    if _field_ok(existing_tok) and key_ok:
        with st.container(border=True):
            st.markdown("**Step 2 — Access Token**")
            st.success(f"Token active: `{_mask(existing_tok, 6)}`")

            with st.sidebar:
                if st.button("Verify Connection", type="primary", width="stretch"):
                    with st.spinner("Pinging Kite API…"):
                        try:
                            profile = _test_connection(api_key, existing_tok)
                            st.session_state["kite_verify_profile"] = profile
                            st.session_state.pop("kite_verify_error", None)
                        except Exception as exc:
                            st.session_state["kite_verify_error"] = str(exc)
                            st.session_state.pop("kite_verify_profile", None)
                if st.button("Re-login / Refresh Token", width="stretch"):
                    st.session_state.pop("kite_access_token", None)
                    st.session_state.pop("kite_verify_profile", None)
                    st.session_state.pop("kite_verify_error", None)
                    _write_env({"KITE_ACCESS_TOKEN": ""})
                    st.rerun()

            if st.session_state.get("kite_verify_profile"):
                profile = st.session_state["kite_verify_profile"]
                name  = profile.get("user_name", "?")
                uid   = profile.get("user_id", "?")
                email = profile.get("email", "?")
                broker = profile.get("broker", "?")
                st.markdown(f"""
<div style="background:rgba(40,167,69,0.08);border:1px solid rgba(40,167,69,0.3);
border-radius:8px;padding:12px 16px;margin-top:8px;">
    <div style="font-size:1.05rem;font-weight:700;">{name}</div>
    <div style="font-size:0.82rem;color:#666;margin-top:4px;">
        ID: {uid} &nbsp;·&nbsp; {email} &nbsp;·&nbsp; {broker}
    </div>
</div>
""", unsafe_allow_html=True)
            if st.session_state.get("kite_verify_error"):
                st.error(
                    f"Token invalid or expired: {st.session_state['kite_verify_error']}  \n"
                    "Click **Re-login** to refresh."
                )

        st.markdown("")
        st.info(
            "You're connected. Head to **Backtest** and select **Kite Connect** as the data source.",
        )
        return

    # ── Step 2 — Login flow ───────────────────────────────────────────────────
    with st.container(border=True):
        st.markdown("**Step 2 — Login with Kite**")

        if not st.session_state.get("awaiting_callback"):
            st.markdown(
                "Click the button below — a Kite login tab opens in your browser.  \n"
                "After you log in, the access token is captured here automatically."
            )
            with st.sidebar:
                login_clicked = st.button("Login with Kite", type="primary", width="stretch")
            if login_clicked:
                cb_server.stop()
                cb_server.start()
                cb_server.reset()
                st.session_state["awaiting_callback"] = True
                st.rerun()
            return

        login_url = f"https://kite.trade/connect/login?api_key={api_key}&v=3"
        with st.sidebar:
            st.link_button("Open Kite Login Page", login_url, type="primary", width="stretch")

        steps = st.empty()
        steps.markdown(
            "1. Log in with your Zerodha credentials in the browser tab  \n"
            "2. Return here after login — token is captured automatically  \n"
            f"3. Timeout: **{_TIMEOUT_SECONDS}s**"
        )

        prog = st.progress(0)
        status_ph = st.empty()

        elapsed = 0
        while elapsed < _TIMEOUT_SECONDS:
            if cb_server.is_received():
                break
            pct = int(elapsed / _TIMEOUT_SECONDS * 100)
            prog.progress(pct)
            status_ph.caption(f"Waiting for callback… {elapsed}s / {_TIMEOUT_SECONDS}s")
            time.sleep(1)
            elapsed += 1

        prog.empty()
        status_ph.empty()

    if cb_server.get_error():
        st.error(f"Callback error: {cb_server.get_error()}")
        st.session_state.pop("awaiting_callback", None)
        return

    request_token = cb_server.get_token()
    if not request_token:
        st.warning("Timed out waiting for login. Click **Login with Kite** to try again.")
        st.session_state.pop("awaiting_callback", None)
        return

    with st.spinner("Generating access token…"):
        try:
            access_token = _exchange_token(api_key, api_secret, request_token)
        except Exception as exc:
            st.error(f"Failed to generate access token: {exc}")
            logger.exception("generate_session failed")
            st.session_state.pop("awaiting_callback", None)
            return

    _write_env({"KITE_ACCESS_TOKEN": access_token})
    st.session_state["kite_access_token"] = access_token
    st.session_state["kite_api_key"] = api_key
    st.session_state.pop("awaiting_callback", None)

    st.success("Authenticated! Access token saved to `.env`.")
    st.balloons()
    time.sleep(1)
    st.rerun()
