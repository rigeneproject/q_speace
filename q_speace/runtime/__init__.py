"""Q-SPEACE runtime (T268): a long-lived process that runs an agent loop.

Public surface::

    from q_speace.runtime import Runtime, load_config
    summary = asyncio.run(Runtime(load_config("run.yaml")).run())

Extension points: :mod:`q_speace.runtime.registry` (environments, policies, layers).
The core imports nothing from the frozen modules listed in ``docs/FROZEN_MODULES.md``.
"""

from .config import ConfigError, RunConfig, load_config, parse_config
from .contracts import (
    NOOP,
    Action,
    BaseLayer,
    Environment,
    Layer,
    NullLayer,
    Observation,
    Policy,
    Services,
    TickContext,
)
from .kernel import RunSummary, Runtime, run_config
from .registry import REGISTRY, Registry, environment, layer, policy
from .resources import BudgetExceededError, BudgetTracker, ModelGateway, ModelUnavailableError
from .scheduler import TickScheduler
from .store import SCHEMA_VERSION, StateStore, StoreError

__all__ = [
    "NOOP",
    "REGISTRY",
    "SCHEMA_VERSION",
    "Action",
    "BaseLayer",
    "BudgetExceededError",
    "BudgetTracker",
    "ConfigError",
    "Environment",
    "Layer",
    "ModelGateway",
    "ModelUnavailableError",
    "NullLayer",
    "Observation",
    "Policy",
    "Registry",
    "RunConfig",
    "RunSummary",
    "Runtime",
    "Services",
    "StateStore",
    "StoreError",
    "TickContext",
    "TickScheduler",
    "environment",
    "layer",
    "load_config",
    "parse_config",
    "policy",
    "run_config",
]
