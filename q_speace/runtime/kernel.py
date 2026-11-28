"""The runtime kernel (T268-08): one long-lived process that runs the agent loop.

``Runtime.run`` owns exactly one event loop for the whole life of the agent:

    open store -> create or resume run -> build components -> loop:
        check stop requests and budgets
        layers.before_act -> policy.act -> layers.after_act (reverse)
        environment.step -> layers.after_step -> persist tick -> scheduler wait

It stops on: environment done, ``max_ticks``, an exhausted budget, a stop file, SIGINT or
SIGTERM, or an unhandled error. Every stop is recorded with its reason. A run that did not
end with ``completed`` can be resumed: counters, budgets and component snapshots continue
from the last persisted tick.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
import signal
import threading
import time
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .config import RunConfig
from .contracts import (
    NOOP,
    Action,
    Environment,
    Layer,
    NullLayer,
    Observation,
    Policy,
    Services,
    TickContext,
)
from .registry import REGISTRY, Registry
from .resources import (
    BudgetExceededError,
    BudgetTracker,
    ModelGateway,
    build_backend,
)
from .scheduler import TickScheduler
from .store import StateStore
from .telemetry import EventLog, configure_logging, utc_stamp

COMPLETED_REASONS = frozenset({"environment_done", "max_episodes"})


@dataclass(frozen=True)
class RunSummary:
    run_id: str
    name: str
    status: str
    stop_reason: str
    resumed: bool
    ticks: int
    idle_ticks: int
    episodes: int
    total_reward: float
    tokens_in: int
    tokens_out: int
    model_calls: int
    max_model_in_flight: int
    wall_s: float
    peak_rss_mb: float
    config_hash: str
    store_path: str
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _snapshot(component: Any) -> Any:
    snap = getattr(component, "snapshot", None)
    return snap() if callable(snap) else None


def _restore(component: Any, state: Any) -> bool:
    restore = getattr(component, "restore", None)
    if state is None or not callable(restore):
        return False
    restore(state)
    return True


class Runtime:
    """Builds the components named in a :class:`RunConfig` and runs them until a stop."""

    def __init__(
        self,
        config: RunConfig,
        *,
        registry: Registry | None = None,
        backend: Any = None,
    ) -> None:
        self.config = config
        self.registry = registry or REGISTRY
        self._injected_backend = backend
        self._stop_reason: str | None = None
        self._stop_event: asyncio.Event | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    # -- stop control ------------------------------------------------------
    def request_stop(self, reason: str = "stop_requested") -> None:
        """Ask the loop to stop at the next tick boundary. Safe from any thread."""
        if self._stop_reason is None:
            self._stop_reason = reason
        loop, event = self._loop, self._stop_event
        if loop is not None and event is not None:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(event.set)

    def _install_signals(self) -> list[tuple[int, Any]]:
        previous: list[tuple[int, Any]] = []
        if threading.current_thread() is not threading.main_thread():
            return previous
        for signum in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(ValueError, OSError):
                previous.append((signum, signal.getsignal(signum)))
                signal.signal(signum, lambda s, _frame: self.request_stop(f"signal:{s}"))
        return previous

    # -- construction ------------------------------------------------------
    def _open_run(self, store: StateStore) -> tuple[str, bool, dict[str, Any]]:
        cfg = self.config
        if cfg.run.resume:
            last = store.latest_run(cfg.run.name)
            if last is not None and last["status"] != "completed":
                return str(last["run_id"]), True, dict(last["counters"])
        run_id = f"{cfg.run.name}-{utc_stamp()}-{uuid.uuid4().hex[:6]}"
        store.create_run(run_id, cfg.run.name, cfg.digest(), cfg.canonical_json())
        return run_id, False, {}

    def _build_layers(self, services: Services) -> list[Layer]:
        layers: list[Layer] = []
        for section in self.config.layers:
            layer: Layer = NullLayer(section.label)
            if section.enabled:
                layer = self.registry.create("layer", section.type, section.params, services)
                layer.name = section.label
            layers.append(layer)
        return layers

    # -- main entry --------------------------------------------------------
    async def run(self) -> RunSummary:
        cfg = self.config
        log = configure_logging(
            cfg.logging.level, json_format=cfg.logging.json_format, file=cfg.logging.file
        )
        self._loop = asyncio.get_running_loop()
        self._stop_event = asyncio.Event()
        if self._stop_reason is not None:
            self._stop_event.set()
        store = StateStore(cfg.store_path()).open()
        previous_signals = self._install_signals()
        try:
            return await self._run(store, log)
        finally:
            for signum, handler in previous_signals:
                with contextlib.suppress(ValueError, OSError, TypeError):
                    signal.signal(signum, handler)
            store.close()
            self._loop = None

    async def _run(self, store: StateStore, log: logging.Logger) -> RunSummary:
        cfg = self.config
        run_id, resumed, counters = self._open_run(store)
        state_ns = f"run:{run_id}"
        budget = BudgetTracker(
            max_tokens=cfg.budget.max_tokens,
            max_wall_s=cfg.budget.max_wall_s,
            max_rss_mb=cfg.budget.max_rss_mb,
            max_ticks=cfg.run.max_ticks,
            tokens_in=int(counters.get("tokens_in", 0)),
            tokens_out=int(counters.get("tokens_out", 0)),
            model_calls=int(counters.get("model_calls", 0)),
            ticks=int(counters.get("ticks", 0)),
            carried_wall_s=float(counters.get("wall_s", 0.0)),
        )
        events = EventLog(store, run_id, log)
        model: ModelGateway | None = None
        if self._injected_backend is not None or cfg.model.backend != "none":
            backend = self._injected_backend or build_backend(
                cfg.model.backend,
                endpoint=cfg.resolved_endpoint(),
                timeout_s=cfg.model.timeout_s,
                n_classes=cfg.model.n_classes,
                seed=cfg.model.seed if cfg.model.seed is not None else cfg.run.seed,
            )
            model = ModelGateway(
                backend,
                budget,
                max_concurrency=cfg.model.max_concurrency,
                timeout_s=cfg.model.timeout_s,
                max_tokens_per_call=cfg.model.max_tokens_per_call,
            )
        services = Services(
            run_id=run_id,
            run_name=cfg.run.name,
            store=store,
            events=events,
            budget=budget,
            model=model,
            rng=random.Random(cfg.run.seed),
            log=log,
        )
        scheduler = TickScheduler(**cfg.scheduler.model_dump())
        stop_file = Path(cfg.run.stop_file) if cfg.run.stop_file else None
        idle_ticks = int(counters.get("idle_ticks", 0))
        episodes = int(counters.get("episodes", 0))
        total_reward = float(counters.get("total_reward", 0.0))
        status, reason, error = "running", "", None
        env: Environment | None = None
        layers: list[Layer] = []
        stop_event = self._stop_event or asyncio.Event()

        def save_counters(new_status: str | None = None, ended: bool = False) -> None:
            store.update_run(
                run_id,
                status=new_status,
                stop_reason=reason or None,
                counters={
                    **budget.counters(),
                    "idle_ticks": idle_ticks,
                    "episodes": episodes,
                    "total_reward": total_reward,
                    "max_model_in_flight": model.max_in_flight if model else 0,
                },
                ended=ended,
            )

        try:
            store.update_run(run_id, status="running")
            events.emit(
                "run_resumed" if resumed else "run_started",
                config_hash=cfg.digest(),
                model=model.backend_name if model else "none",
                layers=[f"{s.label}{'' if s.enabled else ':null'}" for s in cfg.layers],
            )
            if model is not None:
                await model.load()
            environment: Environment = self.registry.create(
                "environment", cfg.environment.type, cfg.environment.params, services
            )
            env = environment
            policy: Policy = self.registry.create(
                "policy", cfg.policy.type, cfg.policy.params, services
            )
            layers = self._build_layers(services)
            components: dict[str, Any] = {"environment": environment, "policy": policy}
            components.update({f"layer:{layer.name}": layer for layer in layers})
            pending: Any = None
            if resumed:
                restored = {
                    key: _restore(component, store.kv_get(state_ns, key))
                    for key, component in components.items()
                }
                if restored["environment"]:
                    pending = store.kv_get(state_ns, "pending_observation")
            for layer in layers:
                await layer.on_start(services)
            observation = Observation.from_dict(pending) if pending else await environment.reset()

            while True:
                if stop_file is not None and stop_file.exists():
                    self.request_stop("stop_file")
                reason = self._stop_reason or budget.exceeded() or ""
                if reason:
                    break
                tick = budget.ticks + 1
                ctx = TickContext(services=services, tick=tick, episode=episodes)
                started = time.monotonic()
                current = observation
                for layer in layers:
                    current = await layer.before_act(current, ctx)
                if current.idle:
                    idle_ticks += 1
                    for layer in layers:
                        await layer.on_idle(ctx)
                    on_idle = getattr(policy, "on_idle", None)
                    if on_idle is not None:
                        await on_idle(ctx)
                    observation = await environment.step(NOOP)
                    if idle_ticks % 50 == 0:
                        save_counters()
                else:
                    seen = current

                    async def reask(obs: Observation, _ctx: TickContext = ctx) -> Action:
                        return await policy.act(obs, _ctx)

                    ctx.reask = reask
                    action = await policy.act(seen, ctx)
                    for layer in reversed(layers):
                        action = await layer.after_act(seen, action, ctx)
                    observation = await environment.step(action)
                    for layer in layers:
                        await layer.after_step(seen, action, observation, ctx)
                    budget.ticks = tick
                    total_reward += observation.reward
                    store.append_tick(
                        run_id,
                        tick,
                        episode=episodes,
                        observation=seen.to_dict(),
                        action=action.to_dict(),
                        reward=observation.reward,
                        done=observation.done,
                        duration_ms=(time.monotonic() - started) * 1000.0,
                        metrics=ctx.metrics,
                    )
                    for key, component in components.items():
                        snap = _snapshot(component)
                        if snap is not None:
                            store.kv_set(state_ns, key, snap)
                    store.kv_set(state_ns, "pending_observation", observation.to_dict())
                    save_counters()
                    if observation.done:
                        episodes += 1
                        events.emit("episode_done", tick=tick, episode=episodes)
                        if episodes >= cfg.run.max_episodes:
                            reason = (
                                "environment_done" if cfg.run.max_episodes == 1 else "max_episodes"
                            )
                            break
                        observation = await environment.reset()
                # The wait depends on what is pending now, so new work is never delayed
                # by the idle backoff.
                delay = scheduler.next_delay(
                    idle=observation.idle, tick_duration_s=time.monotonic() - started
                )
                if delay > 0:
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(stop_event.wait(), timeout=delay)
        except BudgetExceededError as exc:
            reason = exc.reason
        except asyncio.CancelledError:
            reason = "cancelled"
            raise
        except Exception as exc:
            status, reason, error = "failed", "error", f"{type(exc).__name__}: {exc}"
            log.exception("run_failed", extra={"fields": {"run_id": run_id}})
        finally:
            if status != "failed":
                if reason in COMPLETED_REASONS:
                    status = "completed"
                elif reason.startswith("signal:") or reason == "cancelled":
                    status = "interrupted"
                else:
                    status = "stopped"
            for layer in layers:
                with contextlib.suppress(Exception):
                    await layer.on_stop(services)
            if env is not None:
                with contextlib.suppress(Exception):
                    await env.close()
            if model is not None:
                with contextlib.suppress(Exception):
                    await model.shutdown()
            events.emit(
                "run_stopped",
                level="ERROR" if status == "failed" else "INFO",
                status=status,
                reason=reason,
                error=error,
                **budget.counters(),
            )
            save_counters(status, ended=True)

        return RunSummary(
            run_id=run_id,
            name=cfg.run.name,
            status=status,
            stop_reason=reason,
            resumed=resumed,
            ticks=budget.ticks,
            idle_ticks=idle_ticks,
            episodes=episodes,
            total_reward=total_reward,
            tokens_in=budget.tokens_in,
            tokens_out=budget.tokens_out,
            model_calls=budget.model_calls,
            max_model_in_flight=model.max_in_flight if model else 0,
            wall_s=round(budget.wall_s, 3),
            peak_rss_mb=round(budget.peak_rss_mb, 2),
            config_hash=cfg.digest(),
            store_path=str(store.path),
            error=error,
        )


def run_config(config: RunConfig, *, registry: Registry | None = None) -> RunSummary:
    """Synchronous wrapper: the single ``asyncio.run`` of an agent process."""
    return asyncio.run(Runtime(config, registry=registry).run())
