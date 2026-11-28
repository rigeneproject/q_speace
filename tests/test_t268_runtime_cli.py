"""T268 runtime: command line, example configurations and the dual-speed adapter."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from q_speace.runtime import Runtime, StateStore, load_config, parse_config
from q_speace.runtime.cli import app

runner = CliRunner()
EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "runtime"


def payload(text: str) -> Any:
    """Parse the pretty-printed JSON result, ignoring log lines an old Click mixes in."""
    starts = [i for i in (text.rfind("\n{\n"), text.rfind("\n[\n")) if i >= 0]
    return json.loads(text[max(starts) + 1 :] if starts else text)


def test_cli_init_validate_run_status_events(tmp_path: Path) -> None:
    config, store = tmp_path / "speace.yaml", tmp_path / "state.sqlite"
    assert runner.invoke(app, ["init", str(config)]).exit_code == 0
    assert runner.invoke(app, ["init", str(config)]).exit_code == 2  # refuses to overwrite
    validated = runner.invoke(app, ["validate", str(config)])
    assert validated.exit_code == 0 and payload(validated.stdout)["valid"] is True

    first = runner.invoke(app, ["run", str(config), "--store", str(store), "--max-ticks", "2"])
    assert first.exit_code == 0, first.output
    summary = payload(first.stdout)
    assert (summary["status"], summary["stop_reason"], summary["ticks"]) == (
        "stopped",
        "max_ticks",
        2,
    )

    resumed = runner.invoke(app, ["run", str(config), "--store", str(store), "--resume"])
    again = payload(resumed.stdout)
    assert again["run_id"] == summary["run_id"] and again["resumed"] is True
    assert again["ticks"] > 2

    listed = payload(runner.invoke(app, ["status", "--store", str(store)]).stdout)
    assert [r["run_id"] for r in listed] == [summary["run_id"]]
    shown = runner.invoke(app, ["events", summary["run_id"], "--store", str(store)])
    names = [json.loads(line)["event"] for line in shown.stdout.splitlines() if '"id"' in line]
    assert names[0] == "run_started" and "run_resumed" in names and names[-1] == "run_stopped"


def test_cli_reports_errors_with_exit_code_2(tmp_path: Path) -> None:
    missing = tmp_path / "absent.sqlite"
    assert runner.invoke(app, ["status", "--store", str(missing)]).exit_code == 2
    assert runner.invoke(app, ["events", "x", "--store", str(missing)]).exit_code == 2
    assert runner.invoke(app, ["run", str(tmp_path / "none.yaml")]).exit_code == 2
    bad = tmp_path / "bad.yaml"
    bad.write_text("environment: {type: nope}\npolicy: {type: scripted}\n", encoding="utf-8")
    assert runner.invoke(app, ["validate", str(bad)]).exit_code == 2
    failed = runner.invoke(app, ["run", str(bad), "--store", str(tmp_path / "s.sqlite")])
    assert failed.exit_code == 1 and payload(failed.stdout)["status"] == "failed"
    assert runner.invoke(app, ["events", "x", "--store", str(tmp_path / "s.sqlite")]).exit_code == 2


def test_cli_plugins_and_migrate(tmp_path: Path) -> None:
    listed = runner.invoke(app, ["plugins"])
    assert listed.exit_code == 0
    for name in ("number_line", "llm", "dual_speed", "admissible_action_guard"):
        assert name in listed.stdout
    store = tmp_path / "new" / "state.sqlite"
    created = payload(runner.invoke(app, ["migrate", "--store", str(store)]).stdout)
    assert created["applied"] == [1, 2] and created["schema_version"] == 2
    assert (
        json.loads(runner.invoke(app, ["migrate", "--store", str(store)]).stdout)["applied"] == []
    )


@pytest.mark.parametrize(
    "name", ["minimal.yaml", "llm_stub.yaml", "dual_speed.yaml", "service.yaml"]
)
def test_example_configurations_are_valid(name: str) -> None:
    result = runner.invoke(app, ["validate", str(EXAMPLES / name)])
    assert result.exit_code == 0, result.output


async def test_dual_speed_adapter_runs_existing_loop_behind_the_gateway(tmp_path: Path) -> None:
    base = load_config(EXAMPLES / "dual_speed.yaml")
    config = base.model_copy(
        update={
            "store": base.store.model_copy(update={"path": str(tmp_path / "ds.sqlite")}),
            "logging": base.logging.model_copy(update={"level": "ERROR"}),
        }
    )
    summary = await Runtime(config).run()
    assert (summary.status, summary.stop_reason) == ("completed", "environment_done")
    prompts = config.environment.params["prompts"]
    assert summary.ticks == len(prompts)
    assert summary.model_calls >= len(prompts) and summary.max_model_in_flight == 1
    with StateStore(config.store_path()) as store:
        for tick in store.ticks(summary.run_id):
            meta = tick["action"]["meta"]
            assert meta["tier"] in ("fast", "slow") and isinstance(meta["approved"], bool)


async def test_model_policy_without_model_fails_cleanly(tmp_path: Path) -> None:
    config = parse_config(
        {
            "environment": {"type": "echo"},
            "policy": {"type": "llm"},
            "store": {"path": str(tmp_path / "s.sqlite")},
            "logging": {"level": "ERROR"},
        }
    )
    summary = await Runtime(config).run()
    assert summary.status == "failed" and "model.backend" in (summary.error or "")
