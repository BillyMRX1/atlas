"""Scheduler database. One BEGIN IMMEDIATE transaction per change; all times are unix seconds."""
from __future__ import annotations
import json
import os
import secrets
import sqlite3
import stat
import time
from collections.abc import Callable
from pathlib import Path

from ..fsutil import file_lock
from .. import job_states, platforms
from ..platforms import is_link

WAITING = ("waiting_resources", "waiting_quota", "waiting_approval")
ACTIVE = ("running", "verifying")
TERMINAL = ("succeeded", "completed_unverified", "failed", "cancelled", "interrupted", "skipped", "timed_out")
_NONSKIP = tuple(t for t in TERMINAL if t != "skipped")
ALLOWED: dict[str, frozenset[str]] = {
    "queued": frozenset(("running", *WAITING, "cancelled", "skipped", "failed")),
    **{w: frozenset(("queued", *(x for x in WAITING if x != w), "cancelled", "skipped", "failed")) for w in WAITING},
    **{a: frozenset((("verifying" if a == "running" else "running"), "queued", *WAITING, *_NONSKIP)) for a in ACTIVE},
    **{t: frozenset() for t in TERMINAL},
}
_FIELDS = frozenset(("phase", "job_id", "outcome", "error_category", "error", "exit_code", "observed_model",
                     "verification", "usage", "child_pgid", "child_start"))
_JSON = {"verification": "verification_json", "usage": "usage_json"}

class StoreError(RuntimeError):
    """The database refused a change; `code` says why."""
    def __init__(self, message: str, code: str = "store"):
        super().__init__(message); self.code = code

def _dumps(obj) -> str | None: return None if obj is None else json.dumps(obj, sort_keys=True, separators=(",", ":"))
def _loads(raw): return None if raw is None else json.loads(raw)
def _exec_dict(row) -> dict:
    d = dict(row); d["definition"] = _loads(d.pop("definition_json")); return d
def _attempt_dict(row) -> dict:
    d = dict(row)
    for k in [k for k in d if k.endswith("_json")]: d[k[:-5]] = _loads(d.pop(k))
    return d

class _Tx:
    """One BEGIN IMMEDIATE transaction; commits on success, rolls back on error."""
    def __init__(self, db): self._db = db
    def __enter__(self): self._db.execute("BEGIN IMMEDIATE"); return self._db
    def __exit__(self, exc, *_): self._db.execute("ROLLBACK" if exc is not None else "COMMIT")

