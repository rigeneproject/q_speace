"""Structured logging and persisted events (T268-06).

Every notable fact of a run is one event: a JSON line on the logger ``q_speace.runtime``
and one row in the ``events`` table. The runtime never calls ``print``.
"""

from __future__ import annotations

import json
import logging
import sys
import time
from pathlib import Path
from typing import Any

from .store import StateStore

LOGGER_NAME = "q_speace.runtime"
_HANDLER_TAG = "_q_speace_runtime_handler"


class JsonFormatter(logging.Formatter):
    """One JSON object per line: ts, level, logger, event, plus the event fields."""

    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, Any] = {
            "ts": round(record.created, 6),
            "level": record.levelname,
            "logger": record.name,
            "event": record.getMessage(),
        }
        fields = getattr(record, "fields", None)
        if isinstance(fields, dict):
            entry.update(fields)
        if record.exc_info:
            entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(entry, sort_keys=True, default=str)


def configure_logging(
    level: str = "INFO", *, json_format: bool = True, file: str | None = None
) -> logging.Logger:
    """Install the runtime handlers (idempotent) and return the runtime logger."""
    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(level)
    logger.propagate = False
    for handler in list(logger.handlers):
        if getattr(handler, _HANDLER_TAG, False):
            logger.removeHandler(handler)
            handler.close()
    formatter: logging.Formatter = (
        JsonFormatter()
        if json_format
        else logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    )
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stderr)]
    if file:
        Path(file).parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(file, encoding="utf-8"))
    for handler in handlers:
        handler.setFormatter(formatter)
        setattr(handler, _HANDLER_TAG, True)
        logger.addHandler(handler)
    return logger


class EventLog:
    """Writes each event to the logger and to the state store."""

    def __init__(self, store: StateStore, run_id: str, logger: logging.Logger) -> None:
        self._store = store
        self._run_id = run_id
        self._logger = logger
        self.count = 0

    def emit(
        self,
        event: str,
        *,
        tick: int | None = None,
        component: str = "kernel",
        level: str = "INFO",
        **payload: Any,
    ) -> None:
        self.count += 1
        fields = {"run_id": self._run_id, "component": component, **payload}
        if tick is not None:
            fields["tick"] = tick
        self._logger.log(
            logging.getLevelName(level) if isinstance(level, str) else level,
            event,
            extra={"fields": fields},
        )
        self._store.log_event(
            self._run_id, event, tick=tick, level=level, component=component, payload=payload
        )


def utc_stamp() -> str:
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
