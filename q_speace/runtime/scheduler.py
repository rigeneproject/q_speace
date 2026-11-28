"""Tick scheduler (T268-08): decides how long the kernel waits between ticks.

- ``asap``: no wait (batch runs, tests).
- ``fixed``: one tick every ``period_s``, minus the time the tick itself took.
- ``adaptive``: ``min_period_s`` while the environment has work; while it is idle the
  period grows by ``backoff`` up to ``max_period_s``, which bounds how late new work is
  noticed. This is the place where a computed rate actually drives execution.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class TickScheduler:
    mode: str = "asap"
    period_s: float = 1.0
    min_period_s: float = 0.05
    max_period_s: float = 5.0
    backoff: float = 2.0

    def __post_init__(self) -> None:
        if self.mode not in ("asap", "fixed", "adaptive"):
            raise ValueError(f"unknown scheduler mode {self.mode!r}")
        self._current = min(max(self.period_s, self.min_period_s), self.max_period_s)

    @property
    def current_period_s(self) -> float:
        return 0.0 if self.mode == "asap" else self._current

    @property
    def rate_hz(self) -> float:
        period = self.current_period_s
        return float("inf") if period <= 0 else 1.0 / period

    def next_delay(self, *, idle: bool, tick_duration_s: float) -> float:
        """Seconds to wait before the next tick."""
        if self.mode == "asap":
            return 0.0
        if self.mode == "fixed":
            self._current = self.period_s
        elif idle:
            self._current = min(self.max_period_s, max(self._current, 1e-3) * self.backoff)
        else:
            self._current = self.min_period_s
        return max(0.0, self._current - max(0.0, tick_duration_s))
