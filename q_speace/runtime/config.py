"""Run configuration: one YAML file describes one reproducible execution (T268-04)."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

CONFIG_SCHEMA_VERSION = 1
DEFAULT_STORE_PATH = ".q_speace/runtime.sqlite"
STORE_ENV = "Q_SPEACE_RUNTIME_STORE"
ENDPOINT_ENV = "Q_SPEACE_BRAIN_ENDPOINT"


class ConfigError(ValueError):
    """The configuration file is missing, malformed or inconsistent."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RunSection(_Strict):
    name: str = Field(default="run", pattern=r"^[A-Za-z0-9_.-]{1,64}$")
    seed: int = 0
    #: None = run until the environment ends, a budget is hit or a stop is requested.
    max_ticks: int | None = Field(default=None, ge=1)
    max_episodes: int = Field(default=1, ge=1)
    resume: bool = False
    #: Creating this file stops the run at the next tick boundary.
    stop_file: str | None = None


class BudgetSection(_Strict):
    max_tokens: int | None = Field(default=None, ge=1)
    max_wall_s: float | None = Field(default=None, gt=0)
    max_rss_mb: float | None = Field(default=None, gt=16)


class SchedulerSection(_Strict):
    mode: Literal["asap", "fixed", "adaptive"] = "asap"
    period_s: float = Field(default=1.0, ge=0)
    min_period_s: float = Field(default=0.05, ge=0)
    max_period_s: float = Field(default=5.0, gt=0)
    backoff: float = Field(default=2.0, gt=1)

    @model_validator(mode="after")
    def _ordered(self) -> SchedulerSection:
        if self.min_period_s > self.max_period_s:
            raise ValueError("min_period_s must be <= max_period_s")
        return self


class ModelSection(_Strict):
    backend: Literal["none", "stub", "http"] = "none"
    endpoint: str | None = None
    timeout_s: float = Field(default=30.0, gt=0)
    n_classes: int = Field(default=3, ge=2)
    seed: int | None = None
    #: One in-flight call by default: a single model instance behind one semaphore.
    max_concurrency: int = Field(default=1, ge=1)
    max_tokens_per_call: int = Field(default=64, ge=1)


class ComponentSection(_Strict):
    type: str
    params: dict[str, Any] = Field(default_factory=dict)


class LayerSection(ComponentSection):
    name: str | None = None
    #: False keeps the slot and installs the null version (ablation).
    enabled: bool = True

    @property
    def label(self) -> str:
        return self.name or self.type


class StoreSection(_Strict):
    path: str | None = None


class LoggingSection(_Strict):
    level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    json_format: bool = True
    file: str | None = None


class RunConfig(_Strict):
    schema_version: int = CONFIG_SCHEMA_VERSION
    run: RunSection = Field(default_factory=RunSection)
    budget: BudgetSection = Field(default_factory=BudgetSection)
    scheduler: SchedulerSection = Field(default_factory=SchedulerSection)
    model: ModelSection = Field(default_factory=ModelSection)
    environment: ComponentSection
    policy: ComponentSection
    layers: list[LayerSection] = Field(default_factory=list)
    store: StoreSection = Field(default_factory=StoreSection)
    logging: LoggingSection = Field(default_factory=LoggingSection)

    @model_validator(mode="after")
    def _check(self) -> RunConfig:
        if self.schema_version != CONFIG_SCHEMA_VERSION:
            raise ValueError(
                f"unsupported schema_version {self.schema_version} "
                f"(this runtime reads {CONFIG_SCHEMA_VERSION})"
            )
        labels = [layer.label for layer in self.layers]
        if len(labels) != len(set(labels)):
            raise ValueError("layer names must be unique (set 'name' to disambiguate)")
        return self

    def store_path(self) -> Path:
        return Path(self.store.path or os.environ.get(STORE_ENV) or DEFAULT_STORE_PATH)

    def resolved_endpoint(self) -> str | None:
        return self.model.endpoint or os.environ.get(ENDPOINT_ENV) or None

    def canonical_json(self) -> str:
        """Canonical form used for the hash; ``run.resume`` is operational and left out."""
        data = self.model_dump(mode="json")
        data["run"].pop("resume", None)
        return json.dumps(data, sort_keys=True, separators=(",", ":"))

    def digest(self) -> str:
        """SHA-256 of the canonical configuration; stored with every run."""
        return hashlib.sha256(self.canonical_json().encode("utf-8")).hexdigest()


def parse_config(data: Any) -> RunConfig:
    if not isinstance(data, dict):
        raise ConfigError("the configuration must be a mapping at top level")
    try:
        return RunConfig.model_validate(data)
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc


def load_config(path: str | Path) -> RunConfig:
    file = Path(path)
    try:
        text = file.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"cannot read {file}: {exc}") from exc
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"{file} is not valid YAML: {exc}") from exc
    return parse_config(data)


EXAMPLE_CONFIG = """\
# Q-SPEACE runtime configuration (schema 1). Run with:  speace run <this file>
schema_version: 1
run:
  name: example
  seed: 7
  max_ticks: 50
budget:
  max_tokens: 4000
  max_wall_s: 120
  max_rss_mb: 250
scheduler:
  mode: asap            # asap | fixed | adaptive
model:
  backend: stub         # none | stub | http (http reads Q_SPEACE_BRAIN_ENDPOINT if unset)
  max_concurrency: 1
environment:
  type: number_line
  params: {target: 3}
policy:
  type: llm
layers:
  - type: admissible_action_guard
    params: {max_retries: 1}
  - type: episodic_memory
    enabled: true       # false installs the null version (ablation)
"""
