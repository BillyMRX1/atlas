"""Small record tables for the scheduler database: artifacts, approvals, quota readings, notifications, pruning."""
from __future__ import annotations

import hashlib
import re
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from collections.abc import Iterator

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._ -]{0,119}$")
_READING_FIELDS = {"account_ref", "pool", "remaining", "resets_at", "fetched_at", "expires_at", "status"}
_TERMINAL = ("succeeded", "completed_unverified", "failed", "cancelled", "interrupted", "skipped", "timed_out")


class RecordError(ValueError):
    """Raised when a record table operation is rejected."""

    def __init__(self, message: str, code: str = "record") -> None:
        super().__init__(message)
        self.code = code


@contextmanager
def _tx(db: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Run one write transaction with BEGIN IMMEDIATE, committing or rolling back on exit."""
    db.execute("BEGIN IMMEDIATE")
    try:
        yield db
    except BaseException:
        db.execute("ROLLBACK")
        raise
    else:
        db.execute("COMMIT")


def add_artifact(db: sqlite3.Connection, attempt_id: str, name: str, path: Path, root: Path) -> dict:
    """Validate, hash and record an artifact file for an attempt, replacing a prior row with the same name."""
    if not isinstance(name, str) or not _NAME_RE.match(name):
        raise RecordError(f"invalid artifact name: {name!r}", "name")
    root_resolved = root.resolve()
    resolved = path.resolve()
    if path.is_symlink() or not resolved.is_file() or not resolved.is_relative_to(root_resolved):
        raise RecordError(f"invalid artifact path: {path!r}", "path")
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as fh:
        while chunk := fh.read(65536):
            digest.update(chunk)
            size += len(chunk)
    rel = str(resolved.relative_to(root_resolved))
    with _tx(db):
        db.execute(
            "INSERT INTO artifacts(attempt_id, name, path, sha256, bytes) VALUES(?,?,?,?,?)"
            " ON CONFLICT(attempt_id, name) DO UPDATE SET path=excluded.path, sha256=excluded.sha256, bytes=excluded.bytes",
            (attempt_id, name, rel, digest.hexdigest(), size),
        )
    return {"name": name, "path": rel, "sha256": digest.hexdigest(), "bytes": size}


def artifacts(db: sqlite3.Connection, attempt_id: str) -> list[dict]:
    """List recorded artifacts for an attempt, ordered by name."""
    rows = db.execute(
        "SELECT name, path, sha256, bytes FROM artifacts WHERE attempt_id=? ORDER BY name", (attempt_id,)
    )
    return [dict(r) for r in rows]


def check_artifact(db: sqlite3.Connection, attempt_id: str, name: str, root: Path) -> bool:
    """Return True when a recorded artifact still exists inside root and matches its stored hash."""
    row = db.execute(
        "SELECT path, sha256 FROM artifacts WHERE attempt_id=? AND name=?", (attempt_id, name)
    ).fetchone()
    if row is None:
        return False
    root_resolved = root.resolve()
    path = root_resolved / row["path"]
    if path.is_symlink() or not path.is_file():
        return False
    try:
        resolved = path.resolve()
        resolved.relative_to(root_resolved)
    except ValueError:
        return False
    if not resolved.is_file():
        return False
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(65536):
            digest.update(chunk)
    return digest.hexdigest() == row["sha256"]


def use_approval(db: sqlite3.Connection, change_id: str, execution_id: str, action_digest: str, now: int) -> bool:
    """Consume an approval grant once; return False when this change_id was already used."""
    try:
        with _tx(db):
            db.execute(
                "INSERT INTO approvals_used(change_id, execution_id, action_digest, used_at) VALUES(?,?,?,?)",
                (change_id, execution_id, action_digest, now),
            )
    except sqlite3.IntegrityError:
        return False
    return True


def save_readings(db: sqlite3.Connection, readings: list[dict], now: int) -> None:
    """Upsert quota readings, rejecting readings that carry unexpected fields."""
    rows = []
    for reading in readings:
        extra = set(reading) - _READING_FIELDS
        if extra:
            raise RecordError(f"unknown reading fields: {sorted(extra)}", "field")
        rows.append(
            (
                reading["account_ref"], reading["pool"], reading.get("remaining"),
                reading.get("resets_at"), reading.get("fetched_at"), reading.get("expires_at"),
                reading["status"], now,
            )
        )
    with _tx(db):
        db.executemany(
            "INSERT INTO quota_readings(account_ref, pool, remaining, resets_at, fetched_at, expires_at, status, read_at)"
            " VALUES(?,?,?,?,?,?,?,?)"
            " ON CONFLICT(account_ref, pool) DO UPDATE SET remaining=excluded.remaining,"
            " resets_at=excluded.resets_at, fetched_at=excluded.fetched_at, expires_at=excluded.expires_at,"
            " status=excluded.status, read_at=excluded.read_at",
            rows,
        )


def readings(db: sqlite3.Connection, account_ref: str | None = None) -> list[dict]:
    """List quota readings, optionally for one account, ordered by account_ref then pool."""
    if account_ref is None:
        rows = db.execute("SELECT * FROM quota_readings ORDER BY account_ref, pool")
    else:
        rows = db.execute(
            "SELECT * FROM quota_readings WHERE account_ref=? ORDER BY account_ref, pool", (account_ref,)
        )
    return [dict(r) for r in rows]


def notify(
    db: sqlite3.Connection, *, schedule_id: str, kind: str, execution_id: str | None, title: str, now: int,
    window: int = 3600,
) -> bool:
    """Record a notification for one schedule/kind per window; return True only on first send."""
    dedupe_key = f"{schedule_id}:{kind}:{now // window}"
    with _tx(db):
        cur = db.execute(
            "INSERT OR IGNORE INTO notifications(dedupe_key, execution_id, kind, title, created_at, last_sent_at, count, read)"
            " VALUES(?,?,?,?,?,?,1,0)",
            (dedupe_key, execution_id, kind, title, now, now),
        )
        if cur.rowcount:
            return True
        db.execute(
            "UPDATE notifications SET count=count+1, execution_id=?, read=0 WHERE dedupe_key=?",
            (execution_id, dedupe_key),
        )
    return False


def inbox(db: sqlite3.Connection, unread_only: bool = False, limit: int = 50) -> list[dict]:
    """List notifications newest first with read as bool."""
    sql = "SELECT * FROM notifications"
    if unread_only:
        sql += " WHERE read=0"
    sql += " ORDER BY created_at DESC, rowid DESC LIMIT ?"
    return [
        {**dict(r), "read": bool(r["read"])} for r in db.execute(sql, (limit,))
    ]


def mark_read(db: sqlite3.Connection, key: str | None = None) -> int:
    """Mark one notification by dedupe_key, or all, as read; return how many changed."""
    sql = "UPDATE notifications SET read=1 WHERE read=0"
    args: tuple = ()
    if key is not None:
        sql += " AND dedupe_key=?"
        args = (key,)
    with _tx(db):
        cur = db.execute(sql, args)
        return cur.rowcount


def prune(db: sqlite3.Connection, before: int) -> dict:
    """Delete old terminal executions with their attempts, artifacts and transitions, plus old notifications; keep approvals."""
    old = "SELECT id FROM executions WHERE state IN (%s) AND ended_at < ?" % ",".join("?" * len(_TERMINAL))
    args = (*_TERMINAL, before)
    with _tx(db):
        db.execute(f"DELETE FROM artifacts WHERE attempt_id IN (SELECT id FROM attempts WHERE execution_id IN ({old}))", args)
        for table in ("attempts", "transitions"):
            db.execute(f"DELETE FROM {table} WHERE execution_id IN ({old})", args)
        gone = db.execute(f"DELETE FROM executions WHERE id IN ({old})", args).rowcount
        messages = db.execute("DELETE FROM notifications WHERE created_at < ?", (before,)).rowcount
    return {"executions": gone, "notifications": messages}


def approval_used(db: sqlite3.Connection, execution_id: str, action_digest: str) -> bool:
    """True when the owner's approval for exactly this action of this execution was already accepted."""
    return db.execute("SELECT 1 FROM approvals_used WHERE execution_id=? AND action_digest=?",
                      (execution_id, action_digest)).fetchone() is not None
