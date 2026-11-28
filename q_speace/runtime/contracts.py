"""Agent contract of the runtime (T268-03).

One tick is ``observation -> action``. The environment sits behind an adapter
(:class:`Environment`), the decision maker behind :class:`Policy`, and every optional
mechanism is a :class:`Layer` that can be replaced by :class:`NullLayer` without changing
the shape of the pipeline (the ablation requirement of T266 principle 3).

Names are engineering names only; nothing here is a cognitive mechanism.
"""

from __future__ import annotations

import logging
import random
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

if TYPE_CHECKING:
    from .resources import BudgetTracker, ModelGateway
    from .store import StateStore
    from .telemetry import EventLog

NOOP_NAME = "noop"


@dataclass(frozen=True)
class Observation:
    """What the environment shows the agent at one tick."""

    text: str = ""
    data: Mapping[str, Any] = field(default_factory=dict)
    admissible_actions: tuple[str, ...] = ()
    reward: float = 0.0
    done: bool = False
    #: True when the environment has nothing new; the kernel skips the policy call.
    idle: bool = False

    def to_dict(self) -> dict[str, Any]:
        out = asdict(self)
        out["data"] = dict(self.data)
        out["admissible_actions"] = list(self.admissible_actions)
        return out

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> Observation:
        return cls(
            text=str(raw.get("text", "")),
            data=dict(raw.get("data") or {}),
            admissible_actions=tuple(raw.get("admissible_actions") or ()),
            reward=float(raw.get("reward", 0.0)),
            done=bool(raw.get("done", False)),
            idle=bool(raw.get("idle", False)),
        )


@dataclass(frozen=True)
class Action:
    """What the agent sends to the environment."""

    name: str = NOOP_NAME
    args: Mapping[str, Any] = field(default_factory=dict)
    text: str = ""
    meta: Mapping[str, Any] = field(default_factory=dict)

    @property
    def is_noop(self) -> bool:
        return self.name == NOOP_NAME

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "args": dict(self.args),
            "text": self.text,
            "meta": dict(self.meta),
        }


NOOP = Action()


@dataclass
class Services:
    """Shared services handed to every component factory and to every tick."""

    run_id: str
    run_name: str
    store: StateStore
    events: EventLog
    budget: BudgetTracker
    model: ModelGateway | None
    rng: random.Random
    log: logging.Logger


@dataclass
class TickContext:
    """Per-tick view passed to policy and layers."""

    services: Services
    tick: int
    episode: int = 0
    #: Lets a layer ask the policy again (verifier/retry); bound by the kernel.
    reask: Callable[[Observation], Awaitable[Action]] | None = None
    #: Free-form numeric counters a layer may add; persisted with the tick.
    metrics: dict[str, float] = field(default_factory=dict)


@runtime_checkable
class Environment(Protocol):
    """Adapter around a task, a simulator or an input/output channel."""

    async def reset(self) -> Observation: ...

    async def step(self, action: Action) -> Observation: ...

    async def close(self) -> None: ...


@runtime_checkable
class Policy(Protocol):
    """Maps an observation to an action."""

    async def act(self, observation: Observation, ctx: TickContext) -> Action: ...


@runtime_checkable
class Layer(Protocol):
    """Optional mechanism wrapped around the policy call.

    ``before_act`` runs in declaration order, ``after_act`` in reverse order.
    """

    name: str

    async def on_start(self, services: Services) -> None: ...

    async def before_act(self, observation: Observation, ctx: TickContext) -> Observation: ...

    async def after_act(
        self, observation: Observation, action: Action, ctx: TickContext
    ) -> Action: ...

    async def after_step(
        self,
        observation: Observation,
        action: Action,
        next_observation: Observation,
        ctx: TickContext,
    ) -> None: ...

    async def on_idle(self, ctx: TickContext) -> None: ...

    async def on_stop(self, services: Services) -> None: ...


class BaseLayer:
    """Identity implementation of every hook. Subclass and override what you need."""

    name = "base"

    async def on_start(self, services: Services) -> None:
        return None

    async def before_act(self, observation: Observation, ctx: TickContext) -> Observation:
        return observation

    async def after_act(self, observation: Observation, action: Action, ctx: TickContext) -> Action:
        return action

    async def after_step(
        self,
        observation: Observation,
        action: Action,
        next_observation: Observation,
        ctx: TickContext,
    ) -> None:
        return None

    async def on_idle(self, ctx: TickContext) -> None:
        return None

    async def on_stop(self, services: Services) -> None:
        return None


class NullLayer(BaseLayer):
    """Null version of a layer: same slot in the pipeline, no effect (ablation arm)."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.is_null = True
