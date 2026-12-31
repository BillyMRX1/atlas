"""The single entry point for schedules: CLI, GUI and MCP call these functions and nothing else.
Every function takes no paths, opens the store itself, returns JSON-serialisable data and raises AtlasError."""
from __future__ import annotations
import hashlib, os, re, secrets, time
from contextlib import contextmanager, suppress
from pathlib import Path
from datetime import datetime, timezone
from .. import agents, api, config, coordination, platforms, resolver, verify_loop, worker_policy
from ..errors import AtlasError, operation
from ..fsutil import read_json
from ..redact import redact
from ..runner import CLIENT_REF_RE
from . import admission, daemon, definitions, host, planning, records, routing, triggers
from . import approvals as grants
from .quota import HELPER, OpenUsage
from .store import ACTIVE, ALLOWED, TERMINAL, WAITING, StoreError
from ..platforms import is_link
_XID, _AID = re.compile(r"^x_[0-9a-f]{16}$"), re.compile(r"^a_[0-9a-f]{16}$")
_TIMEZONES = ["UTC", "America/Los_Angeles", "America/New_York", "America/Sao_Paulo", "Europe/London", "Europe/Berlin", "Africa/Johannesburg",
              "Asia/Dubai", "Asia/Kolkata", "Asia/Singapore", "Asia/Tokyo", "Australia/Sydney"]


def local_timezone() -> str | None:
    """The IANA name of this machine's time zone, or None when it cannot be told."""
    name = os.environ.get("TZ", "").lstrip(":")
    if not name:
        _, found, name = os.path.realpath("/etc/localtime").rpartition("/zoneinfo/")
        name = name if found else ""
        if not name:                             # some Linux systems copy the zone file and keep its name here
            with suppress(OSError, UnicodeDecodeError):
                name = Path("/etc/timezone").read_text(encoding="ascii").strip()
    try:
        return triggers.time_zone(name).key
    except triggers.TriggerError:
        return None


def iso(t):
    return None if t is None else datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@contextmanager
def _store():
    paths = api.P()
    paths.scheduler.mkdir(mode=0o700, exist_ok=True)
    with host.open_store(paths) as s:
        yield paths, s


def _xid(xid):
    if not isinstance(xid, str) or not _XID.match(xid):
        raise AtlasError(f"invalid execution id: {xid!r}", "invalid")
    return xid


def _range(value, name, lo, hi):
    if not isinstance(value, int) or isinstance(value, bool) or not lo <= value <= hi:
        raise AtlasError(f"{name} must be between {lo} and {hi}", "invalid")


def _next_times(data, trigger, count=5):
    end = None
    if raw := data.get("expires_at"):
        end = datetime.fromisoformat(raw)
        if end.tzinfo is None:
            end = end.replace(tzinfo=triggers.time_zone(trigger.get("timezone", triggers.DEFAULT_TZ)))
    out, after = [], datetime.now(timezone.utc)
    for _ in range(count):
        due = triggers.next_due(trigger, after)
        if due is None or (end is not None and due.at >= end):
            break
        out.append(iso(int(due.at.timestamp()))); after = due.at
    return out


def _describe(data):
    try:
        return triggers.describe(definitions.with_anchor(data, datetime.now(timezone.utc)))
    except Exception:
        return None


@operation
def list_schedules() -> list[dict]:
    """Every schedule with its state, sorted by id; broken files show their error."""
    with _store() as (paths, s):
        defs, broken = definitions.load_all(paths)
        cursors = {r["schedule_id"]: r for r in s.schedules()}
        out = []
        for d in defs:
            row, last = cursors.get(d.id) or {}, (s.executions(d.id, limit=1) or [None])[0] or {}
            out.append({"id": d.id, "name": d.data.get("name", d.id), "active": d.active, "why": d.why, "when": _describe(d.data),
                        "paused": bool(row.get("paused")), "pause_reason": row.get("pause_reason"), "timezone": (d.data.get("trigger") or {}).get("timezone", triggers.DEFAULT_TZ),
                        "project": d.data.get("project"), "next_fire_at": iso(row.get("next_fire_at")), "last_state": last.get("state"),
                        "last_run_at": iso(last.get("ended_at") or last.get("started_at")), "consecutive_failures": row.get("consecutive_failures", 0)})
        return sorted(out + [{"id": b["id"], "error": b["error"], "active": False} for b in broken], key=lambda x: x["id"])


