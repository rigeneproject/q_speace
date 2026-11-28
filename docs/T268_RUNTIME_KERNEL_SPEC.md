# T268 — Runtime Kernel: Specification, Plan and Task Registry

**Status:** implemented on branch `t268-runtime`, awaiting maintainer review · **Date:** 2026-11-28
**Depends on:** T266 (rev. 2), `docs/FROZEN_MODULES.md` · **Mode:** agentic (AGENTS.md §1)
**Hardware envelope:** notebook, RTX 3060 6 GB, 16 GB RAM

## 0. Scope and decision record

A static evaluation of the repository (2026-11-28) concluded that `q_speace` is a library
with a CLI of finite experiments plus a mature network service that does not run the agent
loop: no extension contract (so not a framework) and no process that runs an agent (so not
a runtime). The maintainer asked to close that gap inside `q_speace`.

Two approved documents constrain how:

- **T266 rev. 2, "measure before building":** the unified decision kernel (P2) is built only
  around what the T267 external experiment shows to matter; frozen modules receive bug
  fixes only.
- **`speace-core` charter:** mechanisms are admitted one at a time on external evidence.

**Decision.** T268 delivers *infrastructure only*: process, contract, registry,
configuration, state store, logging, budgets, scheduler. It adds **no decision mechanism**,
changes **no frozen module**, and supports **no capability claim**. Existing loops are
reachable through adapters that call them unmodified. The package has no import from the
frozen modules, so it can be lifted into `speace-core` (`evals/` harness) as it is.

What T268 does **not** do: it does not unify the four existing loops, does not reproduce
T251–T265 numbers through the new path (T266-11), and does not decide which mechanisms
stay. Those remain gated by T267.

**BCEL gate (AGENTS.md §1.2):** not applicable. The runtime introduces no bio-inspired or
quantum concept; all names are engineering names. No catalog entry is added.

## 1. Findings addressed

| Finding of the evaluation | Task | State |
|---|---|---|
| No process that runs the agent; every command opens and closes its own event loop | T268-08 | done: `speace run` holds one loop for the life of the run |
| No extension point, no component registry | T268-03 | done: `Environment` / `Policy` / `Layer`, registry, entry-point plugins |
| No agent contract (observation in, action out, environment behind an adapter) | T268-03 | done |
| Components not switchable; ablations need hand wiring | T268-03 | done: `enabled: false` installs the null version in the same slot |
| No unified configuration; `pyyaml` declared but unused | T268-04 | done: one validated YAML file per run, SHA-256 stored with the run |
| State fragmented over several SQLite uses, no schema version | T268-05 | done for the runtime (one store, versioned, migrations); legacy stores: T268-21 |
| One logger, `print` elsewhere | T268-06 | done for the runtime (JSON events, persisted); legacy prints: T268-23 |
| No scheduler; the computed rate drives nothing | T268-08 | done: `asap` / `fixed` / `adaptive` tick scheduler |
| No central resource control | T268-07 | done: token, wall-clock, memory and tick budgets; one model semaphore |
| `import q_speace` loads 129 modules, 159 flat names | T268-02 | done: lazy namespace, same 159 names, 1 module loaded |
| Circular imports between packages | T268-20 | deferred |
| Active core imports frozen `quantum` | T268-22 | deferred |

## 2. Design

### 2.1 Package layout (`q_speace/runtime/`)

| Module | Role |
|---|---|
| `contracts.py` | `Observation`, `Action`, `Environment`, `Policy`, `Layer`, `BaseLayer`, `NullLayer`, `Services`, `TickContext` |
| `registry.py` | component registry, decorators, `"module:attr"` references, entry-point group `q_speace.runtime.plugins` |
| `config.py` | `RunConfig` (pydantic, unknown keys rejected), YAML loader, canonical hash |
| `store.py` | `StateStore`: one SQLite file, `PRAGMA user_version`, ordered migrations |
| `telemetry.py` | JSON log formatter, `EventLog` (logger + `events` table) |
| `resources.py` | `BudgetTracker`, `ModelGateway` (semaphore, timeout, accounting), RSS reader |
| `scheduler.py` | `TickScheduler` |
| `kernel.py` | `Runtime`: the loop, stop handling, checkpoint and resume |
| `builtins.py` | small environments, policies and layers |
| `adapters/dual_speed.py` | policy adapter over `bridge.dual_speed.DualSpeedCognitiveLoop` |
| `cli.py` | `speace` command (`init`, `validate`, `run`, `status`, `events`, `plugins`, `migrate`) |

### 2.2 Tick contract

```
observation = environment.reset()            # or the persisted pending observation on resume
loop:
    stop if: stop requested | stop file | budget exhausted | max_ticks
    for layer in layers:            observation' = layer.before_act(observation')
    if observation'.idle:           layers.on_idle, policy.on_idle, environment.step(noop)
    else:
        action = policy.act(observation')
        for layer in reversed(layers): action = layer.after_act(observation', action)
        next = environment.step(action)
        for layer in layers:        layer.after_step(observation', action, next)
        persist tick, counters, component snapshots, pending observation
    wait scheduler.next_delay(idle, tick duration)   # interruptible by a stop request
```

A layer may ask the policy again through `ctx.reask` (verifier with bounded retry).
Idle ticks are counted but not stored; `max_ticks` counts decision ticks only.

### 2.3 Stop reasons and run status

| Reason | Status | Resumable |
|---|---|---|
| `environment_done`, `max_episodes` | `completed` | no |
| `max_ticks`, `budget:tokens`, `budget:wall_clock`, `budget:memory`, `stop_file`, `stop_requested` | `stopped` | yes |
| `signal:<n>` (SIGINT, SIGTERM) | `interrupted` | yes |
| `error` (unhandled exception; message and traceback logged) | `failed` | yes |

