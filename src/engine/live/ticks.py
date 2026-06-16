"""Thread-safe latest-tick store for live execution."""
from __future__ import annotations

from threading import Condition
from time import monotonic
from typing import Callable, Optional

from src.engine.live_models import MarketTick, TickWaitResult


class LatestTickStore:
    """Thread-safe latest-tick cache used by WebSocket and execution threads."""

    def __init__(self) -> None:
        self._condition = Condition()
        self._ticks: dict[int, MarketTick] = {}

    def update(self, tick: MarketTick) -> None:
        with self._condition:
            self._ticks[tick.instrument_token] = tick
            self._condition.notify_all()

    def get(self, instrument_token: int) -> Optional[MarketTick]:
        with self._condition:
            return self._ticks.get(instrument_token)

    def wait_for_match(
        self,
        instrument_token: int,
        predicate: Callable[[MarketTick], bool],
        timeout_seconds: float,
        watchdog_interval_ms: int,
        max_tick_age_seconds: Optional[float] = None,
    ) -> TickWaitResult:
        deadline = monotonic() + timeout_seconds
        watchdog_interval_seconds = max(0.001, watchdog_interval_ms / 1000)
        checks = 0
        latest: Optional[MarketTick] = None

        with self._condition:
            while True:
                latest = self._ticks.get(instrument_token)
                if latest is not None and self._is_fresh(latest, max_tick_age_seconds):
                    checks += 1
                    if predicate(latest):
                        return TickWaitResult(True, latest, checks, "matched")

                remaining = deadline - monotonic()
                if remaining <= 0:
                    reason = "timeout" if latest is not None else "no_tick"
                    return TickWaitResult(False, latest, checks, reason)

                self._condition.wait(timeout=min(watchdog_interval_seconds, remaining))

    @staticmethod
    def _is_fresh(tick: MarketTick, max_tick_age_seconds: Optional[float]) -> bool:
        if max_tick_age_seconds is None:
            return True
        return tick.age_seconds() <= max_tick_age_seconds