@operation
def show(sid: str) -> dict:
    """One schedule: its definition, activation status, next due times and cursor row."""
    with _store() as (paths, s):
        d = definitions.load(paths, sid)
        state = ({**state, "next_fire_at": iso(state.get("next_fire_at"))} if (state := s.schedule(sid)) else None)
        out = {"id": d.id, "definition": d.data, "digest": d.digest, "active": d.active, "why": d.why,
               "when": _describe(d.data), "problems": definitions.problems(paths, d.data),
               "approval_reasons": definitions.approval_reasons(paths, d.data), "state": state}
        if d.active: out["next"] = _next_times(d.data, definitions.with_anchor(d.data, daemon.utc(d.activated_at)))
        return out


@operation
def validate(data: dict) -> dict:
    """Check a definition without saving it: problems, approval reasons and next due times."""
    with _store() as (paths, s):
        out = {"ok": not (probs := definitions.problems(paths, data)), "problems": probs, "when": None, "next": []}
        if not probs:
            out["when"], out["approval_reasons"] = _describe(data), definitions.approval_reasons(paths, data)
            out["next"] = _next_times(data, definitions.with_anchor(data, datetime.now(timezone.utc)))
        return out


@operation
def options() -> dict:
    """Everything an editor needs to build a schedule."""
    with _store() as (paths, s):
        return {"projects": [{"id": p["id"], "access": p.get("access")} for p in config.projects(paths) if p.get("access") != "never"],
                "agents": [{"id": a["slug"], "name": a["name"], "writes": ((a.get("profile") or {}).get("permissions") or {}).get("filesystem") == "workspace_write"}
                           for a in agents.list_agents(paths, only_invokable=True)],
                "combinations": routing.valid_combinations(config.providers(paths)),
                "commands": [{"id": cid, **{k: e.get(k) for k in ("description", "effects", "params")}} for cid, e in sorted(definitions.load_commands(paths).items())],
                "verify_profiles": sorted(verify_loop.load_profiles(paths.config, paths.defaults)), "timezones": list(dict.fromkeys([*filter(None, [local_timezone()]), *_TIMEZONES]))}


@operation
def stage_save(data: dict, activate: bool = False) -> dict:
    """Stage saving a schedule; with activate, also its activation record."""
    with _store() as (paths, s): return definitions.stage_save(paths, data, activate=activate)


@operation
def stage_enable(sid: str) -> dict:
    """Stage activation of the schedule file as it is on disk."""
    with _store() as (paths, s): return definitions.stage_enable(paths, sid)


@operation
def stage_delete(sid: str) -> dict:
    """Stage deleting the schedule and its activation record."""
    with _store() as (paths, s): return definitions.stage_delete(paths, sid)


@operation
def disable(sid: str) -> dict:
    """Remove the activation record at once."""
    with _store() as (paths, s): return {"id": sid, "disabled": definitions.disable(paths, sid)}


def _cursor(s, sid):
    if (row := s.schedule(sid)) is None:
        raise AtlasError(f"schedule '{sid}' has no cursor; it has never been scheduled", "not_active")
    return row


@operation
def pause(sid: str, reason: str = "paused by the owner") -> dict:
    """Pause a schedule that has a cursor; nothing is caught up while paused."""
    worker_policy.check_not_worker()
    with _store() as (paths, s):
        _cursor(s, sid); s.pause(sid, reason); return {"id": sid, "paused": True}


@operation
def resume(sid: str) -> dict:
    """Unpause a schedule and reset its failure count."""
    worker_policy.check_not_worker()
    with _store() as (paths, s):
        _cursor(s, sid); s.resume(sid); return {"id": sid, "paused": False}


