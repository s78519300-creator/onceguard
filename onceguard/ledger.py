"""Durable record of every side-effecting call: one row per business operation."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# started   -> a worker is executing the call right now (or crashed while doing so)
# succeeded -> the effect happened; ``result`` holds what the tool returned
# failed    -> the effect definitely did not happen; safe to run again
# unknown   -> the call was sent but no answer came back; the effect may exist
STATES = ("started", "succeeded", "failed", "unknown")

COLUMNS = (
    "key", "tool", "identity", "scope", "state", "result", "error", "attempts",
    "blocked", "verified_empty", "lease_until", "created_at", "updated_at", "grp", "was_unknown",
)  # fmt: skip

SCHEMA = """
CREATE TABLE IF NOT EXISTS onceguard_operations (
    key TEXT PRIMARY KEY,
    tool TEXT NOT NULL,
    identity TEXT NOT NULL,
    scope TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL,
    result TEXT,
    error TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    blocked INTEGER NOT NULL DEFAULT 0,
    verified_empty INTEGER NOT NULL DEFAULT 0,
    lease_until {float} NOT NULL DEFAULT 0,
    created_at {float} NOT NULL,
    updated_at {float} NOT NULL,
    grp TEXT NOT NULL DEFAULT '',
    was_unknown INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS onceguard_notices (
    op_key TEXT NOT NULL,
    attempted_key TEXT NOT NULL,
    PRIMARY KEY (op_key, attempted_key)
);
CREATE TABLE IF NOT EXISTS onceguard_events (
    id {serial},
    key TEXT NOT NULL,
    at {float} NOT NULL,
    kind TEXT NOT NULL,
    detail TEXT
)
"""

SELECT = f"SELECT {', '.join(COLUMNS)} FROM onceguard_operations"


@dataclass(frozen=True)
class Operation:
    key: str
    tool: str
    identity: dict[str, Any]
    scope: str
    state: str
    result: Any
    error: str | None
    attempts: int
    blocked: int
    verified_empty: bool
    lease_until: float
    created_at: float
    updated_at: float
    grp: str = ""
    was_unknown: bool = False


def _operation(row: tuple) -> Operation:
    data = dict(zip(COLUMNS, row, strict=True))
    data["identity"] = json.loads(data["identity"])
    data["result"] = json.loads(data["result"]) if data["result"] is not None else None
    data["verified_empty"] = bool(data["verified_empty"])
    data["was_unknown"] = bool(data["was_unknown"])
    return Operation(**data)


class BaseLedger:
    """Ledger logic shared by every backend.

    A backend supplies ``_tx()``: a context manager that opens one write
    transaction and yields ``run(sql, params) -> cursor``. SQL is written with
    ``?`` placeholders. ``lock_row`` is appended to the SELECT that reads a row
    before changing it, so two workers cannot both win a claim.
    """

    lock_row = ""

    def __init__(self, clock=time.time) -> None:
        self.clock = clock

    def _tx(self):  # pragma: no cover - implemented by backends
        raise NotImplementedError

    def _lock_group(self, run, name: str) -> None:
        """Make claims in one group wait for each other. SQLite already does."""

    def _log(self, run, key: str, kind: str, detail: Any = None) -> None:
        run(
            "INSERT INTO onceguard_events (key, at, kind, detail) VALUES (?, ?, ?, ?)",
            (key, self.clock(), kind, None if detail is None else json.dumps(detail, default=str)),
        )

    def _read(self, run, key: str, lock: bool = False) -> Operation | None:
        row = run(f"{SELECT} WHERE key = ?{self.lock_row if lock else ''}", (key,)).fetchone()
        return _operation(tuple(row)) if row else None

    def get(self, key: str) -> Operation | None:
        with self._tx() as run:
            return self._read(run, key)

    def claim(
        self, key: str, tool: str, identity: dict, scope: str, lease: float, window: float | None = None, group: str = ""
    ) -> tuple[bool, Operation]:
        """Try to become the one worker allowed to execute this operation.

        Returns ``(True, op)`` when the caller now owns it. Otherwise returns
        ``(False, op)`` with the current record so the caller can decide what
        to do (replay a result, wait, reconcile).

        A claim succeeds for a new key, for a ``failed`` one, and for a
        ``succeeded`` one older than ``window`` seconds (the same business
        operation is then allowed to happen again). A ``started`` record whose
        lease has run out means the worker died mid-call: nobody knows whether
        the request left the machine, so it becomes ``unknown``.

        With ``group`` set, a claim that would start an execution is refused
        while another operation of the same tool, scope and group is still
        ``started`` or ``unknown``. The returned record is then that other
        operation (its ``key`` differs from the one asked for).

        It is also refused when an operation in the group was unknown for a
        while and has since been confirmed as done, until ``note_seen`` records
        that the caller of this key was told. The hold being cleared never
        sends anything by itself, and neither does replaying the same request.
        """
        now = self.clock()
        with self._tx() as run:
            if group:
                self._lock_group(run, f"{tool}|{scope}|{group}")
                mine = self._read(run, key)
                would_start = (
                    mine is None
                    or mine.state == "failed"
                    or (mine.state == "succeeded" and window is not None and mine.updated_at + window <= now)
                )
                row = run(
                    f"{SELECT} WHERE tool = ? AND scope = ? AND grp = ? AND key <> ? AND state IN ('started', 'unknown')"
                    f" ORDER BY created_at, key LIMIT 1{self.lock_row}",
                    (tool, scope, group, key),
                ).fetchone()
                if would_start and row:
                    other = _operation(tuple(row))
                    if other.state == "started" and other.lease_until <= now:
                        run(
                            "UPDATE onceguard_operations SET state='unknown', was_unknown=1, error=?, updated_at=? WHERE key=?",
                            ("worker stopped before recording an outcome", now, other.key),
                        )
                        self._log(run, other.key, "unknown", {"reason": "lease expired"})
                    run("UPDATE onceguard_operations SET blocked=blocked+1 WHERE key=?", (other.key,))
                    self._log(run, other.key, "group_blocked", {"attempted": identity})
                    return False, self._read(run, other.key)
                if would_start:
                    row = run(
                        f"{SELECT} WHERE tool = ? AND scope = ? AND grp = ? AND key <> ? AND state = 'succeeded'"
                        " AND was_unknown = 1 AND NOT EXISTS (SELECT 1 FROM onceguard_notices n"
                        " WHERE n.op_key = onceguard_operations.key AND n.attempted_key = ?)"
                        " ORDER BY updated_at, key LIMIT 1",
                        (tool, scope, group, key, key),
                    ).fetchone()
                    if row:
                        confirmed = _operation(tuple(row))
                        self._log(run, confirmed.key, "group_notice", {"attempted": identity})
                        return False, confirmed
            inserted = run(
                "INSERT INTO onceguard_operations"
                " (key, tool, identity, scope, state, attempts, lease_until, created_at, updated_at, grp)"
                " VALUES (?, ?, ?, ?, 'started', 1, ?, ?, ?, ?) ON CONFLICT (key) DO NOTHING",
                (key, tool, json.dumps(identity, sort_keys=True, default=str), scope, now + lease, now, now, group),
            ).rowcount
            if inserted:
                self._log(run, key, "started", {"attempt": 1})
                return True, self._read(run, key)
            current = self._read(run, key, lock=True)
            expired = current.state == "succeeded" and window is not None and current.updated_at + window <= now
            if current.state == "failed" or expired:
                run(
                    "UPDATE onceguard_operations SET state='started', attempts=attempts+1, error=NULL, result=NULL,"
                    " verified_empty=0, lease_until=?, updated_at=? WHERE key=?",
                    (now + lease, now, key),
                )
                self._log(run, key, "started", {"attempt": current.attempts + 1, "after": current.state})
                return True, self._read(run, key)
            if current.state == "started" and current.lease_until <= now:
                run(
                    "UPDATE onceguard_operations SET state='unknown', was_unknown=1, error=?, updated_at=? WHERE key=?",
                    ("worker stopped before recording an outcome", now, key),
                )
                self._log(run, key, "unknown", {"reason": "lease expired"})
            run("UPDATE onceguard_operations SET blocked=blocked+1 WHERE key=?", (key,))
            current = self._read(run, key)
            self._log(run, key, "blocked", {"state": current.state})
            return False, current

    def _note_seen(self, run, op_key: str, attempted_key: str) -> None:
        run(
            "INSERT INTO onceguard_notices (op_key, attempted_key) VALUES (?, ?) ON CONFLICT DO NOTHING",
            (op_key, attempted_key),
        )

    def note_seen(self, op_key: str, attempted_key: str) -> None:
        """Record that the caller of ``attempted_key`` was told ``op_key`` is confirmed."""
        with self._tx() as run:
            self._note_seen(run, op_key, attempted_key)
            self._log(run, op_key, "group_acknowledged", {"attempted_key": attempted_key})

    def reclaim_unknown(self, key: str, lease: float) -> bool:
        """Take an ``unknown`` operation back to ``started`` for a deliberate retry."""
        now = self.clock()
        with self._tx() as run:
            done = run(
                "UPDATE onceguard_operations SET state='started', attempts=attempts+1, verified_empty=0,"
                " lease_until=?, updated_at=? WHERE key=? AND state='unknown'",
                (now + lease, now, key),
            ).rowcount
            if done:
                self._log(run, key, "retry_same_key")
            return bool(done)

    def finish(self, key: str, state: str, result: Any = None, error: str | None = None, source: str = "call") -> None:
        if state not in ("succeeded", "failed", "unknown"):
            raise ValueError(f"cannot finish an operation as {state!r}")
        with self._tx() as run:
            run(
                "UPDATE onceguard_operations SET state=?, result=?, error=?, lease_until=0, updated_at=?,"
                " was_unknown = CASE WHEN ? = 'unknown' THEN 1 ELSE was_unknown END WHERE key=?",
                (state, None if result is None else json.dumps(result, default=str), error, self.clock(), state, key),
            )
            self._log(run, key, state, {"source": source, "error": error})

    def mark_verified_empty(self, key: str) -> None:
        with self._tx() as run:
            run("UPDATE onceguard_operations SET verified_empty=1, updated_at=? WHERE key=?", (self.clock(), key))
            self._log(run, key, "verify_found_nothing")

    def list(self, state: str | None = None) -> list[Operation]:
        with self._tx() as run:
            if state:
                rows = run(f"{SELECT} WHERE state = ? ORDER BY created_at, key", (state,)).fetchall()
            else:
                rows = run(f"{SELECT} ORDER BY created_at, key").fetchall()
        return [_operation(tuple(row)) for row in rows]

    def events(self, key: str | None = None) -> list[dict[str, Any]]:
        query = "SELECT key, at, kind, detail FROM onceguard_events"
        with self._tx() as run:
            rows = run(f"{query} WHERE key = ? ORDER BY id", (key,)).fetchall() if key else run(f"{query} ORDER BY id").fetchall()
        return [{"key": row[0], "at": row[1], "kind": row[2], "detail": json.loads(row[3]) if row[3] else None} for row in rows]

    def close(self) -> None:
        pass


class Ledger(BaseLedger):
    """SQLite ledger. Safe across threads and across processes on one machine.

    Every operation runs inside ``BEGIN IMMEDIATE``, which takes the write
    lock up front, so racing workers are served one at a time.
    """

    def __init__(self, path: str | Path = "onceguard.db", clock=time.time) -> None:
        super().__init__(clock)
        self.path = str(path)
        self._local = threading.local()
        conn = self._conn()
        conn.executescript(SCHEMA.format(float="REAL", serial="INTEGER PRIMARY KEY AUTOINCREMENT"))
        columns = {row[1] for row in conn.execute("PRAGMA table_info(onceguard_operations)")}
        for column, kind in (("grp", "TEXT NOT NULL DEFAULT ''"), ("was_unknown", "INTEGER NOT NULL DEFAULT 0")):
            if column not in columns:  # ledger file created by an earlier version
                conn.execute(f"ALTER TABLE onceguard_operations ADD COLUMN {column} {kind}")

    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=FULL")
            self._local.conn = conn
        return conn

    @contextmanager
    def _tx(self):
        conn = self._conn()
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn.execute
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None


class PostgresLedger(BaseLedger):
    """Postgres ledger, for workers on several machines sharing one database.

    Needs ``pip install "onceguard[postgres]"``. Each thread keeps its own
    connection. A claim locks the operation's row with ``SELECT ... FOR
    UPDATE``; a brand new key is settled by the primary key, so two workers
    inserting at once cannot both succeed.

    Leases compare the workers' own clocks, so keep them in sync (NTP) and
    keep ``lease_seconds`` much larger than any clock difference.
    """

    lock_row = " FOR UPDATE"

    def __init__(self, dsn: str, clock=time.time) -> None:
        super().__init__(clock)
        try:
            import psycopg
        except ImportError as exc:  # pragma: no cover
            raise ImportError('PostgresLedger needs psycopg: pip install "onceguard[postgres]"') from exc
        self._psycopg = psycopg
        self.dsn = dsn
        self._local = threading.local()
        with self._tx() as run:
            # Two workers starting at once must not both run CREATE TABLE.
            run("SELECT pg_advisory_xact_lock(?)", (7018201,))
            for statement in SCHEMA.format(float="DOUBLE PRECISION", serial="BIGSERIAL PRIMARY KEY").split(";"):
                run(statement)
            run("ALTER TABLE onceguard_operations ADD COLUMN IF NOT EXISTS grp TEXT NOT NULL DEFAULT ''")
            run("ALTER TABLE onceguard_operations ADD COLUMN IF NOT EXISTS was_unknown INTEGER NOT NULL DEFAULT 0")

    def _lock_group(self, run, name: str) -> None:
        run("SELECT pg_advisory_xact_lock(hashtext(?))", (name,))

    def _conn(self):
        conn = getattr(self._local, "conn", None)
        if conn is None or conn.closed:
            conn = self._psycopg.connect(self.dsn, autocommit=True)
            self._local.conn = conn
        return conn

    @contextmanager
    def _tx(self):
        conn = self._conn()
        with conn.transaction(), conn.cursor() as cursor:
            yield lambda sql, params=(): cursor.execute(sql.replace("?", "%s"), params)

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None and not conn.closed:
            conn.close()


def open_ledger(target: str | Path, clock=time.time) -> BaseLedger:
    """Open a ledger from a file path or a ``postgresql://`` address."""
    text = str(target)
    if text.startswith(("postgresql://", "postgres://")):
        return PostgresLedger(text, clock=clock)
    return Ledger(text, clock=clock)
