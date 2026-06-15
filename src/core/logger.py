"""
Central loguru setup for the entire algo-trading system.

Usage in every module:
    from src.core.logger import get_logger
    logger = get_logger(__name__)

Logs go to:
  - stderr (coloured, human-readable)
  - logs/algo_trade_{date}.log (rotation daily, retention 30 days)

Structured context helpers allow binding trade/signal metadata to a scoped logger:
    with logger.contextualize(trade_id="abc", symbol="NIFTY"):
        logger.info("Trade opened")
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Optional

from loguru import logger as _root_logger

_CONFIGURED = False


def setup_logging(
    log_level: str = "DEBUG",
    log_file: Optional[str] = "logs/algo_trade.log",
    json_logs: bool = False,
) -> None:
    """
    Call once at application start (app.py, run_backtest.py, etc.).
    Safe to call multiple times — subsequent calls are no-ops.
    """
    global _CONFIGURED
    if _CONFIGURED:
        return

    _root_logger.remove()  # remove default handler

    fmt_console = (
        "<green>{time:HH:mm:ss}</green> | "
        "<level>{level: <8}</level> | "
        "<cyan>{name}</cyan>:<cyan>{line}</cyan> | "
        "{message}"
    )
    fmt_file = (
        "{time:YYYY-MM-DD HH:mm:ss.SSS} | "
        "{level: <8} | "
        "{name}:{line} | "
        "{message}"
    )

    _root_logger.add(
        sys.stderr,
        level=log_level.upper(),
        format=fmt_console,
        colorize=True,
        backtrace=True,
        diagnose=True,
    )

    if log_file:
        Path(log_file).parent.mkdir(parents=True, exist_ok=True)
        _root_logger.add(
            log_file,
            level="DEBUG",       # always capture DEBUG to file
            format=fmt_file if not json_logs else "{message}",
            rotation="00:00",    # new file every midnight
            retention="30 days",
            compression="gz",
            backtrace=True,
            diagnose=True,
            serialize=json_logs,
        )

    _CONFIGURED = True
    _root_logger.info(
        "Logging initialised  level={} file={}", log_level.upper(), log_file
    )


def get_logger(name: str):
    """
    Return a loguru logger bound with the calling module name.
    Matches the stdlib `logging.getLogger(__name__)` call-site pattern.
    """
    return _root_logger.bind(module=name)


# Auto-configure with environment defaults when imported
_env_level = os.environ.get("LOG_LEVEL", "DEBUG")
_env_file = os.environ.get("LOG_FILE", "logs/algo_trade.log")
setup_logging(log_level=_env_level, log_file=_env_file)