@operation
def run_now(sid: str, *, owner: bool = False, inputs: dict | None = None, reference: str | None = None) -> dict:
    """Queue one run now; an inactive schedule needs the owner and a problem-free definition. Work on request
    (trigger manual) takes inputs and keeps its limits. Asking again with the same reference starts nothing new."""
    worker_policy.check_not_worker()
    with _store() as (paths, s):
        d = definitions.load(paths, sid)
        if not d.active and not (owner and not definitions.problems(paths, d.data)):
            raise AtlasError("this schedule is not active; only the owner can run it, from a terminal", "approval_required")
        if reference is not None and (not isinstance(reference, str) or not CLIENT_REF_RE.fullmatch(reference)):
            raise AtlasError("a reference has 1 to 80 letters, digits, dots, dashes or underscores", "invalid")
        if d.data["trigger"]["type"] == "manual":
            return {"execution": _request(paths, s, d, inputs, reference), "scheduler_running": daemon.status(paths)["running"]}
        if inputs or reference:
            raise AtlasError("inputs and references need a schedule with trigger type manual", "invalid")
        xid = s.fire(sid, f"manual:{secrets.token_hex(8)}", digest=d.digest, definition=daemon.frozen(paths, d), scheduled_for=int(time.time()), priority=d.data.get("priority", 50), advance=False)
        return {"execution": xid, "scheduler_running": daemon.status(paths)["running"]}


def _request(paths, s, d, inputs, reference) -> str:
    now = int(time.time())
    if daemon.ended(d, daemon.utc(now)):
        raise AtlasError(f"schedule '{d.id}' has expired", "expired")
    if (row := s.schedule(d.id)) and row["paused"]:
        raise AtlasError(f"schedule '{d.id}' is paused: {row['pause_reason']}", "paused")
    ask = d.data.get("requests") or {}
    frozen = definitions.with_inputs(paths, daemon.frozen(paths, d), inputs)
    key = f"request:{reference}" if reference else f"manual:{secrets.token_hex(8)}"
    try:
        return s.request(d.id, key, max_waiting=ask.get("max_waiting", definitions.MAX_WAITING), max_per_hour=ask.get("max_per_hour", definitions.MAX_PER_HOUR),
                         digest=d.digest, definition=frozen, scheduled_for=now, priority=d.data.get("priority", 50))
    except StoreError as e:
        raise AtlasError(str(e), e.code) from e


def _reference(e: dict) -> str | None:
    kind, _, ref = e["fire_key"].partition(":")
    return ref if kind == "request" else None


@operation
def events(after: int = 0, limit: int = 100) -> dict:
    """State changes of all executions after a position, oldest first. Keep `next` and ask again with it: nothing is
    missed or repeated. `after` -1 gives only the current position."""
    _range(after, "after", -1, 2 ** 62)
    _range(limit, "limit", 1, 500)
    with _store() as (paths, s):
        latest = s.last_seq()
        if after > latest:                             # the history was replaced, for example by a restored home
            raise AtlasError(f"position {after} is after the newest one ({latest}); start again from a position of this history", "position_unknown")
        rows, known = [] if after < 0 else s.transitions_after(after, limit), {}
        for t in rows:
            if t["execution_id"] not in known:
                known[t["execution_id"]] = s.execution(t["execution_id"]) or {}
        out = [{"seq": t["seq"], "at": iso(t["ts"]), "execution": t["execution_id"], "schedule_id": e.get("schedule_id"), "reference": _reference(e) if e else None,
                "project": (e.get("definition") or {}).get("project"), "from": t["from_state"], "to": t["to_state"], "reason": t["reason"], "final": t["to_state"] in TERMINAL}
               for t in rows for e in [known[t["execution_id"]]]]
        return {"events": out, "next": rows[-1]["seq"] if rows else latest if after < 0 else after, "latest": latest}


def _exec_row(e: dict) -> dict:
    start, end = e.get("started_at"), e.get("ended_at")
    return {"id": e["id"], "schedule_id": e["schedule_id"], "name": (e.get("definition") or {}).get("name", e["schedule_id"]),
            "state": e["state"], "reason": e.get("reason"), "reference": _reference(e), "scheduled_for": iso(e.get("scheduled_for")), "started_at": iso(start),
            "ended_at": iso(end), "duration_s": (end - start) if start is not None and end is not None else None}


@operation
def executions(sid: str | None = None, state: str | None = None, limit: int = 50, offset: int = 0) -> list[dict]:
    """Executions newest first, optionally filtered by schedule and state."""
    _range(limit, "limit", 1, 500)
    _range(offset, "offset", 0, 2 ** 62)
    if state is not None and state not in ALLOWED:
        raise AtlasError(f"unknown state {state!r}", "invalid")
    with _store() as (paths, s):
        return [_exec_row(e) for e in s.executions(sid, states=[state] if state else None, limit=limit, offset=offset)]


