"""
Fully automated Kite Connect login — no browser, no copy-paste.

Uses requests + pyotp to:
  1. POST user_id + password to Kite login endpoint
  2. POST TOTP code to 2FA endpoint
  3. Follow OAuth redirect to get request_token
  4. Exchange request_token + api_secret → access_token

Credentials come exclusively from environment / .env — never hardcoded.

Usage:
    from src.auth.kite_auto_login import auto_login
    access_token = auto_login(api_key, api_secret, user_id, password, totp_secret)
"""
from __future__ import annotations

import re
from typing import Optional
from urllib.parse import parse_qs, urlparse

import pyotp
import requests

from src.core.logger import get_logger

logger = get_logger(__name__)

_LOGIN_URL   = "https://kite.zerodha.com/api/login"
_TWOFA_URL   = "https://kite.zerodha.com/api/twofa"
_CONNECT_URL = "https://kite.zerodha.com/connect/login"


class KiteAutoLoginError(Exception):
    pass


def auto_login(
    api_key: str,
    api_secret: str,
    user_id: str,
    password: str,
    totp_secret: str,
) -> str:
    """
    Perform the full Kite OAuth flow programmatically.

    Returns
    -------
    str  — a fresh access_token valid for the rest of today.

    Raises
    ------
    KiteAutoLoginError  on any failure (wrong password, expired TOTP, etc.)
    """
    session = requests.Session()
    session.headers.update({
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        ),
        "X-Kite-Version": "3",
        "Referer": "https://kite.zerodha.com/",
    })

    # ── Step 1: Password login ────────────────────────────────────────────────
    logger.info("Kite auto-login: step 1 — password login for user {}", user_id)
    try:
        resp = session.post(
            _LOGIN_URL,
            data={"user_id": user_id.upper(), "password": password},
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        raise KiteAutoLoginError(f"Login request failed: {exc}") from exc

    if data.get("status") != "success":
        msg = data.get("message", data.get("error", "Unknown error"))
        raise KiteAutoLoginError(f"Login failed: {msg}")

    request_id = data["data"].get("request_id")
    twofa_type  = data["data"].get("twofa_type", "totp")
    logger.debug("Login success  request_id={}  twofa_type={}", request_id, twofa_type)

    # ── Step 2: TOTP 2FA ─────────────────────────────────────────────────────
    logger.info("Kite auto-login: step 2 — TOTP 2FA")
    try:
        totp_code = pyotp.TOTP(totp_secret).now()
        logger.debug("Generated TOTP code: {}", totp_code)
        resp2 = session.post(
            _TWOFA_URL,
            data={
                "user_id":     user_id.upper(),
                "request_id":  request_id,
                "twofa_value": totp_code,
                "twofa_type":  twofa_type,
            },
            timeout=15,
        )
        resp2.raise_for_status()
        data2 = resp2.json()
    except Exception as exc:
        raise KiteAutoLoginError(f"2FA request failed: {exc}") from exc

    if data2.get("status") != "success":
        msg = data2.get("message", data2.get("error", "Unknown error"))
        raise KiteAutoLoginError(f"2FA failed: {msg}")

    logger.info("Kite auto-login: step 3 — OAuth connect flow")

    # ── Step 3: OAuth connect → captures request_token from redirect ──────────
    connect_url = f"{_CONNECT_URL}?v=3&api_key={api_key}"
    try:
        resp3 = session.get(connect_url, allow_redirects=True, timeout=15)
    except Exception as exc:
        raise KiteAutoLoginError(f"OAuth connect request failed: {exc}") from exc

    request_token = _extract_token(resp3)
    if not request_token:
        raise KiteAutoLoginError(
            "Could not find request_token in the OAuth redirect chain. "
            "Check that the Redirect URL in your Kite app matches "
            "http://localhost:9000/callback (or wherever the app is configured)."
        )

    logger.info("Kite auto-login: step 4 — generating access token")

    # ── Step 4: Exchange request_token → access_token ─────────────────────────
    try:
        from kiteconnect import KiteConnect  # type: ignore
        kite = KiteConnect(api_key=api_key)
        session_data = kite.generate_session(request_token, api_secret=api_secret)
        access_token = session_data["access_token"]
    except Exception as exc:
        raise KiteAutoLoginError(f"generate_session failed: {exc}") from exc

    logger.info(
        "Kite auto-login complete  user={}  token={}…",
        user_id,
        access_token[:6],
    )
    return access_token


# ── helpers ───────────────────────────────────────────────────────────────────

def _extract_token(response: requests.Response) -> Optional[str]:
    """
    Search the full redirect history for a request_token query param.
    Kite may redirect to the developer's callback URL at any point in the chain.
    """
    urls_to_check = [r.url for r in response.history] + [response.url]
    for url in reversed(urls_to_check):
        params = parse_qs(urlparse(url).query)
        if "request_token" in params:
            return params["request_token"][0]

    # Fallback: search response body (some flows embed token in HTML)
    body = response.text
    match = re.search(r"request_token=([A-Za-z0-9]+)", body)
    if match:
        return match.group(1)

    return None


def credentials_from_env() -> dict:
    """Load Kite API credentials from environment (after dotenv load)."""
    import os
    return {
        "api_key":    os.environ.get("KITE_API_KEY", ""),
        "api_secret": os.environ.get("KITE_API_SECRET", ""),
    }