class Store:
    """The scheduler's shared SQLite database (WAL, 0600 file under a 0700 directory)."""
    def __init__(self, path: Path, schema: Path, clock: Callable[[], float] = time.time):
        """Create the directory and file safely, connect, set pragmas and apply the schema."""
        self._clock = clock; path = Path(path); path.parent.mkdir(parents=True, exist_ok=True); os.chmod(path.parent, 0o700)
        if is_link(path): raise StoreError(f"refusing symlink database {path}", "unsafe")
        # Never open and close a database that exists: Unix then drops all locks this process holds on it, another process
        # removes the log that a connection here still uses, and with an older SQLite (3.47, 3.49) that connection reads old data for ever.
        try: os.close(platforms.open_nofollow(path, os.O_RDWR | os.O_CREAT | os.O_EXCL))
        except FileExistsError:
            if not stat.S_ISREG(os.lstat(path).st_mode): raise StoreError(f"refusing {path}: not a regular file", "unsafe") from None
        platforms.make_private(path)
        self._db = sqlite3.connect(path, timeout=20, isolation_level=None); self._db.row_factory = sqlite3.Row
        for p in ("synchronous=FULL", "foreign_keys=ON"): self._db.execute("PRAGMA " + p)
        with file_lock(path.with_name(path.name + ".init")):      # SQLite does not wait while a new file becomes WAL
            if self._db.execute("PRAGMA journal_mode").fetchone()[0] != "wal": self._db.execute("PRAGMA journal_mode=WAL")
            self._init_schema(schema)
    def _now(self) -> int: return int(self._clock())
    def _tx(self) -> _Tx: return _Tx(self._db)
    def _init_schema(self, schema: Path) -> None:
        """Run each schema statement in one IMMEDIATE transaction (executescript would commit) and check version."""
        sql = "\n".join(line.split("--")[0] for line in Path(schema).read_text(encoding="utf-8").splitlines())
        with self._tx() as db:
            for stmt in sql.split(";"):
                if stmt.strip(): db.execute(stmt)
            row = db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
            if row is None: db.execute("INSERT INTO meta(key, value) VALUES('schema_version', '1')")
            elif row["value"] != "1": raise StoreError(f"schema version {row['value']} != 1", "schema")
    def _log(self, db, xid, frm, to, reason, actor, fence=None) -> None:
        db.execute("INSERT INTO transitions(execution_id, ts, from_state, to_state, reason, actor, fence) "
                   "VALUES(?,?,?,?,?,?,?)", (xid, self._now(), frm, to, reason, actor, fence))
    def close(self) -> None:
        """Close the database connection."""
        self._db.close()
    def __enter__(self) -> "Store": return self
    def __exit__(self, *exc) -> None: self.close()
    def schedule(self, sid: str) -> dict | None:
        """One schedule cursor row, or None."""
        row = self._db.execute("SELECT * FROM schedule_state WHERE schedule_id=?", (sid,)).fetchone()
        return dict(row) if row else None
    def schedules(self) -> list[dict]:
        """All schedule cursors, ordered by schedule id."""
        return [dict(r) for r in self._db.execute("SELECT * FROM schedule_state ORDER BY schedule_id")]
    def set_schedule(self, sid: str, digest: str, next_fire_at: int | None) -> None:
        """Insert or update a cursor; a changed digest resets consecutive_failures; paused never changes."""
        with self._tx() as db:
            row = db.execute("SELECT digest FROM schedule_state WHERE schedule_id=?", (sid,)).fetchone()
            if row is None:
                db.execute("INSERT INTO schedule_state(schedule_id, digest, next_fire_at) VALUES(?,?,?)",
                           (sid, digest, next_fire_at))
            else:
                reset = ", consecutive_failures=0" if row["digest"] != digest else ""
                db.execute(f"UPDATE schedule_state SET digest=?, next_fire_at=?{reset} WHERE schedule_id=?",
                           (digest, next_fire_at, sid))
    def pause(self, sid: str, reason: str) -> None:
        """Mark a schedule paused with a reason."""
        self._db.execute("UPDATE schedule_state SET paused=1, pause_reason=? WHERE schedule_id=?", (reason, sid))
    def resume(self, sid: str) -> None:
        """Unpause a schedule, clearing its pause reason and failure count."""
        self._db.execute("UPDATE schedule_state SET paused=0, pause_reason=NULL, consecutive_failures=0 "
                         "WHERE schedule_id=?", (sid,))
    def remove_schedule(self, sid: str) -> None:
        """Drop a schedule cursor row; its executions stay."""
        self._db.execute("DELETE FROM schedule_state WHERE schedule_id=?", (sid,))
    def _insert(self, db, sid: str, fire_key: str, *, digest: str, definition: dict, scheduled_for: int, priority: int = 50,
                state: str = "queued", reason: str | None = None) -> str | None:
        if state not in ("queued", "skipped"):
            raise StoreError(f"fire state must be queued or skipped, got {state!r}", "field")
        now, xid = self._now(), "x_" + secrets.token_hex(8)
        new = db.execute("INSERT INTO executions(id, schedule_id, fire_key, digest, definition_json, scheduled_for, "
                         "created_at, state, reason, priority, ended_at) VALUES(?,?,?,?,?,?,?,?,?,?,?) "
                         "ON CONFLICT(schedule_id, fire_key) DO NOTHING",
                         (xid, sid, fire_key, digest, _dumps(definition), scheduled_for, now, state, reason,
                          priority, now if state == "skipped" else None)).rowcount
        if new: self._log(db, xid, None, state, reason, "scheduler")
        return xid if new else None
    def fire(self, sid: str, fire_key: str, *, next_fire_at: int | None = None, advance: bool = True, **row) -> str | None:
        """Insert one due execution (idempotent per fire_key); returns its id, or None when it already existed."""
        with self._tx() as db:
            xid = self._insert(db, sid, fire_key, **row)
            if advance:
                db.execute("UPDATE schedule_state SET next_fire_at=?, last_fire_key=? WHERE schedule_id=?", (next_fire_at, fire_key, sid))
            return xid
    def request(self, sid: str, fire_key: str, *, max_waiting: int, max_per_hour: int, **row) -> str:
        """Insert one requested execution within its limits. The same key again returns the execution it already
        started, so a requester that is unsure can simply ask again."""
        with self._tx() as db:
            old = db.execute("SELECT id, definition_json FROM executions WHERE schedule_id=? AND fire_key=?", (sid, fire_key)).fetchone()
            if old is not None:
                if (_loads(old["definition_json"]) or {}).get("_inputs") != row["definition"].get("_inputs"):
                    raise StoreError("this reference was already used with other inputs", "reference_used")
                return old["id"]
            waiting = db.execute("SELECT COUNT(*) FROM executions WHERE schedule_id=? AND state IN (%s)" % ",".join("?" * len(("queued", *WAITING))),
                                 (sid, "queued", *WAITING)).fetchone()[0]
            if waiting >= max_waiting: raise StoreError(f"{waiting} requests are already waiting", "too_many_waiting")
            if db.execute("SELECT COUNT(*) FROM executions WHERE schedule_id=? AND created_at>?", (sid, self._now() - 3600)).fetchone()[0] >= max_per_hour:
                raise StoreError(f"more than {max_per_hour} requests in one hour", "rate_limited")
            return self._insert(db, sid, fire_key, **row)
    def fire_batch(self, sid: str, rows: list[dict], *, planned_from: int, next_fire_at: int | None) -> list[str]:
        """Insert everything planned from one cursor position and move the cursor, or do nothing at all because
        another scheduler already handled that position."""
        with self._tx() as db:
            if not db.execute("UPDATE schedule_state SET next_fire_at=?, last_fire_key=? WHERE schedule_id=? AND next_fire_at=?",
                              (next_fire_at, rows[-1]["fire_key"], sid, planned_from)).rowcount: return []
            return [x for x in (self._insert(db, sid, **r) for r in rows) if x]
    def execution(self, xid: str) -> dict | None:
        """One execution with its definition parsed, or None."""
        row = self._db.execute("SELECT * FROM executions WHERE id=?", (xid,)).fetchone()
        return _exec_dict(row) if row else None
    def executions(self, sid: str | None = None, states=None, limit: int = 50, offset: int = 0) -> list[dict]:
        """Executions newest first (created_at then rowid), optionally filtered by schedule and states."""
        conds, args = [], []
        if sid is not None: conds.append("schedule_id=?"); args.append(sid)
        if states: conds.append("state IN (%s)" % ",".join("?" * len(states))); args.extend(states)
        sql = "SELECT * FROM executions" + (" WHERE " + " AND ".join(conds) if conds else "")
        sql += " ORDER BY created_at DESC, rowid DESC LIMIT ? OFFSET ?"
        return [_exec_dict(r) for r in self._db.execute(sql, args + [limit, offset])]
    def claim(self, xid: str, owner: str, lease_seconds: int, host_pid: int, host_start: str, alone: bool = False) -> int | None:
        """Claim a due, uncancelled queued execution and return the new fence, else None. `alone`: not while another
        execution of the same schedule is active."""
        now = self._now()
        with self._tx() as db:
            row = db.execute("SELECT state, fence, not_before, cancel_requested FROM executions WHERE id=?",
                             (xid,)).fetchone()
            if (row is None or row["state"] != "queued" or row["cancel_requested"]
                    or (row["not_before"] is not None and row["not_before"] > now)): return None
            if alone and db.execute("SELECT 1 FROM executions WHERE state IN ('running','verifying') AND schedule_id="
                                    "(SELECT schedule_id FROM executions WHERE id=?)", (xid,)).fetchone(): return None
            fence = row["fence"] + 1
            db.execute("UPDATE executions SET state='running', lease_owner=?, lease_expires=?, host_pid=?, "
                       "host_start_time=?, fence=?, started_at=COALESCE(started_at, ?) WHERE id=?",
                       (owner, now + lease_seconds, host_pid, host_start, fence, now, xid))
            self._log(db, xid, "queued", "running", None, owner, fence)
            return fence
    def take_over(self, xid: str, fence: int, owner: str, lease_seconds: int, host_pid: int,
                  host_start: str) -> int | None:
        """Recover an active execution under a known fence; returns the new fence, else None."""
        now = self._now()
        with self._tx() as db:
            row = db.execute("SELECT state, fence FROM executions WHERE id=?", (xid,)).fetchone()
            if row is None or row["state"] not in ACTIVE or row["fence"] != fence: return None
            fence += 1
            db.execute("UPDATE executions SET lease_owner=?, lease_expires=?, host_pid=?, host_start_time=?, "
                       "fence=? WHERE id=?", (owner, now + lease_seconds, host_pid, host_start, fence, xid))
            self._log(db, xid, row["state"], row["state"], "taken over", owner, fence)
            return fence
    def renew(self, xid: str, fence: int, lease_seconds: int) -> bool | None:
        """Extend the lease of an active execution; returns cancel_requested, or None if the lease was lost."""
        now = self._now()
        with self._tx() as db:
            row = db.execute("SELECT state, fence, cancel_requested FROM executions WHERE id=?", (xid,)).fetchone()
            if row is None or row["state"] not in ACTIVE or row["fence"] != fence: return None
            db.execute("UPDATE executions SET lease_expires=? WHERE id=?", (now + lease_seconds, xid))
            return bool(row["cancel_requested"])
    def transition(self, xid: str, to: str, *, expect: str, actor: str, reason: str | None = None,
                   fence: int | None = None, not_before=None, wait_deadline=None, counts: bool = True) -> bool:
        """Compare-and-set the execution state; False (no change) when the row no longer matches. `counts` False: this
        end says nothing about the schedule itself, so it does not move it towards being paused."""
        if to not in ALLOWED.get(expect, ()) or (to == "running" and expect != "verifying"):
            raise StoreError(f"illegal transition {expect!r} -> {to!r}", "illegal")
        if expect in ACTIVE and fence is None: raise StoreError("fence required to leave an active state", "fence")
        now = self._now()
        with self._tx() as db:
            row = db.execute("SELECT state, fence, cancel_requested FROM executions WHERE id=?", (xid,)).fetchone()
            if row is None or row["state"] != expect or (expect in ACTIVE and row["fence"] != fence): return False
            if row["cancel_requested"] and to in ("queued", *WAITING):      # a request that arrived while it was running
                to, reason, not_before = "cancelled", "cancelled on request", None
            sets, vals = ["state=?", "reason=?", "not_before=?"], [to, reason, not_before]
            if wait_deadline is not None: sets.append("wait_deadline=?"); vals.append(wait_deadline)
            if expect in ACTIVE and to not in ACTIVE:
                sets += ["lease_owner=NULL", "lease_expires=NULL", "host_pid=NULL", "host_start_time=NULL"]
            if to in TERMINAL: sets.append("ended_at=?"); vals.append(now)
            vals.append(xid)
            db.execute(f"UPDATE executions SET {', '.join(sets)} WHERE id=?", vals)
            if counts and to in ("failed", "timed_out", "interrupted"):
                db.execute("UPDATE schedule_state SET consecutive_failures=consecutive_failures+1 "
                           "WHERE schedule_id=(SELECT schedule_id FROM executions WHERE id=?)", (xid,))
            elif to in job_states.STEP_DONE:
                db.execute("UPDATE schedule_state SET consecutive_failures=0 "
                           "WHERE schedule_id=(SELECT schedule_id FROM executions WHERE id=?)", (xid,))
            self._log(db, xid, expect, to, reason, actor, fence)
            return True
    def request_cancel(self, xid: str, actor: str) -> str:
        """Cancel a queued/waiting execution at once, or ask an active one to stop; 'finished' if terminal."""
        with self._tx() as db:
            row = db.execute("SELECT state FROM executions WHERE id=?", (xid,)).fetchone()
            if row is None: raise StoreError(f"unknown execution {xid}", "not_found")
            state = row["state"]
            if state in ACTIVE:
                db.execute("UPDATE executions SET cancel_requested=1 WHERE id=?", (xid,)); return "requested"
            if state in TERMINAL: return "finished"
            db.execute("UPDATE executions SET state='cancelled', ended_at=? WHERE id=?", (self._now(), xid))
            self._log(db, xid, state, "cancelled", f"cancelled by {actor}", actor)
            return "cancelled"
    def ready(self, limit: int = 50) -> list[dict]:
        """Due, uncancelled queued executions, highest effective priority (priority + age) first."""
        now = self._now()
        rows = self._db.execute("SELECT * FROM executions WHERE state='queued' AND cancel_requested=0 "
                                "AND (not_before IS NULL OR not_before <= ?) "
                                "ORDER BY priority + (? - created_at) / 600 DESC, scheduled_for, rowid LIMIT ?",
                                (now, now, limit)).fetchall()
        return [_exec_dict(r) for r in rows]
    def active(self) -> list[dict]:
        """All running and verifying executions."""
        return self._states(ACTIVE)
    def waiting(self) -> list[dict]:
        """All executions in one of the waiting states."""
        return self._states(WAITING)
    def _states(self, states) -> list[dict]:
        return [_exec_dict(r) for r in self._db.execute(
            "SELECT * FROM executions WHERE state IN (%s) ORDER BY rowid" % ",".join("?" * len(states)), states)]
    def count(self, states, sid: str | None = None) -> int:
        """Number of executions in any of the given states, optionally within one schedule."""
        if not states: return 0
        args = list(states); sql = "SELECT COUNT(*) FROM executions WHERE state IN (%s)" % ",".join("?" * len(states))
        if sid is not None: sql += " AND schedule_id=?"; args.append(sid)
        return self._db.execute(sql, args).fetchone()[0]
    def transitions(self, xid: str) -> list[dict]:
        """The audit trail of one execution, in order."""
        return [dict(r) for r in self._db.execute("SELECT * FROM transitions WHERE execution_id=? ORDER BY seq", (xid,))]
    def transitions_after(self, seq: int, limit: int = 500) -> list[dict]:
        """State changes of all executions after a position, oldest first."""
        return [dict(r) for r in self._db.execute("SELECT * FROM transitions WHERE seq>? ORDER BY seq LIMIT ?", (seq, limit))]
    def last_seq(self) -> int:
        """The position of the newest state change ever recorded, even if it was removed since."""
        row = self._db.execute("SELECT seq FROM sqlite_sequence WHERE name='transitions'").fetchone()
        return row[0] if row else 0
    def meta(self, key: str, default: str | None = None) -> str | None:
        """A stored setting of the scheduler itself."""
        row = self._db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else default
    def set_meta(self, key: str, value: str) -> None:
        """Store a setting of the scheduler itself."""
        self._db.execute("INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
    def begin_attempt(self, xid: str, fence: int, step_id: str, *, route: dict | None = None,
                      reasons: list | None = None, authorization: dict | None = None) -> dict:
        """Start a new attempt for a step of an active execution; returns {"id", "n"}."""
        with self._tx() as db:
            row = db.execute("SELECT state, fence FROM executions WHERE id=?", (xid,)).fetchone()
            if row is None or row["state"] not in ACTIVE or row["fence"] != fence:
                raise StoreError("execution is not active under this fence", "fence")
            n = db.execute("SELECT COALESCE(MAX(n), 0) + 1 FROM attempts WHERE execution_id=? AND step_id=?",
                           (xid, step_id)).fetchone()[0]
            aid = "a_" + secrets.token_hex(8)
            db.execute("INSERT INTO attempts(id, execution_id, step_id, n, phase, route_json, "
                       "routing_reason_json, authorization_json, started_at) VALUES(?,?,?,?,?,?,?,?,?)",
                       (aid, xid, step_id, n, "launching", _dumps(route), _dumps(reasons),
                        _dumps(authorization), self._now()))
            return {"id": aid, "n": n}
    def update_attempt(self, aid: str, fence: int, **fields) -> None:
        """Update attempt columns while the execution still holds the given fence."""
        for name in fields:
            if name not in _FIELDS: raise StoreError(f"unknown attempt field {name!r}", "field")
        with self._tx() as db:
            row = db.execute("SELECT e.fence FROM attempts a JOIN executions e ON e.id=a.execution_id "
                             "WHERE a.id=?", (aid,)).fetchone()
            if row is None or row["fence"] != fence:
                raise StoreError("attempt's execution no longer holds this fence", "fence")
            sets, vals = [], []
            for name, value in fields.items():
                if name in _JSON: name, value = _JSON[name], _dumps(value)
                sets.append(f"{name}=?"); vals.append(value)
            if fields.get("phase") == "done": sets.append("ended_at=?"); vals.append(self._now())
            if sets:
                vals.append(aid)
                db.execute(f"UPDATE attempts SET {', '.join(sets)} WHERE id=?", vals)
    def attempts(self, xid: str) -> list[dict]:
        """All attempts of one execution in start order, JSON columns parsed and renamed."""
        return [_attempt_dict(r) for r in self._db.execute("SELECT * FROM attempts WHERE execution_id=? ORDER BY rowid", (xid,))]