@operation
def execution(xid: str) -> dict:
    """One execution with its attempts, their artifacts and its state timeline."""
    _xid(xid)
    with _store() as (paths, s):
        if (e := s.execution(xid)) is None:
            raise AtlasError(f"unknown execution {xid}", "not_found")
        return _exec_row(e) | {"definition": {k: v for k, v in (e.get("definition") or {}).items() if not k.startswith("_")}, "inputs": (e.get("definition") or {}).get("_inputs"), "not_before": iso(e.get("not_before")),
                               "wait_deadline": iso(e.get("wait_deadline")), "cancel_requested": bool(e.get("cancel_requested")), "attempts": [_attempt_row(s, a) for a in s.attempts(xid)],
                               "timeline": [{"at": iso(t["ts"]), "from": t["from_state"], "to": t["to_state"], "reason": t["reason"], "actor": t["actor"]} for t in s.transitions(xid)]}


def _attempt_row(s, a: dict) -> dict:
    return {"id": a["id"], "step": a["step_id"], "n": a["n"], "phase": a["phase"], "outcome": a.get("outcome"),
            "error_category": a.get("error_category"), "error": a.get("error"), "exit_code": a.get("exit_code"), "observed_model": a.get("observed_model"),
            "route": a.get("route"), "routing_reason": a.get("routing_reason"), "authorization": a.get("authorization"), "verification": a.get("verification"),
            "job_id": a.get("job_id"), "started_at": iso(a.get("started_at")), "ended_at": iso(a.get("ended_at")), "artifacts": records.artifacts(s._db, a["id"])}


MAX_SAVE = 512 * 1024 * 1024


