"""SQLite persistence: tenants, versioned prompts, the call ledger and the response cache.

SQLite keeps the project dependency-free and easy to run; every query here is plain SQL
so swapping in Postgres later is a driver change, not a redesign.
"""

from __future__ import annotations

import sqlite3
import threading
from datetime import UTC, datetime

SCHEMA = """
CREATE TABLE IF NOT EXISTS tenants (
    id TEXT PRIMARY KEY,
    api_key TEXT UNIQUE NOT NULL,
    monthly_budget_usd REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS prompts (
    name TEXT NOT NULL,
    version INTEGER NOT NULL,
    template TEXT NOT NULL,
    model TEXT NOT NULL,
    max_tokens INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (name, version)
);
CREATE TABLE IF NOT EXISTS calls (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL REFERENCES tenants(id),
    prompt_name TEXT NOT NULL,
    prompt_version INTEGER NOT NULL,
    variables TEXT NOT NULL,
    model TEXT NOT NULL,
    output TEXT NOT NULL,
    input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    cost_usd REAL NOT NULL,
    latency_ms REAL NOT NULL,
    cached INTEGER NOT NULL,
    replay_of TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS calls_by_tenant_time ON calls (tenant_id, created_at);
CREATE TABLE IF NOT EXISTS cache (
    key TEXT PRIMARY KEY,
    model TEXT NOT NULL,
    output TEXT NOT NULL,
    input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL
);
"""


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def month_start() -> str:
    now = datetime.now(UTC)
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat(timespec="milliseconds")


class Store:
    def __init__(self, path: str = ":memory:") -> None:
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()  # FastAPI runs sync routes on a thread pool
        with self._lock:
            self._db.executescript(SCHEMA)

    def _query(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, params).fetchall()

    def _write(self, sql: str, params: tuple = ()) -> None:
        with self._lock, self._db:
            self._db.execute(sql, params)

    # tenants
    def add_tenant(self, tenant_id: str, api_key: str, budget: float) -> None:
        self._write("INSERT INTO tenants VALUES (?, ?, ?)", (tenant_id, api_key, budget))

    def tenant_by_key(self, api_key: str) -> sqlite3.Row | None:
        rows = self._query("SELECT * FROM tenants WHERE api_key = ?", (api_key,))
        return rows[0] if rows else None

    def tenant_by_id(self, tenant_id: str) -> sqlite3.Row | None:
        rows = self._query("SELECT * FROM tenants WHERE id = ?", (tenant_id,))
        return rows[0] if rows else None

    def tenant_ids(self) -> list[str]:
        return [r["id"] for r in self._query("SELECT id FROM tenants ORDER BY id")]

    def spent_this_month(self, tenant_id: str) -> float:
        rows = self._query(
            "SELECT COALESCE(SUM(cost_usd), 0) AS s FROM calls WHERE tenant_id = ? AND created_at >= ?",
            (tenant_id, month_start()),
        )
        return rows[0]["s"]

    # prompts
    def add_prompt_version(self, name: str, template: str, model: str, max_tokens: int) -> int:
        with self._lock, self._db:
            row = self._db.execute(
                "SELECT COALESCE(MAX(version), 0) AS v FROM prompts WHERE name = ?", (name,)
            ).fetchone()
            version = row["v"] + 1
            self._db.execute(
                "INSERT INTO prompts VALUES (?, ?, ?, ?, ?, ?)", (name, version, template, model, max_tokens, utc_now())
            )
        return version

    def prompt(self, name: str, version: int | None = None) -> sqlite3.Row | None:
        if version is None:
            rows = self._query("SELECT * FROM prompts WHERE name = ? ORDER BY version DESC LIMIT 1", (name,))
        else:
            rows = self._query("SELECT * FROM prompts WHERE name = ? AND version = ?", (name, version))
        return rows[0] if rows else None

    def prompt_versions(self, name: str) -> list[sqlite3.Row]:
        return self._query("SELECT * FROM prompts WHERE name = ? ORDER BY version", (name,))

    # cache
    def cache_get(self, key: str) -> sqlite3.Row | None:
        rows = self._query("SELECT * FROM cache WHERE key = ?", (key,))
        return rows[0] if rows else None

    def cache_put(self, key: str, model: str, output: str, input_tokens: int, output_tokens: int) -> None:
        self._write(
            "INSERT OR REPLACE INTO cache VALUES (?, ?, ?, ?, ?)", (key, model, output, input_tokens, output_tokens)
        )

    # ledger
    def record_call(self, call: dict) -> None:
        cols = ", ".join(call)
        marks = ", ".join("?" for _ in call)
        self._write(f"INSERT INTO calls ({cols}) VALUES ({marks})", tuple(call.values()))

    def call(self, call_id: str, tenant_id: str) -> sqlite3.Row | None:
        rows = self._query("SELECT * FROM calls WHERE id = ? AND tenant_id = ?", (call_id, tenant_id))
        return rows[0] if rows else None

    def calls_this_month(self, tenant_id: str) -> list[sqlite3.Row]:
        return self._query(
            "SELECT * FROM calls WHERE tenant_id = ? AND created_at >= ? ORDER BY created_at",
            (tenant_id, month_start()),
        )
