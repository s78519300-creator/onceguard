"""Durable record of every side-effecting call: one row per business operation."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# started   -> a worker is executing the call right now (or crashed while doing so)
# succeeded -> the effect happened; ``result`` holds what the tool returned
# failed    -> the effect definitely did not happen; safe to run again
# unknown   -> the call was sent but no answer came back; the effect may exist
STATES = ("started", "succeeded", "failed", "unknown")

SCHEMA = """
CREATE TABLE IF NOT EXISTS operations (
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
    lease_until REAL NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL,
    at REAL NOT NULL,
    kind TEXT NOT NULL,
    detail TEXT
);
"""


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


def _row(row: sqlite3.Row) -> Operation:
    return Operation(
        key=row["key"],
        tool=row["tool"],
        identity=json.loads(row["identity"]),
        scope=row["scope"],
        state=row["state"],
        result=json.loads(row["result"]) if row["result"] is not None else None,
        error=row["error"],
        attempts=row["attempts"],
        blocked=row["blocked"],
        verified_empty=bool(row["verified_empty"]),
        lease_until=row["lease_until"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


class Ledger:
    """SQLite-backed ledger. Safe across threads and across processes.

    Every state change runs inside ``BEGIN IMMEDIATE``, so two workers that
    race for the same operation cannot both win the claim.
    """

    def __init__(self, path: str | Path = "onceguard.db", clock=time.time) -> None:
        self.path = str(path)
        self.clock = clock
        self._local = threading.local()
        self._conn().executescript(SCHEMA)

    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=FULL")
            self._local.conn = conn
        return conn

    class _Tx:
        def __init__(self, conn: sqlite3.Connection, write: bool) -> None:
            self.conn, self.write = conn, write

        def __enter__(self) -> sqlite3.Connection:
            if self.write:
                self.conn.execute("BEGIN IMMEDIATE")
            return self.conn

        def __exit__(self, exc_type, *_: object) -> None:
            if self.write:
                self.conn.execute("ROLLBACK" if exc_type else "COMMIT")

    def _tx(self, write: bool = True) -> Ledger._Tx:
        return Ledger._Tx(self._conn(), write)

    def _log(self, db: sqlite3.Connection, key: str, kind: str, detail: Any = None) -> None:
        db.execute(
            "INSERT INTO events (key, at, kind, detail) VALUES (?, ?, ?, ?)",
            (key, self.clock(), kind, None if detail is None else json.dumps(detail, default=str)),
        )

    def get(self, key: str) -> Operation | None:
        row = self._conn().execute("SELECT * FROM operations WHERE key = ?", (key,)).fetchone()
        return _row(row) if row else None

    def claim(
        self, key: str, tool: str, identity: dict, scope: str, lease: float, window: float | None = None
    ) -> tuple[bool, Operation]:
        """Try to become the one worker allowed to execute this operation.

        Returns ``(True, op)`` when the caller now owns it. Otherwise returns
        ``(False, op)`` with the current record so the caller can decide what
        to do (replay a result, wait, reconcile).

        A claim succeeds for a new key, for a ``failed`` one, and for a
        ``succeeded`` one older than ``window`` seconds (the same business
        operation is then allowed to happen again). A ``started``
        record whose lease has run out means the worker died mid-call: nobody
        knows whether the request left the machine, so it becomes ``unknown``.
        """
        now = self.clock()
        with self._tx() as db:
            row = db.execute("SELECT * FROM operations WHERE key = ?", (key,)).fetchone()
            if row is None:
                db.execute(
                    "INSERT INTO operations (key, tool, identity, scope, state, attempts, lease_until, created_at, updated_at)"
                    " VALUES (?, ?, ?, ?, 'started', 1, ?, ?, ?)",
                    (key, tool, json.dumps(identity, sort_keys=True, default=str), scope, now + lease, now, now),
                )
                self._log(db, key, "started", {"attempt": 1})
            elif row["state"] == "failed" or (
                row["state"] == "succeeded" and window is not None and row["updated_at"] + window <= now
            ):
                db.execute(
                    "UPDATE operations SET state='started', attempts=attempts+1, error=NULL, result=NULL, verified_empty=0,"
                    " lease_until=?, updated_at=? WHERE key=?",
                    (now + lease, now, key),
                )
                self._log(db, key, "started", {"attempt": row["attempts"] + 1, "after": row["state"]})
            else:
                if row["state"] == "started" and row["lease_until"] <= now:
                    db.execute(
                        "UPDATE operations SET state='unknown', error=?, updated_at=? WHERE key=?",
                        ("worker stopped before recording an outcome", now, key),
                    )
                    self._log(db, key, "unknown", {"reason": "lease expired"})
                db.execute("UPDATE operations SET blocked=blocked+1 WHERE key=?", (key,))
                current = _row(db.execute("SELECT * FROM operations WHERE key = ?", (key,)).fetchone())
                self._log(db, key, "blocked", {"state": current.state})
                return False, current
            return True, _row(db.execute("SELECT * FROM operations WHERE key = ?", (key,)).fetchone())

    def reclaim_unknown(self, key: str, lease: float) -> bool:
        """Take an ``unknown`` operation back to ``started`` for a deliberate retry."""
        now = self.clock()
        with self._tx() as db:
            done = db.execute(
                "UPDATE operations SET state='started', attempts=attempts+1, verified_empty=0, lease_until=?, updated_at=?"
                " WHERE key=? AND state='unknown'",
                (now + lease, now, key),
            ).rowcount
            if done:
                self._log(db, key, "retry_same_key")
            return bool(done)

    def finish(self, key: str, state: str, result: Any = None, error: str | None = None, source: str = "call") -> None:
        if state not in ("succeeded", "failed", "unknown"):
            raise ValueError(f"cannot finish an operation as {state!r}")
        now = self.clock()
        with self._tx() as db:
            db.execute(
                "UPDATE operations SET state=?, result=?, error=?, lease_until=0, updated_at=? WHERE key=?",
                (state, None if result is None else json.dumps(result, default=str), error, now, key),
            )
            self._log(db, key, state, {"source": source, "error": error})

    def mark_verified_empty(self, key: str) -> None:
        with self._tx() as db:
            db.execute("UPDATE operations SET verified_empty=1, updated_at=? WHERE key=?", (self.clock(), key))
            self._log(db, key, "verify_found_nothing")

    def list(self, state: str | None = None) -> list[Operation]:
        query, params = "SELECT * FROM operations", ()
        if state:
            query, params = query + " WHERE state = ?", (state,)
        return [_row(row) for row in self._conn().execute(query + " ORDER BY created_at", params)]

    def events(self, key: str | None = None) -> list[dict[str, Any]]:
        query, params = "SELECT * FROM events", ()
        if key:
            query, params = query + " WHERE key = ?", (key,)
        return [
            {"key": row["key"], "at": row["at"], "kind": row["kind"], "detail": json.loads(row["detail"]) if row["detail"] else None}
            for row in self._conn().execute(query + " ORDER BY id", params)
        ]

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None
