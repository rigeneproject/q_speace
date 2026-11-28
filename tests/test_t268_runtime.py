"""T268 runtime: contract, registry, configuration, store, budgets, kernel, resume."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from q_speace.runtime import (
    Action,
    BaseLayer,
    BudgetExceededError,
    BudgetTracker,
    ConfigError,
    ModelGateway,
    ModelUnavailableError,
    Observation,
    Runtime,
    StateStore,
    StoreError,
    TickScheduler,
    load_config,
    parse_config,
)
from q_speace.runtime.registry import RegistryError, default_registry, load_object
from q_speace.runtime.store import MIGRATIONS, SCHEMA_VERSION


def make_config(tmp_path: Path, **sections: Any) -> Any:
    base: dict[str, Any] = {
        "run": {"name": "t"},
        "environment": {"type": "number_line", "params": {"target": 3}},
        "policy": {"type": "scripted", "params": {"actions": ["right"]}},
        "store": {"path": str(tmp_path / "state.sqlite")},
        "logging": {"level": "ERROR"},
    }
    for key, value in sections.items():
        base[key] = {**base.get(key, {}), **value} if isinstance(value, dict) else value
    return parse_config(base)


# ------------------------------------------------------------------ configuration


def test_config_yaml_roundtrip_and_stable_hash(tmp_path: Path) -> None:
    text = (
        "environment: {type: echo}\npolicy: {type: scripted}\n"
        "layers:\n  - {type: episodic_memory, enabled: false}\n"
    )
    file = tmp_path / "run.yaml"
    file.write_text(text, encoding="utf-8")
    first, second = load_config(file), load_config(file)
    assert first.digest() == second.digest()
    assert first.layers[0].enabled is False
    changed = first.model_copy(update={"run": first.run.model_copy(update={"seed": 1})})
    assert changed.digest() != first.digest()


@pytest.mark.parametrize(
    "broken",
    [
        {"environment": {"type": "echo"}},  # policy missing
        {"environment": {"type": "echo"}, "policy": {"type": "x"}, "unknown_section": 1},
        {"environment": {"type": "echo"}, "policy": {"type": "x"}, "schema_version": 99},
        {
            "environment": {"type": "echo"},
            "policy": {"type": "x"},
            "layers": [{"type": "episodic_memory"}, {"type": "episodic_memory"}],
        },
        ["not", "a", "mapping"],
    ],
)
def test_config_rejects_invalid_input(broken: Any) -> None:
    with pytest.raises(ConfigError):
        parse_config(broken)


def test_config_reports_unreadable_or_malformed_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        load_config(tmp_path / "missing.yaml")
    bad = tmp_path / "bad.yaml"
    bad.write_text("a: [1, 2", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(bad)


# ----------------------------------------------------------------------- registry


def test_registry_extension_points() -> None:
    registry = default_registry()
    assert {"echo", "jsonl_queue", "number_line"} <= set(registry.names("environment"))
    registry.register("policy", "custom", lambda params, services: "made", description="d")
    assert registry.create("policy", "custom", {}, None) == "made"  # type: ignore[arg-type]
    by_path = registry.resolve("layer", "q_speace.runtime.builtins:EpisodicMemoryLayer")
    assert by_path.__name__ == "EpisodicMemoryLayer"
    with pytest.raises(RegistryError, match="registered"):
        registry.resolve("policy", "does_not_exist")
    with pytest.raises(RegistryError):
        load_object("no_colon")
    with pytest.raises(RegistryError):
        load_object("q_speace.runtime.builtins:Missing")
    assert any(i.name == "custom" and i.description == "d" for i in registry.describe())


# -------------------------------------------------------------------------- store


def test_store_migrates_old_file_and_keeps_data(tmp_path: Path) -> None:
    path = tmp_path / "old.sqlite"
    conn = sqlite3.connect(path)
    conn.executescript(MIGRATIONS[0][1])
    conn.execute(
        "INSERT INTO runs (run_id, name, status, config_hash, config_json, started_at,"
        " updated_at) VALUES ('r1', 'n', 'stopped', 'h', '{}', 1, 1)"
    )
    conn.execute("PRAGMA user_version = 1")
    conn.commit()
    conn.close()

    with pytest.raises(StoreError, match="migrate"):
        StateStore(path).open(migrate=False)
    with StateStore(path) as store:
        assert store.applied_migrations == [2]
        assert store.schema_version == SCHEMA_VERSION
        assert store.get_run("r1")["status"] == "stopped"  # type: ignore[index]
        store.append_record("ns", {"a": 1}, run_id="r1", tick=1)
        assert store.records("ns")[0]["payload"] == {"a": 1}
    with StateStore(path) as store:
        assert store.applied_migrations == []


def test_store_refuses_newer_schema_and_roundtrips_state(tmp_path: Path) -> None:
    path = tmp_path / "s.sqlite"
    with StateStore(path) as store:
        store.kv_set("ns", "k", {"v": [1, 2]})
        store.kv_set("ns", "k", {"v": [3]})
        assert store.kv_get("ns", "k") == {"v": [3]}
        assert store.kv_get("ns", "absent", "default") == "default"
        assert store.kv_items("ns") == {"k": {"v": [3]}}
        for i in range(5):
            store.append_record("log", i)
        assert [r["payload"] for r in store.records("log", limit=2)] == [3, 4]
    conn = sqlite3.connect(path)
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    conn.close()
    with pytest.raises(StoreError, match="newer"):
        StateStore(path).open()
    with pytest.raises(StoreError, match="not open"):
        _ = StateStore(path).conn


# ---------------------------------------------------------------------- resources


class SlowBackend:
    backend_name = "slow"

    def __init__(self, delay: float = 0.01) -> None:
        self.delay = delay
        self.active = 0
        self.max_active = 0

    async def think(self, prompt: str, phi: float, n_tokens: int, history: Any) -> Any:
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        await asyncio.sleep(self.delay)
        self.active -= 1
        return type("R", (), {"text": "right", "n_tokens": n_tokens, "metadata": {}})()


async def test_gateway_serialises_calls_and_charges_budget() -> None:
    backend, budget = SlowBackend(), BudgetTracker(max_tokens=10_000)
    gateway = ModelGateway(backend, budget, max_concurrency=1, max_tokens_per_call=8)
    await asyncio.gather(*(gateway.think("p" * 40, n_tokens=32) for _ in range(6)))
    assert backend.max_active == 1 and gateway.max_in_flight == 1
    assert budget.model_calls == 6
    assert budget.tokens_out == 6 * 8  # clamped to max_tokens_per_call
    assert budget.tokens_in == 6 * 10  # 40 characters, about 4 per token


async def test_gateway_enforces_token_budget_and_timeout() -> None:
    budget = BudgetTracker(max_tokens=30)
    gateway = ModelGateway(SlowBackend(), budget, max_tokens_per_call=64)
    await gateway.think("abcd", n_tokens=64)  # clamped to the 30 remaining
    assert budget.tokens >= 30 and budget.exceeded() == "budget:tokens"
    with pytest.raises(BudgetExceededError):
        await gateway.think("abcd")
    slow = ModelGateway(SlowBackend(delay=0.5), BudgetTracker(), timeout_s=0.02)
    with pytest.raises(ModelUnavailableError):
        await slow.think("abcd")


def test_budget_reasons_and_scheduler_modes() -> None:
    assert BudgetTracker(max_ticks=2, ticks=2).exceeded() == "max_ticks"
    assert BudgetTracker(max_wall_s=5.0, carried_wall_s=6.0).exceeded() == "budget:wall_clock"
    assert BudgetTracker(max_rss_mb=17.0).exceeded() == "budget:memory"
    assert BudgetTracker().exceeded() is None

    assert TickScheduler(mode="asap").next_delay(idle=True, tick_duration_s=0.0) == 0.0
    fixed = TickScheduler(mode="fixed", period_s=1.0)
    assert fixed.next_delay(idle=False, tick_duration_s=0.25) == pytest.approx(0.75)
    adaptive = TickScheduler(mode="adaptive", period_s=1.0, min_period_s=0.1, max_period_s=4.0)
    idle = [adaptive.next_delay(idle=True, tick_duration_s=0.0) for _ in range(4)]
    assert idle == [2.0, 4.0, 4.0, 4.0]
    assert adaptive.next_delay(idle=False, tick_duration_s=0.0) == pytest.approx(0.1)
    assert adaptive.next_delay(idle=True, tick_duration_s=0.0) == pytest.approx(0.2)
    assert adaptive.next_delay(idle=False, tick_duration_s=0.04) == pytest.approx(0.06)
    assert adaptive.rate_hz == pytest.approx(10.0)
    with pytest.raises(ValueError):
        TickScheduler(mode="other")


# ------------------------------------------------------------------------- kernel


async def test_run_completes_and_persists_every_tick(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    summary = await Runtime(config).run()
    assert (summary.status, summary.stop_reason) == ("completed", "environment_done")
    assert (summary.ticks, summary.total_reward, summary.episodes) == (3, 1.0, 1)
    assert summary.config_hash == config.digest()
    with StateStore(config.store_path()) as store:
        ticks = store.ticks(summary.run_id)
        assert [t["action"]["name"] for t in ticks] == ["right"] * 3
        assert ticks[-1]["done"] is True and ticks[0]["observation"]["text"].startswith(
            "position=0"
        )
        names = [e["event"] for e in store.events(summary.run_id)]
        assert names == ["run_started", "episode_done", "run_stopped"]
        assert store.get_run(summary.run_id)["counters"]["ticks"] == 3  # type: ignore[index]


async def test_disabled_layer_is_replaced_by_null_version(tmp_path: Path) -> None:
    def config(enabled: bool, sub: str) -> Any:
        return make_config(
            tmp_path / sub,
            run={"name": "ablation", "max_ticks": 6},
            policy={"type": "scripted", "params": {"actions": ["jump"]}},
            layers=[
                {
                    "type": "admissible_action_guard",
                    "enabled": enabled,
                    "params": {"max_retries": 1},
                }
            ],
        )

    on_cfg, off_cfg = config(True, "on"), config(False, "off")
    on, off = await Runtime(on_cfg).run(), await Runtime(off_cfg).run()
    # Guard on: 'jump' is rejected, retried once, then falls back to the first admissible action.
    assert (on.status, on.stop_reason, on.ticks) == ("stopped", "max_ticks", 6)
    with StateStore(on_cfg.store_path()) as store:
        tick = store.ticks(on.run_id)[0]
        assert tick["action"]["name"] == "left"
        assert tick["metrics"] == {
            "guard_rejected": 1.0,
            "guard_retries": 1.0,
            "guard_fallback": 1.0,
        }
    # Guard off: same pipeline shape, the invalid action reaches the environment untouched.
    with StateStore(off_cfg.store_path()) as store:
        tick = store.ticks(off.run_id)[0]
        assert tick["action"]["name"] == "jump" and tick["metrics"] == {}
        started = store.events(off.run_id)[0]
        assert started["payload"]["layers"] == ["admissible_action_guard:null"]


async def test_token_budget_stops_llm_run_and_semaphore_holds(tmp_path: Path) -> None:
    config = make_config(
        tmp_path,
        run={"name": "budget", "max_ticks": 50},
        budget={"max_tokens": 120},
        model={"backend": "stub", "max_tokens_per_call": 8},
        environment={"type": "number_line", "params": {"target": 9, "limit": 9}},
        policy={"type": "llm", "params": {"n_tokens": 8}},
        layers=[{"type": "admissible_action_guard"}, {"type": "episodic_memory"}],
    )
    summary = await Runtime(config).run()
    assert (summary.status, summary.stop_reason) == ("stopped", "budget:tokens")
    assert summary.tokens_in + summary.tokens_out >= 120
    assert 0 < summary.ticks < 50 and summary.max_model_in_flight == 1


async def test_resume_continues_same_run_from_persisted_state(tmp_path: Path) -> None:
    first_cfg = make_config(tmp_path, run={"name": "resumable", "max_ticks": 2})
    first = await Runtime(first_cfg).run()
    assert (first.status, first.stop_reason, first.ticks) == ("stopped", "max_ticks", 2)

    second_cfg = make_config(tmp_path, run={"name": "resumable", "resume": True})
    second = await Runtime(second_cfg).run()
    assert second.run_id == first.run_id and second.resumed is True
    assert (second.status, second.ticks, second.total_reward) == ("completed", 3, 1.0)
    with StateStore(second_cfg.store_path()) as store:
        positions = [t["observation"]["data"]["position"] for t in store.ticks(first.run_id)]
        assert positions == [0, 1, 2]  # no tick repeated, none skipped

    third = await Runtime(second_cfg).run()  # a completed run is not resumed
    assert third.run_id != first.run_id and third.resumed is False


async def test_episodic_memory_is_shared_across_runs_of_the_same_name(tmp_path: Path) -> None:
    config = make_config(tmp_path, run={"name": "mem"}, layers=[{"type": "episodic_memory"}])
    first = await Runtime(config).run()
    second = await Runtime(config).run()
    with StateStore(config.store_path()) as store:
        assert "memory" not in store.ticks(first.run_id)[0]["observation"]["data"]
        seen = store.ticks(second.run_id)[0]
        assert len(seen["observation"]["data"]["memory"]) == 3
        assert seen["metrics"]["memory_hits"] == 3.0


class IdleProbe(BaseLayer):
    """Test layer: runs a callback on the n-th idle tick (deterministic, no sleeps)."""

    def __init__(self, callback: Any, at: int = 1) -> None:
        self.callback, self.at, self.calls = callback, at, 0

    async def on_idle(self, ctx: Any) -> None:
        self.calls += 1
        if self.calls == self.at:
            self.callback()


def probe_registry(callback: Any, at: int = 1) -> Any:
    registry = default_registry()
    registry.register("layer", "idle_probe", lambda params, services: IdleProbe(callback, at))
    return registry


async def test_queue_environment_idles_then_processes_and_shuts_down(tmp_path: Path) -> None:
    inbox, outbox = tmp_path / "in.jsonl", tmp_path / "out.jsonl"
    config = make_config(
        tmp_path,
        run={"name": "service"},
        scheduler={
            "mode": "adaptive",
            "period_s": 2.0,
            "min_period_s": 0.005,
            "max_period_s": 4.0,
        },
        environment={"type": "jsonl_queue", "params": {"inbox": str(inbox), "outbox": str(outbox)}},
        policy={"type": "first_admissible"},
        layers=[{"type": "idle_probe"}],
    )

    def feed() -> None:  # runs on the first idle tick, so the service has provably waited
        lines = [{"id": 1, "text": "hello"}, {"id": 2, "text": "x", "admissible_actions": ["a"]}]
        with inbox.open("a", encoding="utf-8") as handle:
            for line in lines:
                handle.write(json.dumps(line) + "\n")
            handle.write("not json\n")
            handle.write(json.dumps({"control": "shutdown"}) + "\n")

    summary = await Runtime(config, registry=probe_registry(feed)).run()
    assert (summary.status, summary.stop_reason) == ("completed", "environment_done")
    assert summary.idle_ticks == 1 and summary.ticks == 3
    assert summary.wall_s < 1.5  # work found on an idle poll is not delayed by the backoff
    replies = [json.loads(line) for line in outbox.read_text(encoding="utf-8").splitlines()]
    assert [(r["id"], r["action"], r["text"]) for r in replies] == [
        (1, "respond", "hello"),
        (2, "a", ""),
    ]


async def test_stop_file_and_wall_clock_budget_stop_an_idle_service(tmp_path: Path) -> None:
    stop_file = tmp_path / "stop"
    params = {"inbox": str(tmp_path / "none.jsonl"), "outbox": str(tmp_path / "o.jsonl")}
    by_file = make_config(
        tmp_path,
        run={"name": "svc", "stop_file": str(stop_file)},
        scheduler={"mode": "fixed", "period_s": 0.005},
        environment={"type": "jsonl_queue", "params": params},
        layers=[{"type": "idle_probe"}],
    )
    registry = probe_registry(lambda: stop_file.write_text("", encoding="utf-8"), at=2)
    summary = await Runtime(by_file, registry=registry).run()
    assert (summary.status, summary.stop_reason, summary.ticks) == ("stopped", "stop_file", 0)
    assert summary.idle_ticks == 2

    by_clock = make_config(
        tmp_path / "clock",
        budget={"max_wall_s": 0.05},
        scheduler={"mode": "fixed", "period_s": 0.005},
        environment={"type": "jsonl_queue", "params": params},
    )
    assert (await Runtime(by_clock).run()).stop_reason == "budget:wall_clock"


class ExplodingLayer(BaseLayer):
    def __init__(self, params: Any, services: Any) -> None:
        self.stopped = False

    async def before_act(self, observation: Observation, ctx: Any) -> Observation:
        if ctx.tick == 2:
            raise RuntimeError("boom")
        return observation


async def test_component_error_is_recorded_as_failed_run(tmp_path: Path) -> None:
    registry = default_registry()
    registry.register("layer", "exploding", ExplodingLayer)
    config = make_config(tmp_path, layers=[{"type": "exploding"}])
    summary = await Runtime(config, registry=registry).run()
    assert (summary.status, summary.stop_reason, summary.ticks) == ("failed", "error", 1)
    assert summary.error == "RuntimeError: boom"
    with StateStore(config.store_path()) as store:
        last = store.events(summary.run_id)[-1]
        assert last["level"] == "ERROR" and last["payload"]["status"] == "failed"
    unknown = make_config(tmp_path / "u", policy={"type": "nope"})
    assert (await Runtime(unknown).run()).status == "failed"


def test_request_stop_before_start_and_action_helpers(tmp_path: Path) -> None:
    runtime = Runtime(make_config(tmp_path))
    runtime.request_stop("operator")
    summary = asyncio.run(runtime.run())
    assert (summary.status, summary.stop_reason, summary.ticks) == ("stopped", "operator", 0)
    assert Action().is_noop and Action(name="x").to_dict()["name"] == "x"
    obs = Observation(text="t", data={"a": 1}, admissible_actions=("x",), reward=0.5)
    assert Observation.from_dict(obs.to_dict()) == obs


@pytest.mark.skipif(sys.platform == "win32", reason="os.kill(SIGINT) semantics differ on Windows")
def test_sigint_stops_the_loop_cleanly(tmp_path: Path) -> None:
    config = make_config(
        tmp_path,
        scheduler={"mode": "fixed", "period_s": 0.01},
        environment={"type": "jsonl_queue", "params": {"inbox": str(tmp_path / "none.jsonl")}},
        layers=[{"type": "idle_probe"}],
    )
    registry = probe_registry(lambda: os.kill(os.getpid(), signal.SIGINT), at=2)
    summary = asyncio.run(Runtime(config, registry=registry).run())
    assert (summary.status, summary.stop_reason) == ("interrupted", f"signal:{int(signal.SIGINT)}")
    assert signal.getsignal(signal.SIGINT) is not None  # previous handler restored


# -------------------------------------------------------------- import boundaries

FROZEN = (
    "quantum",
    "radio",
    "economy",
    "ptaa",
    "singularity",
    "seed",
    "orchestrator",
    "remote_mcp",
)

_BOUNDARY_SCRIPT = """
import asyncio, json, sys
import q_speace
assert not [m for m in sys.modules if m.startswith("q_speace.")], "package import is not lazy"
from q_speace.runtime import Runtime, parse_config
cfg = parse_config({
    "environment": {"type": "number_line"},
    "policy": {"type": "scripted", "params": {"actions": ["right"]}},
    "layers": [{"type": "admissible_action_guard"}, {"type": "episodic_memory"}],
    "store": {"path": sys.argv[1]}, "logging": {"level": "ERROR"},
})
summary = asyncio.run(Runtime(cfg).run())
print(json.dumps({"status": summary.status,
                  "modules": sorted(m for m in sys.modules if m.startswith("q_speace"))}))
