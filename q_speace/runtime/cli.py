"""``speace`` command line (T268-10): start, inspect and maintain runtime runs.

``speace run`` is the one long-lived command: it holds a single event loop until the run
stops. Output goes through ``typer.echo`` (results, stdout) and the structured logger
(events, stderr); nothing is printed directly.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Annotated, Any

import typer

from .config import DEFAULT_STORE_PATH, EXAMPLE_CONFIG, STORE_ENV, ConfigError, load_config
from .kernel import run_config
from .registry import REGISTRY, RegistryError
from .store import StateStore, StoreError

app = typer.Typer(
    name="speace",
    help="Q-SPEACE runtime: run an agent loop from a configuration file.",
    no_args_is_help=True,
    add_completion=False,
)

StoreOption = Annotated[
    Path | None,
    typer.Option(
        "--store", help=f"State store file (default: ${STORE_ENV} or {DEFAULT_STORE_PATH})."
    ),
]


def _fail(message: str) -> typer.Exit:
    typer.echo(f"error: {message}", err=True)
    return typer.Exit(code=2)


def _store_path(store: Path | None) -> Path:
    return store or Path(os.environ.get(STORE_ENV) or DEFAULT_STORE_PATH)


def _echo_json(value: Any) -> None:
    typer.echo(json.dumps(value, indent=2, sort_keys=True, default=str))


@app.command()
def init(
    path: Annotated[Path, typer.Argument(help="Where to write the example configuration.")] = Path(
        "speace.yaml"
    ),
    force: Annotated[bool, typer.Option("--force", help="Overwrite an existing file.")] = False,
) -> None:
    """Write a commented example configuration."""
    if path.exists() and not force:
        raise _fail(f"{path} exists (use --force to overwrite)")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(EXAMPLE_CONFIG, encoding="utf-8")
    typer.echo(f"wrote {path}")


@app.command()
def validate(config: Annotated[Path, typer.Argument(help="Configuration file.")]) -> None:
    """Check a configuration file and every component it names."""
    try:
        cfg = load_config(config)
        REGISTRY.resolve("environment", cfg.environment.type)
        REGISTRY.resolve("policy", cfg.policy.type)
        for section in cfg.layers:
            REGISTRY.resolve("layer", section.type)
    except (ConfigError, RegistryError) as exc:
        raise _fail(str(exc)) from exc
    _echo_json({"valid": True, "name": cfg.run.name, "config_hash": cfg.digest()})


@app.command()
def run(
    config: Annotated[Path, typer.Argument(help="Configuration file.")],
    resume: Annotated[
        bool, typer.Option("--resume", help="Continue the latest unfinished run of this name.")
    ] = False,
    max_ticks: Annotated[
        int | None, typer.Option("--max-ticks", min=1, help="Override run.max_ticks.")
    ] = None,
    store: StoreOption = None,
) -> None:
    """Run the agent loop until it completes, a budget is hit, or a stop is requested."""
    try:
        cfg = load_config(config)
    except ConfigError as exc:
        raise _fail(str(exc)) from exc
    run_updates: dict[str, Any] = {}
    if resume:
        run_updates["resume"] = True
    if max_ticks is not None:
        run_updates["max_ticks"] = max_ticks
    updates: dict[str, Any] = {}
    if run_updates:
        updates["run"] = cfg.run.model_copy(update=run_updates)
    if store is not None:
        updates["store"] = cfg.store.model_copy(update={"path": str(store)})
    if updates:
        cfg = cfg.model_copy(update=updates)
    try:
        summary = run_config(cfg)
    except (RegistryError, StoreError) as exc:
        raise _fail(str(exc)) from exc
    _echo_json(summary.to_dict())
    if summary.status == "failed":
        raise typer.Exit(code=1)


@app.command()
def status(
    store: StoreOption = None,
    limit: Annotated[int, typer.Option("--limit", min=1, help="How many runs to list.")] = 10,
) -> None:
    """List the most recent runs with their status and counters."""
    path = _store_path(store)
    if not path.exists():
        raise _fail(f"no state store at {path}")
    try:
        with StateStore(path) as opened:
            runs = opened.list_runs(limit)
    except StoreError as exc:
        raise _fail(str(exc)) from exc
    keys = ("run_id", "name", "status", "stop_reason", "config_hash", "started_at", "counters")
    _echo_json([{k: r[k] for k in keys} for r in runs])


@app.command()
def events(
    run_id: Annotated[str, typer.Argument(help="Run identifier (see 'speace status').")],
    store: StoreOption = None,
    limit: Annotated[int, typer.Option("--limit", min=1, help="How many events to show.")] = 50,
) -> None:
    """Show the last events of a run, one JSON object per line."""
    path = _store_path(store)
    if not path.exists():
        raise _fail(f"no state store at {path}")
    with StateStore(path) as opened:
        if opened.get_run(run_id) is None:
            raise _fail(f"unknown run {run_id!r}")
        for item in opened.events(run_id, limit):
            typer.echo(json.dumps(item, sort_keys=True, default=str))


@app.command()
def plugins() -> None:
    """List the registered environments, policies and layers."""
    try:
        infos = REGISTRY.describe()
    except RegistryError as exc:
        raise _fail(str(exc)) from exc
    for info in infos:
        typer.echo(f"{info.kind:<12} {info.name:<26} {info.target}  # {info.description}")


@app.command()
def migrate(store: StoreOption = None) -> None:
    """Create the state store or bring it to the current schema version."""
    path = _store_path(store)
    try:
        with StateStore(path) as opened:
            result = {
                "store": str(path),
                "schema_version": opened.schema_version,
                "applied": opened.applied_migrations,
            }
    except StoreError as exc:
        raise _fail(str(exc)) from exc
    _echo_json(result)
