"""
Discover cached NIFTY option contracts and map instrument tokens to
human-readable strike / option-type / expiry metadata.

The minute-level parquet cache files are named ``{token}_{interval}_{hash}.parquet``
and carry no symbol information. To label them we resolve the Kite NFO
instrument dump once and persist a compact map to disk
(``data/cache/nfo_instrument_map.parquet``) so the ML Lab keeps working
offline after the first successful resolution.

If neither the persisted map nor live Kite credentials are available we fall
back to a heuristic: any cached contract that is *not* the NIFTY index and has
option-scale prices with non-zero open interest is treated as an (unlabelled)
option series. The ML pipeline only needs the price series; the strike/type
labels are purely cosmetic for the UI.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Optional

import pandas as pd

from src.core.logger import get_logger

logger = get_logger(__name__)

CACHE_DIR = Path("data/cache")
INSTRUMENT_MAP_PATH = CACHE_DIR / "nfo_instrument_map.parquet"
INDEX_TOKEN = 256265  # NIFTY 50 spot index — excluded from option universe

_FILENAME_RE = re.compile(r"^(\d+)_([a-z0-9]+)_[0-9a-f]+\.parquet$")


@dataclass(frozen=True)
class OptionContract:
    """One cached option contract available for ML training."""

    token: int
    path: Path
    interval: str
    underlying: str
    strike: Optional[float]
    option_type: Optional[str]  # "CE" | "PE" | None
    expiry: Optional[date]
    rows: int
    n_days: int
    median_price: float

    @property
    def label(self) -> str:
        if self.strike is not None and self.option_type:
            exp = self.expiry.strftime("%d%b").upper() if self.expiry else ""
            return f"{self.underlying} {int(self.strike)} {self.option_type} {exp}".strip()
        return f"TOKEN {self.token}"


# ──────────────────────────────────────────────────────────────────────────────
# Credentials (mirrors the existing UI pattern without importing streamlit)
# ──────────────────────────────────────────────────────────────────────────────
def _kite_credentials() -> tuple[str, str]:
    api_key = os.environ.get("KITE_API_KEY", "")
    access_token = os.environ.get("KITE_ACCESS_TOKEN", "")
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


# ──────────────────────────────────────────────────────────────────────────────
# Instrument map (token -> strike/type/expiry)
# ──────────────────────────────────────────────────────────────────────────────
def build_instrument_map(
    underlying: str = "NIFTY",
    *,
    force_refresh: bool = False,
) -> pd.DataFrame:
    """
    Return a DataFrame[instrument_token, tradingsymbol, name, strike,
    instrument_type, expiry] for NFO options of ``underlying``.

    Loads the persisted map when present; otherwise queries Kite (NFO dump)
    and persists the result. Returns an empty DataFrame when neither source
    is available.
    """
    cols = ["instrument_token", "tradingsymbol", "name", "strike", "instrument_type", "expiry"]

    if INSTRUMENT_MAP_PATH.exists() and not force_refresh:
        try:
            cached = pd.read_parquet(INSTRUMENT_MAP_PATH)
            if not cached.empty:
                return cached[cached["name"] == underlying].copy()
        except Exception as exc:  # pragma: no cover - corrupt cache
            logger.warning("Could not read instrument map: {}", exc)

    api_key, access_token = _kite_credentials()
    if not api_key or not access_token:
        logger.info("No Kite credentials — instrument map unavailable (offline labels).")
        return pd.DataFrame(columns=cols)

    try:
        from kiteconnect import KiteConnect  # type: ignore

        kite = KiteConnect(api_key=api_key)
        kite.set_access_token(access_token)
        raw = pd.DataFrame(kite.instruments("NFO"))
    except Exception as exc:
        logger.warning("Kite NFO instrument fetch failed: {}", exc)
        return pd.DataFrame(columns=cols)

    opts = raw[raw["instrument_type"].isin(["CE", "PE"])].copy()
    opts["expiry"] = pd.to_datetime(opts["expiry"], errors="coerce").dt.date
    opts["strike"] = pd.to_numeric(opts["strike"], errors="coerce")
    keep = opts[cols].copy()

    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        keep.to_parquet(INSTRUMENT_MAP_PATH, index=False)
        logger.info("Persisted NFO instrument map: {} rows", len(keep))
    except Exception as exc:  # pragma: no cover
        logger.warning("Could not persist instrument map: {}", exc)

    return keep[keep["name"] == underlying].copy()


# ──────────────────────────────────────────────────────────────────────────────
# Contract discovery
# ──────────────────────────────────────────────────────────────────────────────
def _scan_cache_files(interval: str) -> list[tuple[int, Path]]:
    out: list[tuple[int, Path]] = []
    if not CACHE_DIR.exists():
        return out
    for path in sorted(CACHE_DIR.glob(f"*_{interval}_*.parquet")):
        match = _FILENAME_RE.match(path.name)
        if not match:
            continue
        token = int(match.group(1))
        if match.group(2) != interval:
            continue
        out.append((token, path))
    return out


def discover_option_contracts(
    *,
    underlying: str = "NIFTY",
    source_interval: str = "minute",
    min_days: int = 1,
    min_rows: int = 120,
    max_price: float = 5000.0,
) -> list[OptionContract]:
    """
    Discover cached option contracts suitable for ML training.

    ``source_interval`` is always the native cache interval ("minute");
    3-minute series are produced by resampling downstream. Contracts are
    filtered to plausible option series (option-scale prices, the index token
    excluded) and, when an instrument map is available, restricted to
    ``underlying`` CE/PE contracts and decorated with strike/type/expiry.
    """
    inst_map = build_instrument_map(underlying)
    token_meta: dict[int, dict] = {}
    if not inst_map.empty:
        for _, row in inst_map.iterrows():
            token_meta[int(row["instrument_token"])] = {
                "strike": float(row["strike"]) if pd.notna(row["strike"]) else None,
                "option_type": str(row["instrument_type"]),
                "expiry": row["expiry"] if isinstance(row["expiry"], date) else None,
            }
    have_map = bool(token_meta)

    # One cache file per token (keep the richest when several exist).
    best_file: dict[int, tuple[int, Path]] = {}
    for token, path in _scan_cache_files(source_interval):
        rows_hint = path.stat().st_size
        if token not in best_file or rows_hint > best_file[token][0]:
            best_file[token] = (rows_hint, path)

    contracts: list[OptionContract] = []
    for token, (_, path) in best_file.items():
        if token == INDEX_TOKEN:
            continue
        if have_map and token not in token_meta:
            # Map exists but this token is not a NIFTY option — skip it.
            continue

        try:
            df = pd.read_parquet(path, columns=["timestamp", "close", "oi"])
        except Exception:
            continue
        if df.empty:
            continue

        median_price = float(df["close"].median())
        n_days = int(df["timestamp"].dt.date.nunique())
        rows = int(len(df))

        if not have_map:
            # Heuristic option filter when no instrument map is available.
            median_oi = float(df["oi"].median()) if "oi" in df.columns else 0.0
            if median_price > max_price or median_oi <= 0:
                continue
        if rows < min_rows or n_days < min_days:
            continue

        meta = token_meta.get(token, {})
        contracts.append(
            OptionContract(
                token=token,
                path=path,
                interval=source_interval,
                underlying=underlying,
                strike=meta.get("strike"),
                option_type=meta.get("option_type"),
                expiry=meta.get("expiry"),
                rows=rows,
                n_days=n_days,
                median_price=median_price,
            )
        )

    contracts.sort(key=lambda c: (c.option_type or "ZZ", c.strike or 0.0, c.token))
    logger.info(
        "Discovered {} option contracts (interval={}, mapped={})",
        len(contracts),
        source_interval,
        have_map,
    )
    return contracts


def load_contract_frame(contract: OptionContract) -> pd.DataFrame:
    """Load the full OHLCV frame for a contract, sorted by timestamp."""
    df = pd.read_parquet(contract.path)
    df = df.sort_values("timestamp").reset_index(drop=True)
    return df