"""


def test_runtime_core_does_not_import_frozen_modules(tmp_path: Path) -> None:
    out = subprocess.run(
        [sys.executable, "-c", _BOUNDARY_SCRIPT, str(tmp_path / "b.sqlite")],
        capture_output=True,
        text=True,
        check=True,
    )
    result = json.loads(out.stdout.strip().splitlines()[-1])
    assert result["status"] == "completed"
    modules = set(result["modules"])
    assert all(m == "q_speace" or m.startswith("q_speace.runtime") for m in modules), modules
    assert not [m for m in modules if m.split(".")[1:2] and m.split(".")[1] in FROZEN]


def test_runtime_sources_do_not_print() -> None:
    root = Path(__file__).resolve().parents[1] / "q_speace" / "runtime"
    offenders = [p.name for p in root.rglob("*.py") if "print(" in p.read_text(encoding="utf-8")]
    assert offenders == []


# ------------------------------------------------------- plugins, idle hooks, episodes


def test_decorators_and_entry_point_plugins(monkeypatch: pytest.MonkeyPatch) -> None:
    from q_speace.runtime import registry as reg

    @reg.environment("t268_env", "test environment")
    def make_env(params: Any, services: Any) -> str:
        return "env"

    @reg.policy("t268_policy")
    def make_policy(params: Any, services: Any) -> str:
        return "policy"

    @reg.layer("t268_layer")
    def make_layer(params: Any, services: Any) -> str:
        return "layer"

    try:
        assert reg.REGISTRY.create("environment", "t268_env", {}, None) == "env"  # type: ignore[arg-type]
        assert "t268_policy" in reg.REGISTRY.names("policy")
        assert "t268_layer" in reg.REGISTRY.names("layer")
    finally:
        for key in (
            ("environment", "t268_env"),
            ("policy", "t268_policy"),
            ("layer", "t268_layer"),
        ):
            reg.REGISTRY._items.pop(key, None)  # type: ignore[arg-type]

    class EntryPoint:
        def __init__(self, name: str, hook: Any) -> None:
            self.name, self._hook = name, hook

        def load(self) -> Any:
            return self._hook

    def good(registry: reg.Registry) -> None:
        registry.register("policy", "from_plugin", lambda params, services: "plugged")

    def bad(registry: reg.Registry) -> None:
        raise RuntimeError("broken plugin")

    monkeypatch.setattr(reg.metadata, "entry_points", lambda group: [EntryPoint("good", good)])
    registry = reg.default_registry()
    assert registry.create("policy", "from_plugin", {}, None) == "plugged"  # type: ignore[arg-type]
    assert registry.load_entry_points() == 0  # loaded once

    monkeypatch.setattr(reg.metadata, "entry_points", lambda group: [EntryPoint("bad", bad)])
    with pytest.raises(RegistryError, match="bad"):
        reg.default_registry().describe()
    with pytest.raises(RegistryError):
        registry.register("unknown_kind", "x", make_env)  # type: ignore[arg-type]
    with pytest.raises(RegistryError):
        registry.register("policy", "bad:name", make_policy)


class IdlePolicy:
    calls = 0

    def __init__(self, params: Any, services: Any) -> None:
        return None

    async def act(self, observation: Observation, ctx: Any) -> Action:
        return Action(name="respond")

    async def on_idle(self, ctx: Any) -> None:
        type(self).calls += 1


async def test_idle_ticks_call_maintenance_hooks_and_skip_the_policy(tmp_path: Path) -> None:
    config = make_config(
        tmp_path,
        scheduler={"mode": "fixed", "period_s": 0.005},
        environment={"type": "jsonl_queue", "params": {"inbox": str(tmp_path / "none.jsonl")}},
        policy={"type": "idle_policy"},
        layers=[{"type": "idle_probe"}],
    )
    runtime = Runtime(config)
    runtime.registry = probe_registry(lambda: runtime.request_stop("operator"), at=3)
    runtime.registry.register("policy", "idle_policy", IdlePolicy)
    summary = await runtime.run()
    assert (summary.stop_reason, summary.ticks, summary.idle_ticks) == ("operator", 0, 3)
    assert IdlePolicy.calls == 3


async def test_multiple_episodes_reset_the_environment(tmp_path: Path) -> None:
    config = make_config(tmp_path, run={"name": "episodes", "max_episodes": 2})
    summary = await Runtime(config).run()
    assert (summary.status, summary.stop_reason) == ("completed", "max_episodes")
    assert (summary.episodes, summary.ticks, summary.total_reward) == (2, 6, 2.0)
