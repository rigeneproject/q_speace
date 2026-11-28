"""Central resource control (T268-07): explicit budgets and one model semaphore.

``BudgetTracker`` owns the token, wall-clock, memory and tick limits of a run.
``ModelGateway`` is the only path to the language model: every call waits on one
semaphore, is charged to the budget and is bounded by a timeout. The gateway exposes the
same surface as ``SpikingBrainCognitiveInterface``, so existing code that takes a backend
(for example ``SpikingBrainCortex``) can be given the gateway and inherits the limits.
"""

from __future__ import annotations

import asyncio
import inspect
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any


class BudgetExceededError(RuntimeError):
    """A budget is exhausted; ``reason`` is the stop reason recorded for the run."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class ModelUnavailableError(RuntimeError):
    """No model is configured, or the call failed or timed out."""


if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    class _MemCounters(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    def read_rss_mb() -> float:
        """Current resident set of this process in MiB (0.0 if unavailable)."""
        counters = _MemCounters()
        counters.cb = ctypes.sizeof(_MemCounters)
        kernel32 = ctypes.windll.kernel32
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.K32GetProcessMemoryInfo.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(_MemCounters),
            wintypes.DWORD,
        ]
        ok = kernel32.K32GetProcessMemoryInfo(
            kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb
        )
        return float(counters.WorkingSetSize) / (1024.0 * 1024.0) if ok else 0.0

else:

    def read_rss_mb() -> float:
        """Current resident set of this process in MiB (0.0 if unavailable)."""
        try:
            import os

            with open("/proc/self/statm", encoding="ascii") as handle:
                pages = int(handle.read().split()[1])
            return float(pages * os.sysconf("SC_PAGE_SIZE")) / (1024.0 * 1024.0)
        except (OSError, ValueError, IndexError):
            pass
        try:
            import resource

            peak = float(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
            return peak / (1024.0 * 1024.0) if sys.platform == "darwin" else peak / 1024.0
        except (ImportError, OSError):
            return 0.0


@dataclass
class BudgetTracker:
    """Limits and running totals of one run. ``None`` means unlimited."""

    max_tokens: int | None = None
    max_wall_s: float | None = None
    max_rss_mb: float | None = None
    max_ticks: int | None = None
    tokens_in: int = 0
    tokens_out: int = 0
    model_calls: int = 0
    ticks: int = 0
    #: Wall-clock seconds spent in earlier sessions of a resumed run.
    carried_wall_s: float = 0.0
    peak_rss_mb: float = 0.0

    def __post_init__(self) -> None:
        self._started = time.monotonic()

    @property
    def tokens(self) -> int:
        return self.tokens_in + self.tokens_out

    @property
    def wall_s(self) -> float:
        return self.carried_wall_s + (time.monotonic() - self._started)

    @property
    def remaining_tokens(self) -> int | None:
        return None if self.max_tokens is None else max(0, self.max_tokens - self.tokens)

    def charge(self, tokens_in: int, tokens_out: int) -> None:
        self.tokens_in += max(0, int(tokens_in))
        self.tokens_out += max(0, int(tokens_out))
        self.model_calls += 1

    def exceeded(self) -> str | None:
        """Return the stop reason of the first exhausted budget, else ``None``."""
        if self.max_ticks is not None and self.ticks >= self.max_ticks:
            return "max_ticks"
        if self.max_tokens is not None and self.tokens >= self.max_tokens:
            return "budget:tokens"
        if self.max_wall_s is not None and self.wall_s >= self.max_wall_s:
            return "budget:wall_clock"
        if self.max_rss_mb is not None:
            rss = read_rss_mb()
            self.peak_rss_mb = max(self.peak_rss_mb, rss)
            if rss >= self.max_rss_mb:
                return "budget:memory"
        return None

    def counters(self) -> dict[str, Any]:
        return {
            "ticks": self.ticks,
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "model_calls": self.model_calls,
            "wall_s": round(self.wall_s, 3),
            "peak_rss_mb": round(self.peak_rss_mb, 2),
        }


def estimate_tokens(text: str) -> int:
    """Rough token count (4 characters per token) used when the backend reports none."""
    return max(1, (len(text) + 3) // 4)


def build_backend(
    backend: str, *, endpoint: str | None, timeout_s: float, n_classes: int, seed: int | None
) -> Any:
    """Create a model backend lazily, so a model-free run never imports the model stack."""
    if backend == "stub":
        from q_speace.spiking_brain.stub import StubSpikingBrain

        return StubSpikingBrain(n_classes=n_classes, seed=seed)
    if backend == "http":
        if not endpoint:
            raise ModelUnavailableError(
                "model.backend is 'http' but no endpoint is set "
                "(model.endpoint or Q_SPEACE_BRAIN_ENDPOINT)"
            )
        from q_speace.spiking_brain.client import HTTPSpikingBrainClient

        return HTTPSpikingBrainClient(endpoint=endpoint, timeout_s=timeout_s, n_classes=n_classes)
    raise ModelUnavailableError(f"unknown model backend {backend!r}")


class ModelGateway:
    """Single entry point to the language model: semaphore, budget, timeout, counters."""

    supports_async = True
    supports_streaming = False
    supports_tool = False
    supports_retrieval = False

    def __init__(
        self,
        backend: Any,
        budget: BudgetTracker,
        *,
        max_concurrency: int = 1,
        timeout_s: float = 30.0,
        max_tokens_per_call: int = 64,
    ) -> None:
        self._backend = backend
        self._budget = budget
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._timeout_s = timeout_s
        self._max_tokens_per_call = max_tokens_per_call
        self._in_flight = 0
        self.max_in_flight = 0
        self.total_latency_s = 0.0

    @property
    def backend_name(self) -> str:
        name = getattr(self._backend, "backend_name", None) or getattr(
            self._backend, "backend", type(self._backend).__name__
        )
        return str(name)

    @property
    def backend(self) -> str:
        return self.backend_name

    @property
    def memory(self) -> None:
        return None

    def lifecycle_state(self) -> Any:
        return self._backend.lifecycle_state()

    async def _maybe_await(self, value: Any) -> Any:
        return await value if inspect.isawaitable(value) else value

    async def load(self) -> None:
        load = getattr(self._backend, "load", None)
        if load is not None:
            await self._maybe_await(load())

    async def shutdown(self) -> None:
        shutdown = getattr(self._backend, "shutdown", None)
        if shutdown is not None:
            await self._maybe_await(shutdown())

    async def health(self) -> dict[str, Any]:
        health = getattr(self._backend, "health", None)
        return dict(await self._maybe_await(health())) if health is not None else {}

    async def think(
        self,
        prompt: str,
        coherence_phi: float = 1.0,
        n_tokens: int = 32,
        history: Sequence[Any] | None = None,
    ) -> Any:
        """Run one model call under the semaphore; returns the backend's ``ThinkResult``."""
        n_tokens = min(int(n_tokens), self._max_tokens_per_call)
        async with self._semaphore:
            remaining = self._budget.remaining_tokens
            if remaining is not None:
                if remaining <= 0:
                    raise BudgetExceededError("budget:tokens")
                n_tokens = max(1, min(n_tokens, remaining))
            self._in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self._in_flight)
            started = time.monotonic()
            try:
                call = self._maybe_await(
                    self._backend.think(prompt, coherence_phi, n_tokens, history)
                )
                result = await asyncio.wait_for(call, timeout=self._timeout_s)
            except TimeoutError as exc:
                raise ModelUnavailableError(f"model call exceeded {self._timeout_s}s") from exc
            finally:
                self._in_flight -= 1
                self.total_latency_s += time.monotonic() - started
            meta = getattr(result, "metadata", None) or {}
            tokens_in = int(meta.get("n_tokens_in") or 0) or estimate_tokens(prompt)
            tokens_out = int(getattr(result, "n_tokens", 0) or 0) or n_tokens
            self._budget.charge(tokens_in, tokens_out)
            return result
