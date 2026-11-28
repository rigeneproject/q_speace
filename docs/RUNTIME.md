# Q-SPEACE runtime — user guide

The runtime is a long-lived process that runs an agent loop described by one YAML file.
Specification and task registry: `docs/T268_RUNTIME_KERNEL_SPEC.md`.

## Quick start

```bash
pip install -e ".[dev]"
speace init run.yaml            # writes a commented example
speace validate run.yaml        # checks the file and every component it names
speace run run.yaml             # runs until done, a budget is hit, or Ctrl+C
speace status                   # recent runs, status, counters
speace events <run_id>          # the events of one run, one JSON object per line
speace run run.yaml --resume    # continue the latest unfinished run of that name
speace plugins                  # registered environments, policies, layers
speace migrate                  # create or upgrade the state store
```

`python -m q_speace.runtime` is equivalent to `speace`. Results go to stdout as JSON, events
to stderr as JSON lines. State is kept in `.q_speace/runtime.sqlite` unless `store.path`,
`--store` or `Q_SPEACE_RUNTIME_STORE` says otherwise.

Ready-made files are in `examples/runtime/`: `minimal.yaml` (no model), `llm_stub.yaml`
(budgets and layers), `dual_speed.yaml` (existing two-tier loop behind the gateway),
`service.yaml` (file inbox/outbox, runs until stopped).

## Configuration reference

```yaml
schema_version: 1
run:
  name: example          # runs with the same name share resume and episodic memory
  seed: 7
  max_ticks: 50          # optional; decision ticks only
  max_episodes: 1
  resume: false
  stop_file: null        # creating this file stops the run at the next tick boundary
budget:                  # all optional; cumulative across resumed sessions
  max_tokens: 4000
  max_wall_s: 120
  max_rss_mb: 250
scheduler:
  mode: asap             # asap | fixed | adaptive
  period_s: 1.0          # fixed period, or starting period when adaptive
  min_period_s: 0.05     # adaptive: period while the environment has work
  max_period_s: 5.0      # adaptive: ceiling while idle = worst-case delay to notice new work
  backoff: 2.0
model:
  backend: none          # none | stub | http
  endpoint: null         # http: falls back to Q_SPEACE_BRAIN_ENDPOINT
  timeout_s: 30
  max_concurrency: 1     # the single semaphore in front of the model
  max_tokens_per_call: 64
environment: {type: number_line, params: {target: 3}}
policy: {type: llm, params: {n_tokens: 16}}
layers:
  - type: admissible_action_guard
    params: {max_retries: 1, fallback: first}
  - type: episodic_memory
    enabled: true        # false keeps the slot and installs the null version
store: {path: null}
logging: {level: INFO, json_format: true, file: null}
```

Unknown keys are rejected. The SHA-256 of the canonical configuration is stored with every
run (`config_hash`), so a result can be traced to the exact file that produced it. The
operational flag `run.resume` is left out of the hash.

## Built-in components

| Kind | Name | What it does |
|---|---|---|
| environment | `echo` | replays `prompts`, then ends |
| environment | `number_line` | walk from `start` to `target` with `left` / `right` / `stay` |
| environment | `jsonl_queue` | reads JSON lines from `inbox`, appends replies to `outbox`; idle when empty; `{"control": "shutdown"}` ends the run |
| policy | `scripted` | cycles through `actions` |
| policy | `first_admissible` | first admissible action, else `respond` |
| policy | `llm` | the model picks one admissible action (stub backend: deterministic pseudo-choice) |
| policy | `dual_speed` | adapter over `bridge.dual_speed.DualSpeedCognitiveLoop`, unmodified |
| layer | `admissible_action_guard` | rejects non-admissible actions, bounded retry, fallback |
| layer | `episodic_memory` | persists transitions; adds the last `k` to `observation.data["memory"]` |

## Writing a component

```python
# my_pkg/components.py
from q_speace.runtime import Action, BaseLayer, Observation, layer, policy

@policy("always_right", "moves right every tick")
class AlwaysRight:
    def __init__(self, params, services):
        self.step = int(params.get("step", 1))

    async def act(self, observation: Observation, ctx) -> Action:
        return Action(name="right")

@layer("reward_counter")
class RewardCounter(BaseLayer):
    def __init__(self, params, services):
        self.store, self.run = services.store, services.run_name

    async def after_step(self, observation, action, next_observation, ctx):
        total = self.store.kv_get(f"rewards:{self.run}", "total", 0.0)
        self.store.kv_set(f"rewards:{self.run}", "total", total + next_observation.reward)
```

Three ways to make it visible:

1. reference it directly: `policy: {type: "my_pkg.components:AlwaysRight"}`;
2. import the module before `Runtime` is built (the decorators register on import);
3. ship a plugin: in your `pyproject.toml`

   ```toml
   [project.entry-points."q_speace.runtime.plugins"]
   my_pkg = "my_pkg.components:register"   # def register(registry): registry.register(...)
   ```

Rules for components:

- The factory signature is `(params: dict, services: Services)`.
- Reach the model only through `services.model` (the gateway). Never create a second client.
- Persist only through `services.store` (`kv_*`, `append_record`, `records`).
- Implement `snapshot()` / `restore(state)` (JSON-serialisable) if the component must
  survive a restart.
- Report with `services.events.emit(...)` or `ctx.metrics[...]`; do not print.
- A layer must behave as identity when replaced by its null version: do not let other
  components depend on its side effects.

## Running an ablation

Copy the configuration, set `enabled: false` on one layer, keep everything else (seed,
budgets, model) identical, and compare the two runs. The pipeline has the same shape in
both; the start event lists the disabled layer as `<name>:null`.

## Embedding

```python
import asyncio
from q_speace.runtime import Runtime, load_config

summary = asyncio.run(Runtime(load_config("run.yaml")).run())
print(summary.status, summary.stop_reason, summary.ticks)
```

`Runtime.request_stop(reason)` is safe from another thread.