Budgets are per run and cumulative across resumed sessions. Resume restores counters,
components that implement `snapshot()` / `restore()`, and the pending observation.

### 2.4 State store (schema version 2)

`runs` (identity, status, stop reason, config hash and JSON, counters) · `ticks`
(observation, action, reward, duration, layer metrics) · `events` · `kv` (namespaced
key → JSON) · `records` (namespaced append-only log). Layers persist through `kv` and
`records`; no component opens its own database. Migrations are append-only; a file from a
newer schema is refused.

### 2.5 Model access

`ModelGateway` wraps any backend that follows `SpikingBrainCognitiveInterface` (stub or
HTTP client, reused unchanged). Every call waits on one semaphore (`max_concurrency`,
default 1), is clamped to `max_tokens_per_call` and to the remaining token budget, is
bounded by a timeout, and is charged to the run. The gateway has the backend surface, so
existing code that accepts a backend receives the same limits. Backends that report no
input token count are charged an estimate of 4 characters per token.

## 3. Task registry

| ID | Task | Done when | State |
|---|---|---|---|
| T268-01 | This specification and plan | merged | done |
| T268-02 | Lazy package namespace (PEP 562) | `import q_speace` loads 1 module; all 159 names resolve; full suite passes | done |
| T268-03 | Agent contract, layers with null version, component registry and plugins | contract and registry tests pass | done |
| T268-04 | Run configuration file | invalid input rejected; stable hash stored with the run | done |
| T268-05 | Versioned state store with migrations | a schema-1 file migrates with data intact; newer schema refused | done |
| T268-06 | Structured logs and persisted events | no `print` in the package (test) | done |
| T268-07 | Budgets and single model semaphore | six concurrent calls never overlap; token budget stops a run | done |
| T268-08 | Scheduler and long-lived kernel with stop handling and resume | resume repeats and skips no tick; SIGINT, stop file and budgets stop cleanly | done |
| T268-09 | Built-in components and dual-speed adapter | existing loop runs behind the gateway with `max_in_flight == 1` | done |
| T268-10 | `speace` command, examples, guide (`docs/RUNTIME.md`) | CLI tests pass; examples validate | done |
| T268-11 | Verification and publication | ruff, black, mypy (Linux and Windows targets), full pytest; CI on the pull request | local checks done (§5); CI pending the push of `t268-runtime` |

### Deferred (not started; each needs a maintainer decision)

| ID | Task | Why deferred |
|---|---|---|
| T268-20 | Break the package cycles (`bridge`↔`singularity`, `economy`↔`singularity`, `remote_mcp`↔`singularity`) | touches frozen modules; T266 rev. 2 §4 places the physical split after T267 |
| T268-21 | Move the existing SQLite uses (remote MCP service, episodic memory, Stage 1, Stage 2) onto `StateStore` | changes persistence of measured prototypes; overlaps T266-12 |
| T268-22 | Remove the `quantum` imports from `spiking`, `seed`, `self_improvement_cortex` | prerequisite for moving frozen code; same gate as T268-20 |
| T268-23 | `qspace runtime …` alias in the main CLI; replace the 28 legacy `print` calls with the logger | mechanical, wide diff over frozen files |
| T268-24 | Step-wise adapters for the Stage 1 and Stage 2 sandbox agents | these own their episode loop; exposing them per tick is T266-11 (after T267) |
| T268-25 | HTTP control endpoint (health, stop) for the running process | not needed on one notebook; add when a second process must supervise |

## 4. Extension contract (summary; details in `docs/RUNTIME.md`)

A component is a factory `(params, services) -> instance`. Register it with a decorator
(`@environment`, `@policy`, `@layer`), name it in the configuration as
`"package.module:factory"`, or ship an entry point in `q_speace.runtime.plugins` whose
target is `register(registry)`. A layer subclasses `BaseLayer` and overrides only the hooks
it needs; its disabled form is `NullLayer` under the same name.

## 5. Verification (local, 2026-11-28)

| Check | Result |
|---|---|
| `ruff check q_speace tests`, `black --check q_speace tests` | clean |
| `mypy q_speace` (Linux) and `mypy --platform win32 q_speace` | clean, 201 files |
| New tests (`tests/test_t268_runtime*.py`) | 37 passed; 94 % line coverage of `q_speace/runtime` |
| Full suite before T268 (branch `t261-t266-stage-prototypes` + pending CI fix) | 864 passed, 12 skipped |
| Full suite after T268, Python 3.12 and 3.13 | 901 passed, 12 skipped |
| `import q_speace` | 129 modules / ~380 ms → 1 module / ~8 ms |
| Model-free run, modules loaded from `q_speace` | 10, none outside `q_speace.runtime` (test) |

Not verified locally: execution on Windows (covered only by the CI job and by the Windows
type-check target) and a run against the real model server (`model.backend: http`); the
gateway reuses the existing HTTP client unchanged.

## 6. Limits stated plainly

- The runtime makes existing code runnable and bounded; it does not make any agent more
  capable. The `llm` policy with the stub backend only exercises the pipeline.
- The dual-speed adapter builds the loop with default parameters and the T251 ontology. It
  is a wiring check, not an evaluation path.
- Store calls are synchronous SQLite on the event-loop thread: adequate for tick rates of
  a few per second on one machine, not for high-rate streams.
- One process, one event loop, one model instance. No multi-process supervision.
