"""Built-in components (T268-09): small, dependency-free environments, policies and layers.

They exist to make the runtime usable and testable on its own. None of them is a claim
about capability; the ``llm`` policy with the stub backend only exercises the pipeline.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .contracts import NOOP, Action, BaseLayer, Observation, Services, TickContext
from .resources import ModelUnavailableError

# --------------------------------------------------------------------------- environments


class EchoEnvironment:
    """Replays ``prompts`` one per tick, then ends. Params: ``prompts: list[str]``."""

    def __init__(self, params: Mapping[str, Any], services: Services) -> None:
        self._prompts = [str(p) for p in params.get("prompts", ["tick"])]
        self._index = 0

    def _observe(self) -> Observation:
        if self._index >= len(self._prompts):
            return Observation(text="", done=True)
        return Observation(text=self._prompts[self._index], data={"index": self._index})

    async def reset(self) -> Observation:
        self._index = 0
        return self._observe()

    async def step(self, action: Action) -> Observation:
        self._index += 1
        return self._observe()

    async def close(self) -> None:
        return None

    def snapshot(self) -> dict[str, Any]:
        return {"index": self._index}

    def restore(self, state: Mapping[str, Any]) -> None:
        self._index = int(state["index"])


class NumberLineEnvironment:
    """Walk from ``start`` to ``target`` on the integers with ``left``/``right``/``stay``.

    Reward 1.0 on reaching the target. Params: ``target`` (default 3), ``start`` (0),
    ``limit`` (absolute bound, default 10).
    """

    ACTIONS = ("left", "right", "stay")

    def __init__(self, params: Mapping[str, Any], services: Services) -> None:
        self._target = int(params.get("target", 3))
        self._start = int(params.get("start", 0))
        self._limit = int(params.get("limit", 10))
        self._position = self._start

    def _observe(self, reward: float = 0.0) -> Observation:
        done = self._position == self._target
        return Observation(
            text=f"position={self._position} target={self._target}",
            data={"position": self._position, "target": self._target},
            admissible_actions=self.ACTIONS,
            reward=reward,
            done=done,
        )

    async def reset(self) -> Observation:
        self._position = self._start
        return self._observe()

    async def step(self, action: Action) -> Observation:
        before = self._position
        if action.name == "left":
            self._position = max(-self._limit, self._position - 1)
        elif action.name == "right":
            self._position = min(self._limit, self._position + 1)
        reached = self._position == self._target and before != self._target
        return self._observe(reward=1.0 if reached else 0.0)

    async def close(self) -> None:
        return None

    def snapshot(self) -> dict[str, Any]:
        return {"position": self._position}

    def restore(self, state: Mapping[str, Any]) -> None:
        self._position = int(state["position"])


class JsonlQueueEnvironment:
    """File channel for a long-running agent.

    Reads one JSON object per line from ``inbox`` (``{"id": ..., "text": ...}``) and
    appends one line per answer to ``outbox``. With no new line the observation is idle,
    so the kernel waits according to the scheduler. A line ``{"control": "shutdown"}``
    ends the run. Only complete lines (terminated by a newline) are consumed.
    """

    def __init__(self, params: Mapping[str, Any], services: Services) -> None:
        self._inbox = Path(str(params.get("inbox", ".q_speace/inbox.jsonl")))
        self._outbox = Path(str(params.get("outbox", ".q_speace/outbox.jsonl")))
        self._offset = 0
        self._current: dict[str, Any] | None = None
        self._run_id = services.run_id

    def _next(self) -> Observation:
        self._current = None
        if not self._inbox.exists():
            return Observation(idle=True)
        with self._inbox.open("rb") as handle:
            handle.seek(self._offset)
            line = handle.readline()
        if not line.endswith(b"\n"):
            return Observation(idle=True)
        self._offset += len(line)
        try:
            message = json.loads(line.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            message = None
        if not isinstance(message, dict):
            return Observation(text="", data={"malformed": True}, admissible_actions=("noop",))
        if message.get("control") == "shutdown":
            return Observation(done=True)
        self._current = message
        actions = tuple(str(a) for a in message.get("admissible_actions", ()))
        return Observation(
            text=str(message.get("text", "")), data=message, admissible_actions=actions
        )

    async def reset(self) -> Observation:
        return self._next()

    async def step(self, action: Action) -> Observation:
        if self._current is not None and not action.is_noop:
            self._outbox.parent.mkdir(parents=True, exist_ok=True)
            reply = {
                "id": self._current.get("id"),
                "run_id": self._run_id,
                "ts": time.time(),
                "action": action.name,
                "text": action.text,
                "args": dict(action.args),
            }
            with self._outbox.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(reply, sort_keys=True) + "\n")
        return self._next()

    async def close(self) -> None:
        return None

    def snapshot(self) -> dict[str, Any]:
        return {"offset": self._offset}

    def restore(self, state: Mapping[str, Any]) -> None:
        self._offset = int(state["offset"])


# ------------------------------------------------------------------------------- policies


class ScriptedPolicy:
    """Cycles through ``actions`` (list of names). Used for tests and dry runs."""

    def __init__(self, params: Mapping[str, Any], services: Services) -> None:
        self._actions = [str(a) for a in params.get("actions", ["noop"])]
        self._calls = 0

    async def act(self, observation: Observation, ctx: TickContext) -> Action:
        name = self._actions[self._calls % len(self._actions)]
        self._calls += 1
        return Action(name=name, text=observation.text)

    def snapshot(self) -> dict[str, Any]:
        return {"calls": self._calls}

    def restore(self, state: Mapping[str, Any]) -> None:
        self._calls = int(state["calls"])


class FirstAdmissiblePolicy:
    """Returns the first admissible action, or ``respond`` echoing the observation."""

    def __init__(self, params: Mapping[str, Any], services: Services) -> None:
        return None

    async def act(self, observation: Observation, ctx: TickContext) -> Action:
        if observation.admissible_actions:
            return Action(name=observation.admissible_actions[0])
        return Action(name="respond", text=observation.text)


_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class LLMPolicy:
    """Asks the model (through the gateway) to pick one admissible action.

    Params: ``n_tokens`` (default 16), ``instruction`` (prefix of the prompt).
    The reply is parsed for the first admissible action name. A stub backend returns no
    natural language, so with it the choice falls back to the arg-max of the returned
    belief vector: deterministic, offline, and only meant to exercise the pipeline.
    With no admissible actions the model's text is returned as a ``respond`` action.
    """

    def __init__(self, params: Mapping[str, Any], services: Services) -> None:
        if services.model is None:
            raise ModelUnavailableError("policy 'llm' needs model.backend other than 'none'")
        self._model = services.model
        self._n_tokens = int(params.get("n_tokens", 16))
        self._instruction = str(
            params.get("instruction", "Choose exactly one action and answer with its name only.")
        )

    def _prompt(self, observation: Observation) -> str:
        parts = [self._instruction, f"Observation: {observation.text}"]
        memory = observation.data.get("memory")
        if memory:
            parts.append(f"Recent transitions: {json.dumps(memory, sort_keys=True)}")
        feedback = observation.data.get("feedback")
        if feedback:
            parts.append(f"Feedback: {feedback}")
        if observation.admissible_actions:
            parts.append("Actions: " + ", ".join(observation.admissible_actions))
        return "\n".join(parts)

    async def act(self, observation: Observation, ctx: TickContext) -> Action:
        result = await self._model.think(self._prompt(observation), n_tokens=self._n_tokens)
        text = str(getattr(result, "text", ""))
        meta = {"confidence": float(getattr(result, "confidence", 0.0))}
        options = observation.admissible_actions
        if not options:
            return Action(name="respond", text=text, meta=meta)
        lowered = {o.lower(): o for o in options}
        for word in _WORD.findall(text):
            if word.lower() in lowered:
                return Action(name=lowered[word.lower()], text=text, meta=meta)
        belief = getattr(result, "belief", None)
        if self._model.backend_name.startswith("stub") and belief is not None:
            index = int(max(range(len(belief)), key=lambda i: float(belief[i])))
            choice = options[(index + ctx.tick) % len(options)]
            return Action(name=choice, text=text, meta={**meta, "parsed": False})
        return Action(name="unparsed", text=text, meta={**meta, "parsed": False})


# --------------------------------------------------------------------------------- layers


class AdmissibleActionGuard(BaseLayer):
    """Verifier with bounded retry: an action outside ``admissible_actions`` is rejected.

    Params: ``max_retries`` (default 1), ``fallback`` (``first`` or ``noop``).
    The policy is asked again with a ``feedback`` entry in the observation data; after
    the retries the fallback is used. Counters go to the tick metrics.
    """

    name = "admissible_action_guard"

    def __init__(self, params: Mapping[str, Any], services: Services) -> None:
        self._max_retries = int(params.get("max_retries", 1))
        self._fallback = str(params.get("fallback", "first"))
        if self._fallback not in ("first", "noop"):
            raise ValueError("fallback must be 'first' or 'noop'")

    async def after_act(self, observation: Observation, action: Action, ctx: TickContext) -> Action:
        options = observation.admissible_actions
        if not options or action.name in options:
            return action
        ctx.metrics["guard_rejected"] = ctx.metrics.get("guard_rejected", 0.0) + 1.0
        for _ in range(self._max_retries):
            if ctx.reask is None:
                break
            hint = Observation(
                text=observation.text,
                data={
                    **observation.data,
                    "feedback": f"'{action.name}' is not admissible; choose one of {list(options)}",
                },
                admissible_actions=options,
                reward=observation.reward,
            )
            ctx.metrics["guard_retries"] = ctx.metrics.get("guard_retries", 0.0) + 1.0
            action = await ctx.reask(hint)
            if action.name in options:
                return action
        ctx.metrics["guard_fallback"] = 1.0
        return Action(name=options[0]) if self._fallback == "first" else NOOP


class EpisodicMemoryLayer(BaseLayer):
    """Persistent transition records, shared by all runs with the same ``run.name``.

    ``after_step`` appends ``{observation, action, reward}`` to the state store;
    ``before_act`` puts the last ``k`` records under ``observation.data["memory"]``.
    Params: ``k`` (default 4), ``scope`` (``name`` = across runs, ``run`` = this run only).
    """

    name = "episodic_memory"

    def __init__(self, params: Mapping[str, Any], services: Services) -> None:
        self._k = int(params.get("k", 4))
        scope = str(params.get("scope", "name"))
        if scope not in ("name", "run"):
            raise ValueError("scope must be 'name' or 'run'")
        owner = services.run_name if scope == "name" else services.run_id
        self._namespace = f"episodic:{owner}"
        self._store = services.store

    async def before_act(self, observation: Observation, ctx: TickContext) -> Observation:
        if observation.idle or self._k <= 0:
            return observation
        recent = [r["payload"] for r in self._store.records(self._namespace, limit=self._k)]
        if not recent:
            return observation
        ctx.metrics["memory_hits"] = float(len(recent))
        return Observation(
            text=observation.text,
            data={**observation.data, "memory": recent},
            admissible_actions=observation.admissible_actions,
            reward=observation.reward,
            done=observation.done,
        )

    async def after_step(
        self,
        observation: Observation,
        action: Action,
        next_observation: Observation,
        ctx: TickContext,
    ) -> None:
        self._store.append_record(
            self._namespace,
            {
                "observation": observation.text,
                "action": action.name,
                "reward": next_observation.reward,
            },
            run_id=ctx.services.run_id,
            tick=ctx.tick,
        )
