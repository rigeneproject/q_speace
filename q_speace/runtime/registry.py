"""Component registry: the extension point of the runtime (T268-03).

A component is a factory ``(params: dict, services: Services) -> instance`` registered
under a kind (``environment``, ``policy``, ``layer``) and a name. Three ways to add one:

1. decorate a factory with :func:`environment`, :func:`policy` or :func:`layer`;
2. reference ``"package.module:factory"`` directly as ``type`` in the run configuration;
3. ship an entry point in the group ``q_speace.runtime.plugins`` whose target is a callable
   ``register(registry)``.

Built-ins are stored as dotted paths and imported on first use, so listing or creating one
component never imports the others.
"""

from __future__ import annotations

import importlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from importlib import metadata
from typing import Any, Literal, cast, get_args

from .contracts import Services

Kind = Literal["environment", "policy", "layer"]
KINDS: tuple[Kind, ...] = get_args(Kind)
Factory = Callable[[Mapping[str, Any], Services], Any]
ENTRY_POINT_GROUP = "q_speace.runtime.plugins"


class RegistryError(LookupError):
    """Unknown component or broken plugin reference."""


@dataclass(frozen=True)
class ComponentInfo:
    kind: Kind
    name: str
    target: str
    description: str


def load_object(path: str) -> Any:
    """Import ``"package.module:attribute"``."""
    module_name, sep, attr = path.partition(":")
    if not sep or not module_name or not attr:
        raise RegistryError(f"expected 'package.module:attribute', got {path!r}")
    try:
        return getattr(importlib.import_module(module_name), attr)
    except (ImportError, AttributeError) as exc:
        raise RegistryError(f"cannot load {path!r}: {exc}") from exc


class Registry:
    def __init__(self) -> None:
        self._items: dict[tuple[Kind, str], tuple[Factory | str, str]] = {}
        self._entry_points_loaded = False

    def register(
        self, kind: Kind, name: str, factory: Factory | str, *, description: str = ""
    ) -> None:
        if kind not in KINDS:
            raise RegistryError(f"unknown component kind {kind!r}")
        if not name or ":" in name:
            raise RegistryError(f"invalid component name {name!r}")
        self._items[(kind, name)] = (factory, description)

    def resolve(self, kind: Kind, name: str) -> Factory:
        if ":" in name:
            return cast(Factory, load_object(name))
        if (kind, name) not in self._items:
            self.load_entry_points()
        try:
            factory, _ = self._items[(kind, name)]
        except KeyError:
            known = ", ".join(self.names(kind)) or "none"
            raise RegistryError(f"unknown {kind} {name!r} (registered: {known})") from None
        if isinstance(factory, str):
            return cast(Factory, load_object(factory))
        return factory

    def create(self, kind: Kind, name: str, params: Mapping[str, Any], services: Services) -> Any:
        return self.resolve(kind, name)(dict(params), services)

    def names(self, kind: Kind) -> list[str]:
        return sorted(n for k, n in self._items if k == kind)

    def describe(self) -> list[ComponentInfo]:
        self.load_entry_points()
        out = []
        for (kind, name), (factory, description) in sorted(self._items.items()):
            target = (
                factory
                if isinstance(factory, str)
                else (f"{factory.__module__}:{getattr(factory, '__qualname__', factory)}")
            )
            out.append(ComponentInfo(kind, name, target, description))
        return out

    def load_entry_points(self) -> int:
        """Call every ``register(registry)`` entry point once; return how many loaded."""
        if self._entry_points_loaded:
            return 0
        self._entry_points_loaded = True
        loaded = 0
        for entry_point in metadata.entry_points(group=ENTRY_POINT_GROUP):
            try:
                entry_point.load()(self)
            except Exception as exc:  # a broken third-party plugin must not kill the runtime
                raise RegistryError(f"plugin {entry_point.name!r} failed: {exc}") from exc
            loaded += 1
        return loaded


_B = "q_speace.runtime.builtins"
_BUILTINS: tuple[tuple[Kind, str, str, str], ...] = (
    ("environment", "echo", f"{_B}:EchoEnvironment", "replays a fixed list of prompts"),
    ("environment", "jsonl_queue", f"{_B}:JsonlQueueEnvironment", "file inbox/outbox channel"),
    ("environment", "number_line", f"{_B}:NumberLineEnvironment", "small deterministic task"),
    ("policy", "scripted", f"{_B}:ScriptedPolicy", "cycles through a list of action names"),
    ("policy", "first_admissible", f"{_B}:FirstAdmissiblePolicy", "first admissible action"),
    ("policy", "llm", f"{_B}:LLMPolicy", "language model picks one admissible action"),
    (
        "policy",
        "dual_speed",
        "q_speace.runtime.adapters.dual_speed:DualSpeedPolicy",
        "adapter over the existing two-tier loop (bridge.dual_speed), unmodified",
    ),
    (
        "layer",
        "admissible_action_guard",
        f"{_B}:AdmissibleActionGuard",
        "rejects non-admissible actions, bounded retry, fallback",
    ),
    ("layer", "episodic_memory", f"{_B}:EpisodicMemoryLayer", "persistent transition records"),
)


def default_registry() -> Registry:
    """A fresh registry holding the built-in components."""
    registry = Registry()
    for kind, name, target, description in _BUILTINS:
        registry.register(kind, name, target, description=description)
    return registry


REGISTRY = default_registry()


def _decorator(kind: Kind, name: str, description: str) -> Callable[[Factory], Factory]:
    def wrap(factory: Factory) -> Factory:
        REGISTRY.register(kind, name, factory, description=description)
        return factory

    return wrap


def environment(name: str, description: str = "") -> Callable[[Factory], Factory]:
    return _decorator("environment", name, description)


def policy(name: str, description: str = "") -> Callable[[Factory], Factory]:
    return _decorator("policy", name, description)


def layer(name: str, description: str = "") -> Callable[[Factory], Factory]:
    return _decorator("layer", name, description)
