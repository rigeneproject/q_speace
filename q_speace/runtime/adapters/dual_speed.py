"""Policy adapter over ``bridge.dual_speed.DualSpeedCognitiveLoop`` (T268-09).

The wrapped loop is used unmodified: one runtime tick calls ``loop.step`` once, an idle
tick calls ``loop.idle_tick`` (its maintenance pass). The model backend handed to the
cortex is the runtime's ``ModelGateway``, so the single semaphore and the token budget
apply to the existing loop too.

This adapter adds no mechanism and supports no capability claim; it only makes the
existing loop runnable as a long-lived process. Reproducing the T251-T259 numbers through
this path is T266-11 work and stays gated by T267.

Params:
    registry: ``"package.module:function"`` returning a ``SymbolRegistry``
              (default: the T251 closed ontology).
    n_tokens, tau_surprise, tau_conf, force_slow_mode: forwarded to the loop.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..contracts import NOOP_NAME, Action, Observation, Services, TickContext
from ..registry import load_object
from ..resources import ModelUnavailableError

DEFAULT_REGISTRY = "q_speace.vertical_slice.t251_benchmark:build_t251_symbol_registry"


class DualSpeedPolicy:
    def __init__(self, params: Mapping[str, Any], services: Services) -> None:
        if services.model is None:
            raise ModelUnavailableError("policy 'dual_speed' needs model.backend other than 'none'")
        from q_speace.bridge.dual_speed import DualSpeedCognitiveLoop
        from q_speace.bridge.grounding import SymbolicGroundingAdapter
        from q_speace.spiking_brain.cortex import SpikingBrainCortex

        registry = load_object(str(params.get("registry", DEFAULT_REGISTRY)))()
        cortex = SpikingBrainCortex(backend=services.model)
        self._loop = DualSpeedCognitiveLoop(
            cortex=cortex,
            grounding=SymbolicGroundingAdapter(registry),
            tau_surprise=float(params.get("tau_surprise", 0.35)),
            tau_conf=float(params.get("tau_conf", 0.70)),
            force_slow_mode=bool(params.get("force_slow_mode", False)),
        )
        self._n_tokens = int(params.get("n_tokens", 32))
        self._run_id = services.run_id

    async def act(self, observation: Observation, ctx: TickContext) -> Action:
        facts = observation.data.get("facts", ())
        record = await self._loop.step(
            observation.text,
            request_id=f"{self._run_id}:{ctx.tick}",
            n_tokens=self._n_tokens,
            initial_facts=frozenset(str(f) for f in facts),
        )
        meta = {
            "tier": record.tier_selected,
            "approved": record.approved,
            "action_mode": record.action_mode,
            "grounding_status": record.grounding_status,
            "confidence": record.calibrated_confidence,
            "planned_actions": list(record.planned_actions),
        }
        ctx.metrics["slow_path"] = 1.0 if record.tier_selected == "slow" else 0.0
        if not record.approved:
            return Action(name=NOOP_NAME, text=record.answer_text, meta=meta)
        name = record.planned_actions[0] if record.planned_actions else "respond"
        return Action(name=name, text=record.answer_text, meta=meta)

    async def on_idle(self, ctx: TickContext) -> None:
        await self._loop.idle_tick()

    def stats(self) -> dict[str, int]:
        return dict(self._loop.stats)
