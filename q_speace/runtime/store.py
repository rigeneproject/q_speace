"""Single versioned state store of the runtime (T268-05).

One SQLite file holds runs, ticks, events and all component state. The schema version is
kept in ``PRAGMA user_version``; migrations are ordered, applied in one transaction each,
and never edited after release (add a new one instead). A file written by a newer runtime
is refused rather than guessed at.

Component state goes through two generic tables so that a new layer never needs its own
database: ``kv`` (namespaced key -> JSON value) and ``records`` (namespaced append-only log).
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any

MIGRATIONS: tuple[tuple[int, str], ...] = (
    (
        1,
        """
        CREATE TABLE runs (
            run_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            status TEXT NOT NULL,
            stop_reason TEXT,
            config_hash TEXT NOT NULL,
            config_json TEXT NOT NULL,
            started_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            ended_at REAL,
            counters_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE INDEX runs_by_name ON runs (name, started_at);
        CREATE TABLE ticks (
            run_id TEXT NOT NULL REFERENCES runs (run_id),
            tick INTEGER NOT NULL,
            ts REAL NOT NULL,
            episode INTEGER NOT NULL,
            observation_json TEXT NOT NULL,
            action_json TEXT NOT NULL,
            reward REAL NOT NULL,
            done INTEGER NOT NULL,
            duration_ms REAL NOT NULL,
            metrics_json TEXT NOT NULL DEFAULT '{}',
            PRIMARY KEY (run_id, tick)
        );
        CREATE TABLE events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT NOT NULL,
            tick INTEGER,
            ts REAL NOT NULL,
            level TEXT NOT NULL,
            component TEXT NOT NULL,
            event TEXT NOT NULL,
            payload_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE INDEX events_by_run ON events (run_id, id);
        CREATE TABLE kv (
            namespace TEXT NOT NULL,
            key TEXT NOT NULL,
            value_json TEXT NOT NULL,
            updated_at REAL NOT NULL,
            PRIMARY KEY (namespace, key)
        );
        """,
    ),
    (
        2,
        """
        CREATE TABLE records (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            namespace TEXT NOT NULL,
            run_id TEXT,
            tick INTEGER,
            ts REAL NOT NULL,
            payload_json TEXT NOT NULL
        );
        CREATE INDEX records_by_namespace ON records (namespace, id);
        """,
    ),
)
SCHEMA_VERSION = MIGRATIONS[-1][0]


class StoreError(RuntimeError):
    """The store cannot be opened or is from an incompatible schema."""


def _dumps(value: Any) -> str:
    return json.dumps(value, sort_keys=True, default=str)


class StateStore:
    """Synchronous SQLite store; calls are short and made from the event-loop thread."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._conn: sqlite3.Connection | None = None
        self.applied_migrations: list[int] = []

    # -- lifecycle ---------------------------------------------------------
    def open(self, *, migrate: bool = True) -> StateStore:
        if self._conn is not None:
            return self
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.path), timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        self._conn = conn
        version = self.schema_version
        if version > SCHEMA_VERSION:
            self.close()
            raise StoreError(
                f"{self.path} has schema {version}, newer than this runtime ({SCHEMA_VERSION})"
            )
        if migrate:
            self.applied_migrations = self.migrate()
        elif version < SCHEMA_VERSION:
            self.close()
            raise StoreError(
                f"{self.path} has schema {version}; run 'speace migrate' to reach {SCHEMA_VERSION}"
            )
        return self

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> StateStore:
        return self.open()

    def __exit__(self, *exc: object) -> None:
        self.close()

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise StoreError("store is not open")
        return self._conn

    @property
    def schema_version(self) -> int:
        return int(self.conn.execute("PRAGMA user_version").fetchone()[0])

    def migrate(self) -> list[int]:
        """Apply pending migrations in order; return the versions applied."""
        applied = []
        for version, sql in MIGRATIONS:
            if version <= self.schema_version:
                continue
            statements = [s.strip() for s in sql.split(";") if s.strip()]
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                for statement in statements:
                    self.conn.execute(statement)
                self.conn.execute(f"PRAGMA user_version = {int(version)}")
                self.conn.execute("COMMIT")
            except sqlite3.Error as exc:
                self.conn.execute("ROLLBACK")
                raise StoreError(f"migration {version} failed: {exc}") from exc
            applied.append(version)
        return applied

    # -- runs --------------------------------------------------------------
    def create_run(self, run_id: str, name: str, config_hash: str, config_json: str) -> None:
        now = time.time()
        self.conn.execute(
            "INSERT INTO runs (run_id, name, status, config_hash, config_json, started_at,"
            " updated_at) VALUES (?, ?, 'running', ?, ?, ?, ?)",
            (run_id, name, config_hash, config_json, now, now),
        )

    def update_run(
        self,
        run_id: str,
        *,
        status: str | None = None,
        stop_reason: str | None = None,
        counters: dict[str, Any] | None = None,
        ended: bool = False,
    ) -> None:
        now = time.time()
        sets: list[str] = ["updated_at = ?"]
        args: list[Any] = [now]
        if status is not None:
            sets.append("status = ?")
            args.append(status)
            sets.append("stop_reason = ?")
            args.append(stop_reason)
        if counters is not None:
            sets.append("counters_json = ?")
            args.append(_dumps(counters))
        if ended:
            sets.append("ended_at = ?")
            args.append(now)
        self.conn.execute(f"UPDATE runs SET {', '.join(sets)} WHERE run_id = ?", (*args, run_id))

    @staticmethod
    def _run_row(row: sqlite3.Row) -> dict[str, Any]:
        out = dict(row)
        out["counters"] = json.loads(out.pop("counters_json"))
        return out

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        return self._run_row(row) if row else None

    def latest_run(self, name: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM runs WHERE name = ? ORDER BY started_at DESC, rowid DESC LIMIT 1",
            (name,),
        ).fetchone()
        return self._run_row(row) if row else None

    def list_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM runs ORDER BY started_at DESC, rowid DESC LIMIT ?", (limit,)
        ).fetchall()
        return [self._run_row(r) for r in rows]

    # -- ticks -------------------------------------------------------------
    def append_tick(
        self,
        run_id: str,
        tick: int,
        *,
        episode: int,
        observation: dict[str, Any],
        action: dict[str, Any],
        reward: float,
        done: bool,
        duration_ms: float,
        metrics: dict[str, float],
    ) -> None:
        self.conn.execute(
            "INSERT INTO ticks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                run_id,
                tick,
                time.time(),
                episode,
                _dumps(observation),
                _dumps(action),
                float(reward),
                int(done),
                float(duration_ms),
                _dumps(metrics),
            ),
        )

    def ticks(self, run_id: str, limit: int = 1000) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM ticks WHERE run_id = ? ORDER BY tick LIMIT ?", (run_id, limit)
        ).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            for key in ("observation", "action", "metrics"):
                item[key] = json.loads(item.pop(f"{key}_json"))
            item["done"] = bool(item["done"])
            out.append(item)
        return out

    # -- events ------------------------------------------------------------
    def log_event(
        self,
        run_id: str,
        event: str,
        *,
        tick: int | None = None,
        level: str = "INFO",
        component: str = "kernel",
        payload: dict[str, Any] | None = None,
    ) -> None:
        self.conn.execute(
            "INSERT INTO events (run_id, tick, ts, level, component, event, payload_json)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (run_id, tick, time.time(), level, component, event, _dumps(payload or {})),
        )

    def events(self, run_id: str, limit: int = 100) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM (SELECT * FROM events WHERE run_id = ? ORDER BY id DESC LIMIT ?)"
            " ORDER BY id",
            (run_id, limit),
        ).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            item["payload"] = json.loads(item.pop("payload_json"))
            out.append(item)
        return out

    # -- component state ---------------------------------------------------
    def kv_set(self, namespace: str, key: str, value: Any) -> None:
        self.conn.execute(
            "INSERT INTO kv VALUES (?, ?, ?, ?) ON CONFLICT (namespace, key) DO UPDATE SET"
            " value_json = excluded.value_json, updated_at = excluded.updated_at",
            (namespace, key, _dumps(value), time.time()),
        )

    def kv_get(self, namespace: str, key: str, default: Any = None) -> Any:
        row = self.conn.execute(
            "SELECT value_json FROM kv WHERE namespace = ? AND key = ?", (namespace, key)
        ).fetchone()
        return json.loads(row[0]) if row else default

    def kv_items(self, namespace: str) -> dict[str, Any]:
        rows = self.conn.execute(
            "SELECT key, value_json FROM kv WHERE namespace = ? ORDER BY key", (namespace,)
        ).fetchall()
        return {r[0]: json.loads(r[1]) for r in rows}

    def append_record(
        self, namespace: str, payload: Any, *, run_id: str | None = None, tick: int | None = None
    ) -> None:
        self.conn.execute(
            "INSERT INTO records (namespace, run_id, tick, ts, payload_json) VALUES (?, ?, ?, ?, ?)",
            (namespace, run_id, tick, time.time(), _dumps(payload)),
        )

    def records(self, namespace: str, limit: int = 100) -> list[dict[str, Any]]:
        """Most recent ``limit`` records of a namespace, oldest first."""
        rows = self.conn.execute(
            "SELECT * FROM (SELECT * FROM records WHERE namespace = ? ORDER BY id DESC LIMIT ?)"
            " ORDER BY id",
            (namespace, limit),
        ).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            item["payload"] = json.loads(item.pop("payload_json"))
            out.append(item)
        return out
