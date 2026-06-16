from __future__ import annotations

import os
import time
from datetime import date
from pathlib import Path

from src.core.log_maintenance import collect_old_logs, purge_logs, purge_old_logs


def _setup(root: Path) -> None:
    (root / "logs" / "live").mkdir(parents=True)
    (root / "data" / "live_sessions").mkdir(parents=True)
    # active log (must always survive)
    (root / "logs" / "algo_trade.log").write_text("active")
    # rotated logs by name-date
    (root / "logs" / "algo_trade.2026-06-10_09-00-00_111.log.gz").write_bytes(b"old-rotated")
    (root / "logs" / "algo_trade.2026-06-16_09-00-00_222.log.gz").write_bytes(b"today-rotated")
    # live audit day folders
    for d in ("2026-06-10", "2026-06-15", "2026-06-16"):
        folder = root / "logs" / "live" / d
        folder.mkdir()
        (folder / f"trade_audit_{d}.csv").write_text("a,b,c\n1,2,3\n")
    # live session day folders
    for d in ("2026-06-14", "2026-06-16"):
        sess = root / "data" / "live_sessions" / d / "abc123"
        sess.mkdir(parents=True)
        (sess / "status.json").write_text("{}")
        (sess / "ticks.csv").write_text("x\n")


def test_collect_selects_only_pre_today(tmp_path):
    _setup(tmp_path)
    targets = {Path(t.path).name: t for t in collect_old_logs(tmp_path, date(2026, 6, 16))}
    # old artifacts selected
    assert "algo_trade.2026-06-10_09-00-00_111.log.gz" in targets
    assert "2026-06-10" in targets
    assert "2026-06-15" in targets
    assert "2026-06-14" in targets
    # today / active kept
    assert "algo_trade.log" not in targets
    assert "algo_trade.2026-06-16_09-00-00_222.log.gz" not in targets
    assert "2026-06-16" not in targets


def test_active_log_never_collected(tmp_path):
    _setup(tmp_path)
    # even far in the future, the active log file is excluded by name
    paths = [Path(t.path).name for t in collect_old_logs(tmp_path, date(2030, 1, 1))]
    assert "algo_trade.log" not in paths


def test_purge_removes_targets_and_keeps_today(tmp_path):
    _setup(tmp_path)
    result = purge_old_logs(tmp_path, date(2026, 6, 16))
    assert result["count"] == 4  # 1 rotated + 2 live-audit days + 1 session day
    assert result["freed_bytes"] > 0
    assert not result["errors"]
    # survivors
    assert (tmp_path / "logs" / "algo_trade.log").exists()
    assert (tmp_path / "logs" / "algo_trade.2026-06-16_09-00-00_222.log.gz").exists()
    assert (tmp_path / "logs" / "live" / "2026-06-16").exists()
    assert (tmp_path / "data" / "live_sessions" / "2026-06-16").exists()
    # deleted
    assert not (tmp_path / "logs" / "algo_trade.2026-06-10_09-00-00_111.log.gz").exists()
    assert not (tmp_path / "logs" / "live" / "2026-06-10").exists()
    assert not (tmp_path / "logs" / "live" / "2026-06-15").exists()
    assert not (tmp_path / "data" / "live_sessions" / "2026-06-14").exists()


def test_nothing_to_clean_returns_empty(tmp_path):
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "algo_trade.log").write_text("active")
    assert collect_old_logs(tmp_path, date(2026, 6, 16)) == []
    assert purge_old_logs(tmp_path, date(2026, 6, 16))["count"] == 0


def test_undated_dir_uses_mtime(tmp_path):
    (tmp_path / "logs" / "live").mkdir(parents=True)
    weird = tmp_path / "logs" / "live" / "session-no-date"
    weird.mkdir()
    (weird / "x.csv").write_text("data")
    old = time.time() - 5 * 86400
    os.utime(weird, (old, old))
    names = [Path(t.path).name for t in collect_old_logs(tmp_path, date.today())]
    assert "session-no-date" in names


def test_purge_handles_missing_path_gracefully(tmp_path):
    _setup(tmp_path)
    targets = collect_old_logs(tmp_path, date(2026, 6, 16))
    # delete one out-of-band so purge hits a missing path
    import shutil
    shutil.rmtree(tmp_path / "logs" / "live" / "2026-06-10")
    result = purge_logs(targets)
    # remaining valid targets still removed; the missing one is reported, not raised
    assert result["count"] >= 1
    assert any("2026-06-10" in e for e in result["errors"])
