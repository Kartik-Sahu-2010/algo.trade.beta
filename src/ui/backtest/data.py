"""Data-source and instrument helpers for the Backtest UI."""
from __future__ import annotations

import os
from datetime import date
from pathlib import Path

import streamlit as st


POPULAR_STOCKS: list[str] = [
    "NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY",
    "RELIANCE", "TCS", "INFY", "HDFCBANK", "ICICIBANK", "HINDUNILVR",
    "SBIN", "WIPRO", "BHARTIARTL", "AXISBANK", "KOTAKBANK", "LT",
    "ITC", "BAJFINANCE", "ADANIENT", "TATAMOTORS", "MARUTI", "SUNPHARMA",
    "ULTRACEMCO", "NESTLEIND", "POWERGRID", "NTPC", "ONGC", "COALINDIA",
    "TITAN", "BAJAJFINSV", "M&M", "ASIANPAINT", "DIVISLAB", "DRREDDY",
    "TECHM", "HCLTECH", "LTIM", "GRASIM", "HEROMOTOCO", "EICHERMOT",
    "CIPLA", "BPCL", "TATASTEEL", "JSWSTEEL", "HINDALCO", "VEDL",
    "ADANIPORTS", "ADANIGREEN", "ADANIPOWER", "INDUSINDBK", "BAJAJ-AUTO",
    "APOLLOHOSP", "BRITANNIA", "DMART", "IRCTC", "PIDILITIND", "TATAPOWER",
    "ZOMATO", "PAYTM", "NYKAA", "POLICYBZR",
]
TIMEFRAMES = ["minute", "3minute", "5minute", "15minute", "30minute", "60minute"]
OPTION_UNDERLYINGS = ["NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY"]


def kite_credentials() -> tuple[str, str]:
    api_key = st.session_state.get("kite_api_key") or os.environ.get("KITE_API_KEY", "")
    access_token = st.session_state.get("kite_access_token") or os.environ.get("KITE_ACCESS_TOKEN", "")
    env_path = Path(".env")
    if env_path.exists() and (not api_key or not access_token):
        for line in env_path.read_text().splitlines():
            line = line.strip()
            if "=" in line and not line.startswith("#"):
                key, _, value = line.partition("=")
                key, value = key.strip(), value.strip()
                if key == "KITE_API_KEY" and not api_key:
                    api_key = value
                if key == "KITE_ACCESS_TOKEN" and not access_token:
                    access_token = value
    return api_key, access_token


def raw_kite():
    try:
        from kiteconnect import KiteConnect  # type: ignore
    except ImportError:
        return None
    api_key, access_token = kite_credentials()
    if not api_key or not access_token:
        return None
    kite = KiteConnect(api_key=api_key)
    kite.set_access_token(access_token)
    return kite


def fetch_nfo_instruments(underlying: str):
    cache_key = f"_nfo_instr_{underlying}"
    if cache_key in st.session_state:
        return st.session_state[cache_key]
    kite = raw_kite()
    if kite is None:
        return None
    try:
        import pandas as pd
        instruments = pd.DataFrame(kite.instruments("NFO"))
        mask = (instruments["name"] == underlying) & instruments["instrument_type"].isin(["CE", "PE"])
        df = instruments[mask].copy()
        df["expiry_date"] = pd.to_datetime(df["expiry"]).dt.date
        df["strike"] = df["strike"].astype(float)
        st.session_state[cache_key] = df
        return df
    except Exception:
        return None


def fetch_nfo_expiries(underlying: str) -> list[date]:
    df = fetch_nfo_instruments(underlying)
    if df is None or df.empty:
        return []
    return sorted(df["expiry_date"].unique().tolist())


def fetch_nfo_strikes(underlying: str, expiry: date) -> list[int]:
    df = fetch_nfo_instruments(underlying)
    if df is None or df.empty:
        return []
    filtered = df[df["expiry_date"] == expiry]
    return sorted(filtered["strike"].dropna().unique().astype(int).tolist())


def get_nfo_lot_size(underlying: str, expiry: date) -> int:
    df = fetch_nfo_instruments(underlying)
    if df is None or df.empty:
        return 1
    filtered = df[df["expiry_date"] == expiry]
    if filtered.empty:
        return 1
    return int(filtered.iloc[0]["lot_size"])


def resolve_nfo_token(underlying: str, expiry: date, strike: float, opt_type: str) -> int | None:
    df = fetch_nfo_instruments(underlying)
    if df is None or df.empty:
        return None
    mask = (
        (df["instrument_type"] == opt_type)
        & (df["strike"] == float(strike))
        & (df["expiry_date"] == expiry)
    )
    matches = df[mask]
    if matches.empty:
        return None
    return int(matches.iloc[0]["instrument_token"])


def resolve_nfo_tradingsymbol(underlying: str, expiry: date, strike: float, opt_type: str) -> str | None:
    df = fetch_nfo_instruments(underlying)
    if df is None or df.empty:
        return None
    mask = (
        (df["instrument_type"] == opt_type)
        & (df["strike"] == float(strike))
        & (df["expiry_date"] == expiry)
    )
    matches = df[mask]
    if matches.empty:
        return None
    return str(matches.iloc[0]["tradingsymbol"])


def load_from_kite(
    symbol: str,
    exchange: str,
    instrument_token: int,
    from_date: date,
    to_date: date,
    interval: str,
) -> object | None:
    from src.data.cache import DataCache
    from src.data.kite_data_provider import KiteDataProvider

    api_key, access_token = kite_credentials()
    if not api_key or not access_token:
        st.error(
            "Kite credentials not found.  \n"
            "Go to **Kite Auth** in the sidebar, log in, and come back."
        )
        return None

    try:
        provider = KiteDataProvider(api_key, access_token, cache=DataCache("data/cache"))
    except Exception as exc:
        st.error(f"Could not initialise Kite provider: {exc}")
        return None

    if instrument_token == 0:
        resolved = provider.get_instrument_token(symbol, exchange)
        if resolved is None:
            st.error(f"Symbol **{symbol}** not found on {exchange}. Check the name and try again.")
            return None
        instrument_token = resolved

    with st.status(f"Downloading {symbol} from Kite...", expanded=True) as status:
        st.write(f"Token: `{instrument_token}` - Interval: `{interval}` - {from_date} -> {to_date}")
        try:
            df = provider.get_historical_candles(instrument_token, from_date, to_date, interval)
        except Exception as exc:
            st.error(f"Download failed: {exc}")
            return None
        if df.empty:
            st.warning("No data returned. Check symbol, date range, and Kite session.")
            return None
        st.write(f"Downloaded **{len(df):,} candles**")
        status.update(label="Data ready", state="complete")
    return df


def load_from_csv(csv_path: str, from_date: date, to_date: date, interval: str) -> object | None:
    from src.data.csv_data_provider import CsvDataProvider

    try:
        provider = CsvDataProvider(csv_path)
        return provider.get_historical_candles(0, from_date, to_date, interval)
    except Exception as exc:
        st.error(f"CSV load failed: {exc}")
        return None
