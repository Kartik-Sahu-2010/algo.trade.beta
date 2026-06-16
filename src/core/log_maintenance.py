"""Log/audit housekeeping — remove artifacts older than the current trading day.

Pure and testable (no Streamlit). Targets the three things the system writes:
  * rotated main logs            logs/algo_trade.<date>...log[.gz]   (the active
    ``logs/algo_trade.log`` is always kept)
  * per-day live audit folders   logs/live/<YYYY-MM-DD>/
  * per-day live session folders data/live_sessions/<YYYY-MM-DD>/

Only artifacts dated strictly BEFORE ``today`` are selected, so a session or log
from the current day (including a running worker) is never touched.
"""
from __future__ import annotations

import re
import shutil
from dataclasses import dataclass
from datetime import date
from pathlib import Path

ACTIVE_LOG_NAME = "algo_trade.log"
_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")


@dataclass(frozen=True)
class LogTarget:
    path: Path
    is_dir: bool
    size_bytes: int
    label: str


def _name_date(name: str) -> date | None:
    match = _DATE_RE.search(name)
    if not match:
        return None
    try:
        return date.fromisoformat(match.group(1))
    except ValueError:
        return None


def _path_date(path: Path) -> date:
    """Best-effort date for a log artifact: from its name, else its mtime."""
    named = _name_date(path.name)
    if named is not None:
        return named
    try:
        return date.fromtimestamp(path.stat().st_mtime)
    except OSError:
        return date.max  # unreadable → treat as 'now', never auto-delete


def _dir_size(path: Path) -> int:
    total = 0
    for child in path.rglob("*"):
        try:
            if child.is_file():
                total += child.stat().st_size
        except OSError:
            continue
    return total


def collect_old_logs(repo_root: Path, today: date | None = None) -> list[LogTarget]:
    """Return every log/audit artifact dated strictly before ``today``."""
    today = today or date.today()
    targets: list[LogTarget] = []

    logs = repo_root / "logs"
    if logs.is_dir():
        for path in sorted(logs.iterdir()):
            if (path.is_file() and path.name.startswith("algo_trade")
                    and path.name != ACTIVE_LOG_NAME and _path_date(path) < today):
                try:
                    size = path.stat().st_size
                except OSError:
                    size = 0
                targets.append(LogTarget(path, False, size, "rotated log"))

    for base, label in ((logs / "live", "live audit"),
                        (repo_root / "data" / "live_sessions", "live session")):
        if base.is_dir():
            for child in sorted(base.iterdir()):
                if child.is_dir() and _path_date(child) < today:
                    targets.append(LogTarget(child, True, _dir_size(child), label))

    return targets


def purge_logs(targets: list[LogTarget]) -> dict:
    """Delete the given targets. Returns a summary; never raises on a single failure."""
    removed: list[str] = []
    freed = 0
    errors: list[str] = []
    for target in targets:
        try:
            if target.is_dir:
                shutil.rmtree(target.path)
            else:
                target.path.unlink()
            removed.append(str(target.path))
            freed += target.size_bytes
        except Exception as exc:  # keep going; report what failed
            errors.append(f"{target.path}: {exc}")
    return {"removed": removed, "count": len(removed), "freed_bytes": freed, "errors": errors}


def purge_old_logs(repo_root: Path, today: date | None = None) -> dict:
    """Convenience: collect + delete in one call."""
    return purge_logs(collect_old_logs(repo_root, today))
