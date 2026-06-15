#!/usr/bin/env python3
"""Stop the persisted Paper/Live worker if Streamlit is unavailable."""
from __future__ import annotations

import argparse
import os
import signal
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.engine.live_session import is_process_running, load_worker_state, mark_worker_stopped


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Stop the tracked AlgoTrade live worker process group")
    parser.add_argument("--pid", type=int, default=0, help="Optional PID to stop instead of the saved worker PID")
    parser.add_argument("--force", action="store_true", help="Use SIGKILL instead of SIGTERM")
    return parser.parse_args()


def stop_process_group(pid: int, *, force: bool = False) -> None:
    sig = signal.SIGKILL if force else signal.SIGTERM
    try:
        os.killpg(pid, sig)
    except ProcessLookupError:
        if is_process_running(pid):
            os.kill(pid, sig)
    except Exception:
        os.kill(pid, sig)


def main() -> None:
    args = parse_args()
    state = load_worker_state()
    pid = args.pid or (state.pid if state else 0)

    if pid <= 0:
        print("No saved live worker PID found.")
        raise SystemExit(0)

    if not is_process_running(pid):
        if state and not args.pid:
            mark_worker_stopped(state, "Worker was already stopped")
        print(f"Live worker PID {pid} is not running.")
        raise SystemExit(0)

    stop_process_group(pid, force=args.force)
    if state and (not args.pid or args.pid == state.pid):
        mark_worker_stopped(state, "Stopped from terminal kill switch")
    print(f"Stop requested for live worker process group {pid}.")


if __name__ == "__main__":
    main()