@operation
def save_artifact(xid: str, attempt_id: str, name: str, target: str) -> dict:
    """Copy one recorded artifact, whatever its type, to a new file. Text that looks like it holds a secret is refused:
    `artifact` shows it masked."""
    worker_policy.check_not_worker()
    with _store() as (paths, s):
        source, entry = _artifact_file(paths, s, xid, attempt_id, name)
        if entry["bytes"] > MAX_SAVE:
            raise AtlasError(f"artifact '{name}' is larger than {MAX_SAVE} bytes", "too_large")
        data = source.read_bytes()
        if hashlib.sha256(data).hexdigest() != entry["sha256"]:
            raise AtlasError(f"artifact '{name}' is missing or has changed", "artifact_changed")
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            text = ""
        if redact(text) != text:
            raise AtlasError(f"artifact '{name}' looks like it holds a secret; read it masked instead", "secret_found")
        to = os.path.abspath(os.path.expanduser(target))
        try:
            fd = platforms.open_nofollow(to, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
        except OSError as e:
            raise AtlasError(f"cannot create {to}: {e.strerror}", "exists" if isinstance(e, FileExistsError) else "invalid") from None
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        return {"name": name, "saved": to, "bytes": len(data), "sha256": entry["sha256"]}


def _artifact_file(paths, s, xid, attempt_id, name):
    """The file of a recorded artifact and its record, after checking that it is still the recorded one."""
    _xid(xid)
    if not isinstance(attempt_id, str) or not _AID.match(attempt_id):
        raise AtlasError(f"invalid attempt id {attempt_id!r}", "invalid")
    if s.execution(xid) is None or attempt_id not in {a["id"] for a in s.attempts(xid)}:
        raise AtlasError(f"unknown execution {xid} or attempt {attempt_id}", "not_found")
    root = host.run_dir(paths, xid, attempt_id) / "out"
    entry = next((a for a in records.artifacts(s._db, attempt_id) if a["name"] == name), None)
    if entry is None or not records.check_artifact(s._db, attempt_id, name, root):
        raise AtlasError(f"artifact '{name}' is missing or has changed", "artifact_changed")
    return root / entry["path"], entry


@operation
def artifact(xid: str, attempt_id: str, name: str, offset: int = 0, limit: int = 20000) -> dict:
    """One recorded artifact's text, paged by bytes."""
    _xid(xid)
    if not isinstance(attempt_id, str) or not _AID.match(attempt_id) or not isinstance(offset, int) or offset < 0:
        raise AtlasError(f"invalid attempt id {attempt_id!r} or offset {offset!r}", "invalid")
    _range(limit, "limit", 1, 200000)
    with _store() as (paths, s):
        source, entry = _artifact_file(paths, s, xid, attempt_id, name)
        data = source.read_bytes(); end = min(offset + limit, len(data))
        return {"name": name, "content": redact(data[offset:end].decode("utf-8", errors="replace")), "offset": offset,
                "next_offset": end if end < len(data) else None, "total_bytes": len(data), "sha256": entry["sha256"]}


@operation
def cancel(xid: str) -> dict:
    """Ask an execution to stop; an active one is asked, the rest are cancelled at once."""
    worker_policy.check_not_worker()
    _xid(xid)
    with _store() as (paths, s):
        if s.execution(xid) is None:
            raise AtlasError(f"unknown execution {xid}", "not_found")
        return {"id": xid, "result": s.request_cancel(xid, "owner")}


def _granted(paths, s, e: dict, step: dict, route_index, now: int) -> bool:
    """True when the owner's grant for this exact action exists and is unused, without consuming it."""
    digest = grants.action_digest(e, step, route_index)
    if records.approval_used(s._db, e["id"], digest):
        return True
    try:
        f = grants.grant_file(paths, e["id"], digest)
        rec = read_json(f) if not is_link(f) else None
    except (OSError, ValueError):
        return False
    return (isinstance(rec, dict) and rec.get("execution") == e["id"] and rec.get("action_digest") == digest
            and isinstance(rec.get("grant"), str) and re.fullmatch(r"[0-9a-f]{32}", rec["grant"])
            and isinstance(rec.get("expires_at"), int) and rec["expires_at"] > now)


def _pending(paths, s, e: dict, now: int) -> list:
    """(step, route_index or None) decisions this execution still waits for, in route order."""
    step, _ = planning.step_order(e["definition"]["work"], admission.outcomes(s.attempts(e["id"])))
    if step is None:
        return []
    if step["kind"] == "approval":
        return [] if _granted(paths, s, e, step, None, now) else [(step, None)]
    return [(step, i) for i, r in enumerate((step.get("execution") or {}).get("routes") or [])
            if r.get("requires_approval") and not _granted(paths, s, e, step, i, now)]


@operation
def approvals() -> list[dict]:
    """Every decision an execution waiting for approval needs from the owner."""
    with _store() as (paths, s):
        now, providers, out = int(time.time()), config.providers(paths), []
        for e in s.executions(states=["waiting_approval"], limit=500):
            for step, idx in _pending(paths, s, e, now):
                r = step["execution"]["routes"][idx] if idx is not None else {}
                route = {"harness": (providers.get(r.get("provider")) or {}).get("harness"), "provider": r.get("provider"), "model": r.get("model")} if idx is not None else None
                message = (step.get("message") or grants.describe(e, step, None)) if idx is None else grants.describe(e, step, idx)
                since = next((t["ts"] for t in reversed(s.transitions(e["id"])) if t["to_state"] == "waiting_approval"), e.get("created_at"))
                out.append({"execution": e["id"], "schedule_id": e["schedule_id"], "name": (e.get("definition") or {}).get("name", e["schedule_id"]), "step": step["id"],
                            "route": route, "route_index": idx, "message": message, "waiting_since": iso(since), "expires_at": iso(e.get("wait_deadline"))})
        return out


def _waiting(paths, s, xid: str):
    """The execution and its pending decisions, or AtlasError not_found / not_waiting."""
    e = s.execution(xid)
    if e is None:
        raise AtlasError(f"unknown execution {xid}", "not_found")
    pending = _pending(paths, s, e, int(time.time())) if e["state"] == "waiting_approval" else []
    if not pending:
        raise AtlasError(f"execution {xid} is not waiting for approval", "not_waiting")
    return e, pending


@operation
def stage_approval(xid: str, route_index: int | None = None) -> dict:
    """Stage the owner's approval; without route_index, the first pending decision."""
    worker_policy.check_not_worker()
    _xid(xid)
    with _store() as (paths, s):
        e, pending = _waiting(paths, s, xid)
        step, first = pending[0]; route_index = first if route_index is None else route_index
        if not any(i == route_index for _, i in pending):
            raise AtlasError(f"route {route_index} is not waiting for approval", "not_waiting")
        return grants.stage(paths, e, step, route_index, expires_at=e.get("wait_deadline") or int(time.time()) + 21600)


@operation
def reject(xid: str) -> dict:
    """Cancel an execution that is waiting for approval."""
    worker_policy.check_not_worker()
    _xid(xid)
    with _store() as (paths, s):
        _waiting(paths, s, xid)
        return {"id": xid, "result": s.request_cancel(xid, "owner: rejected")}


@operation
def quota(refresh: bool = False) -> dict:
    """Quota readings by account and pool; with refresh, read OpenUsage now first."""
    with _store() as (paths, s):
        problem = None
        if refresh:
            now = int(time.time()); rows, problem = OpenUsage().read(now)
            records.save_readings(s._db, [{k: getattr(r, k) for k in ("account_ref", "pool", "remaining", "resets_at", "fetched_at", "expires_at", "status")} for r in rows], now)
        return {"readings": [{k: v for k, v in r.items() if k != "account_ref"} | {"provider": r["account_ref"].split("@", 1)[0]} for r in records.readings(s._db)], "problem": problem}


@operation
def inbox(unread_only: bool = False, limit: int = 50) -> list[dict]:
    """Notifications, newest first."""
    _range(limit, "limit", 1, 500)
    with _store() as (paths, s): return records.inbox(s._db, unread_only, limit)


@operation
def mark_read(key: str | None = None) -> dict:
    """Mark one notification by key, or all, as read."""
    worker_policy.check_not_worker()
    with _store() as (paths, s): return {"changed": records.mark_read(s._db, key)}


@operation
def status() -> dict:
    """Scheduler, database counts and machine resources at a glance."""
    with _store() as (paths, s):
        defs, broken = definitions.load_all(paths)
        unread = s._db.execute("SELECT COUNT(*) FROM notifications WHERE read=0").fetchone()[0]
        return {"daemon": daemon.status(paths), "active": s.count(ACTIVE), "waiting": s.count(WAITING), "queued": s.count(("queued",)),
                "unread": unread, "schedules": len(defs) + len(broken), "resources": coordination.status()}


@operation
def doctor() -> list[dict]:
    """One check per thing that keeps schedules working, each with a plain-sentence detail."""
    paths = api.P(); paths.scheduler.mkdir(mode=0o700, exist_ok=True); st, checks = daemon.status(paths), []
    checks.append({"id": "daemon", "ok": st["running"], "detail": f"running (pid {st.get('pid')})" if st["running"] else "not running; schedules will not fire"})
    try:
        with host.open_store(paths) as s:
            quick = s._db.execute("PRAGMA quick_check").fetchone()[0]
        checks.append({"id": "database", "ok": quick == "ok", "detail": "PRAGMA quick_check ok" if quick == "ok" else f"PRAGMA quick_check: {quick}"})
    except Exception as e:
        checks.append({"id": "database", "ok": False, "detail": str(e)})
    try:
        defs, broken = definitions.load_all(paths)
        bad = [f"{b['id']}: {b['error']}" for b in broken] + [f"{d.id}: {p}" for d in defs for p in definitions.problems(paths, d.data)]
        checks.append({"id": "definitions", "ok": not bad, "detail": "; ".join(bad[:5]) or f"{len(defs)} definition(s), no problems"})
    except Exception as e:
        checks.append({"id": "definitions", "ok": False, "detail": str(e)})
    try:
        ignored = definitions.command_problems(paths)
        checks.append({"id": "commands", "ok": not ignored, "detail": "; ".join(ignored[:5]) or "all command files can be used"})
    except Exception as e:
        checks.append({"id": "commands", "ok": False, "detail": str(e)})
    try:
        providers = config.providers(paths)
        down = [pid for pid, p in providers.items() if p.get("locality") == "local" and p.get("endpoint")
                and not resolver.probe_provider(p)["healthy"]]
        checks.append({"id": "model_servers", "ok": not down, "detail": "all local model servers answer" if not down else "unreachable: " + ", ".join(down)})
    except Exception as e:
        checks.append({"id": "model_servers", "ok": False, "detail": str(e)})
    checks.append({"id": "openusage", "ok": True, "detail": "installed" if os.path.exists(HELPER) else "not installed; quota counts as unknown"})
    return checks
