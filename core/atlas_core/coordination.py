"""Cross-home coordination for hardware shared by several Atlas homes on one computer.

Several independent Atlas homes (different $ATLAS_HOME folders) share the same
physical resources: one local model server, the GPU, CPU-heavy builds. Each
home keeps its own lock files today, so two homes can use the same hardware at
once. This module gives all homes of one user a common folder
(~/.local/state/atlas/coordination, or $ATLAS_COORDINATION_DIR) in which they
coordinate through kernel-held advisory locks (flock) and manual reservations.

Programs outside Atlas do not take part: only code that calls this module
honours these locks, and the locks are advisory. Nothing here is a security
boundary between users; it is a politeness mechanism between homes of the same
user.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import stat
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import IO, Callable

from .events import now_iso
from . import config, platforms
from .fsutil import write_json

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._:-]{0,80}$")
_LOCK_FILE_RE = re.compile(r"^(?P<name>.+)\.(?P<slot>\d+)\.lock$")
_HOLD_SUFFIX = ".hold.json"
_TICKET_RE = re.compile(r"^(?P<turn>\d{20})-(?P<priority>[a-z]+)-(?P<pid>\d+)-[0-9a-f]{8}\.wait$")
# Who goes first when several wait. The number is a handicap in units of AGING seconds on the time of arrival,
# so a more urgent request overtakes, but only those that arrived shortly before it: nobody waits forever.
PRIORITIES = {"interactive": 0, "scheduled": 1, "normal": 2, "background": 3}
AGING = 120
PROJECT_FAIRNESS_S = 30         # bounded per-project penalty when the same project already holds or waits
SWITCH = "model_switch"         # `kind` of a hold that Atlas itself places while an on-demand model runs
MAINTENANCE_RESOURCE = "atlas-runtime-maintenance"
MAINTENANCE_KIND = "runtime_maintenance"


class CoordinationError(ValueError):
    """A coordination request was refused. `code` classifies the refusal."""

    def __init__(self, message: str, code: str = "coordination") -> None:
        super().__init__(message)
        self.code = code


class Held(CoordinationError):
    """An active manual hold blocks the resource."""

    def __init__(self, message: str, hold: dict) -> None:
        super().__init__(message, code="held")
        self.hold = hold


# --------------------------------------------------------------------- folder

def directory() -> Path:
    """The folder shared by every Atlas home of this user, created mode 0o700.

    Raises CoordinationError if the path exists but is a symlink, is not a
    directory, or is not owned by the current user.
    """
    env = os.environ.get("ATLAS_COORDINATION_DIR")
    p = Path(env) if env else Path.home() / ".local" / "state" / "atlas" / "coordination"
    try:
        st = os.lstat(p)
    except FileNotFoundError:
        p.mkdir(parents=True, exist_ok=True)
        os.chmod(p, 0o700)
        return p
    if stat.S_ISLNK(st.st_mode):
        raise CoordinationError(f"coordination directory {p} is a symlink; refusing to use it")
    if not stat.S_ISDIR(st.st_mode):
        raise CoordinationError(f"coordination directory {p} is not a directory; refusing to use it")
    if not platforms.WINDOWS and st.st_uid != os.getuid():
        raise CoordinationError(f"coordination directory {p} is not owned by the current user; refusing to use it")
    os.chmod(p, 0o700)
    return p


def _check(resource: str) -> None:
    if not isinstance(resource, str) or not NAME_RE.match(resource):
        raise CoordinationError(f"invalid resource name: {resource!r}", code="invalid")


def _lock_path(resource: str, slot: int) -> Path:
    # ':' is illegal in file names on some tools, so file names swap it for '_'.
    return directory() / f"{resource.replace(':', '_')}.{slot}.lock"


def _hold_path(resource: str) -> Path:
    return directory() / f"{resource.replace(':', '_')}{_HOLD_SUFFIX}"


# ---------------------------------------------------------------------- locks

def acquire(resource: str, *, slots: int = 1, label: str = "", owner: str = "", project: str = "", ticket: Path | None = None) -> IO[str] | None:
    """Take one free slot of `resource`; None if every slot is busy.

    Returns an open text file object holding the flock; the caller keeps it for
    as long as the resource is needed. The kernel drops the lock when the last
    process holding the open file exits, so a killed holder never leaves a
    stale lock and lock files are never deleted. The object's `fileno()` may be
    handed to a child process (pass_fds), which then keeps the lock.
    Raises Held if an active hold blocks the resource. While others wait in the queue, only the first of them
    (`ticket`) gets a free slot; see `wait`.
    """
    _check(resource)
    if slots < 1:
        raise CoordinationError("slots must be at least 1", code="invalid")
    hold = active_hold(resource)
    if hold is not None:
        raise _held_error(resource, hold)
    if (queue := waiting(resource)) and queue[0]["ticket"] != (ticket.name if ticket else None):
        return None
    for n in range(slots):
        path = _lock_path(resource, n)
        try:
            fd = platforms.open_nofollow(path, os.O_RDWR | os.O_CREAT)
        except OSError as e:
            raise CoordinationError(f"cannot open lock file {path.name}: {e}") from e
        fh = os.fdopen(fd, "a+", encoding="utf-8")
        try:
            platforms.lock(fh, blocking=False)
        except OSError:
            fh.close()
            continue
        # a hold may have been placed while we were locking: fail closed
        hold = active_hold(resource)
        if hold is not None:
            fh.close()
            raise _held_error(resource, hold)
        meta = {"resource": resource, "slot": n, "pid": os.getpid(),
                "label": label, "owner": owner, "project": project, "since": now_iso()}
        fh.truncate(0)
        fh.seek(0)
        fh.write(json.dumps(meta, sort_keys=True) + "\n")
        fh.flush()
        return fh
    return None


def release(fh: IO[str] | None) -> None:
    """Free a slot taken with `acquire`. Accepts None; never raises OSError."""
    if fh is None:
        return
    with contextlib.suppress(OSError, ValueError):
        fh.truncate(0)
    try:
        platforms.unlock(fh)
    except OSError:
        pass
    finally:
        with contextlib.suppress(OSError):
            fh.close()


# --------------------------------------------------------------------- queue

def _queue_dir(resource: str) -> Path:
    return directory() / f"{resource.replace(':', '_')}.queue"


def _same_project_load(resource: str, project: str) -> int:
    """How many active holders or waiting tickets already belong to `project`."""
    if not project:
        return 0
    count = 0
    try:
        for p in directory().iterdir():
            m = _LOCK_FILE_RE.match(p.name)
            if m and m.group("name").replace("_", ":") == resource:
                meta = _locked_slot_metadata(p)
                if meta and meta.get("project") == project:
                    count += 1
    except OSError:
        pass
    for w in waiting(resource):
        if w.get("project") == project:
            count += 1
    return count


def _enter(resource: str, priority: str, label: str, owner: str, *, project: str = "") -> tuple[Path, IO[str]]:
    """Join the queue. The ticket counts only while this process holds its lock, so a waiter that dies leaves at once."""
    d = _queue_dir(resource)
    d.mkdir(mode=0o700, exist_ok=True)
    # Bounded per-project fairness offset: never exceeds AGING seconds so interactive stays ahead and nobody starves.
    fairness_s = min(AGING // 2, _same_project_load(resource, project) * PROJECT_FAIRNESS_S) if project else 0
    turn = time.time_ns() + (PRIORITIES[priority] * AGING + fairness_s) * 10**9
    path = d / f"{turn:020d}-{priority}-{os.getpid()}-{secrets.token_hex(4)}.wait"
    new = path if platforms.WINDOWS else path.with_suffix(".new")      # Windows cannot rename an open file
    fh = os.fdopen(platforms.open_nofollow(new, os.O_RDWR | os.O_CREAT | os.O_EXCL), "w", encoding="utf-8")
    platforms.lock(fh, blocking=False)
    fh.write(json.dumps({"label": label, "owner": owner, "project": project, "since": now_iso(), "entered_epoch": round(time.time(), 3)}) + "\n")
    fh.flush()
    if new != path:
        os.rename(new, path)        # visible only once it is locked
    return path, fh


def waiting(resource: str) -> list[dict]:
    """Those who wait for `resource`, next one first. Tickets of ended processes are removed."""
    _check(resource)
    out: list[dict] = []
    try:
        names = sorted(p.name for p in _queue_dir(resource).iterdir())
    except FileNotFoundError:
        return out
    for name in names:
        m = _TICKET_RE.match(name)
        if not m:
            continue
        path = _queue_dir(resource) / name
        meta = _locked_slot_metadata(path)
        if meta is None:
            with contextlib.suppress(OSError):
                path.unlink()
            continue
        out.append({"ticket": name, "priority": m["priority"], "pid": int(m["pid"]), "label": meta.get("label", ""),
                    "owner": meta.get("owner", ""), "project": meta.get("project", ""), "since": meta.get("since", ""),
                    "entered_epoch": meta.get("entered_epoch")})
    return out


def queue_status(resource: str, *, avg_duration_s: float | None = None) -> dict:
    """Structured queue & holder snapshot for `resource`.

    `estimated_wait_s` is strictly `None` when no empirical `avg_duration_s` sample is supplied — never fabricated.
    """
    _check(resource)
    hold = active_hold(resource)
    in_use: list[dict] = []
    prefix = resource.replace(":", "_")
    try:
        for p in sorted(directory().iterdir()):
            m = _LOCK_FILE_RE.match(p.name)
            if m and m.group("name") == prefix:
                meta = _locked_slot_metadata(p)
                if meta is not None:
                    in_use.append({"slot": int(m.group("slot")), "pid": meta.get("pid"),
                                   "label": meta.get("label", ""), "owner": meta.get("owner", ""),
                                   "project": meta.get("project", ""), "since": meta.get("since", "")})
    except OSError:
        pass
    now_ep = time.time()
    q_rows: list[dict] = []
    for idx, w in enumerate(waiting(resource)):
        entered = w.get("entered_epoch")
        wait_s = round(max(0.0, now_ep - float(entered)), 1) if isinstance(entered, (int, float)) else None
        est = round((idx + (1 if in_use else 0)) * float(avg_duration_s), 1) if (avg_duration_s is not None and avg_duration_s > 0) else None
        q_rows.append({**w, "position": idx + 1, "wait_s": wait_s, "estimated_wait_s": est})
    if hold is not None:
        state = "switch_in_progress" if is_switch(hold) else "held"
    elif in_use:
        state = "busy"
    else:
        state = "idle"
    total_est = (
        round((len(q_rows) + (1 if in_use else 0)) * float(avg_duration_s), 1)
        if (avg_duration_s is not None and avg_duration_s > 0 and (in_use or q_rows))
        else 0.0 if (not in_use and not q_rows and hold is None) else None
    )
    return {
        "resource": resource,
        "state": state,
        "hold": hold,
        "active_holders": in_use,
        "waiting": q_rows,
        "queue_depth": len(q_rows),
        "estimated_wait_s": total_est,
        "estimate_basis": f"avg_duration_s={avg_duration_s}" if (avg_duration_s is not None and avg_duration_s > 0) else "unknown (no duration sample)",
    }


def is_switch(hold: dict | None) -> bool:
    """A hold that Atlas placed for an on-demand model (older versions wrote only the job's id), not a person's reservation."""
    return bool(hold) and (hold.get("kind") == SWITCH or bool(re.fullmatch(r"j_[0-9a-f]{16}", str(hold.get("by") or ""))))


def wait(resource: str, *, seconds: float, slots: int = 1, priority: str = "normal", label: str = "", owner: str = "",
         project: str = "", cancelled: Callable[[], bool] = lambda: False, on_switch: Callable[[], object] = lambda: None, poll: float = 0.5) -> IO[str] | None:
    """Like `acquire`, but waits its turn for at most `seconds`. None if the time is over or `cancelled` says so.

    It also waits while an on-demand model runs. `on_switch` is called then, now and again, to finish a switch
    whose process died. A person's reservation is not waited for: Held is raised at once.
    Only this function waits; every other lock in Atlas is tried once, so there is no circle of waiters.
    """
    if priority not in PRIORITIES:
        raise CoordinationError(f"unknown priority '{priority}': use {', '.join(PRIORITIES)}", code="invalid")
    end, looked, ticket, lock = time.monotonic() + seconds, None, None, None
    try:
        while True:
            held = None
            try:
                if (fh := acquire(resource, slots=slots, label=label, owner=owner, project=project, ticket=ticket)) is not None:
                    return fh
            except Held as e:
                if not is_switch(e.hold):
                    raise
                held = e
                if looked is None or time.monotonic() - looked >= 15:
                    on_switch()
                    looked = time.monotonic()
                    if active_hold(resource) is None:
                        continue
            if time.monotonic() >= end or cancelled():
                if held:
                    raise held
                return None
            if ticket is None:
                ticket, lock = _enter(resource, priority, label, owner, project=project)
            time.sleep(min(poll, max(0.0, end - time.monotonic())))
    finally:
        if ticket is not None:
            with contextlib.suppress(OSError):
                ticket.unlink()
            lock.close()


def claim(resource: str) -> list[IO[str]] | None:
    """Every slot of `resource`, whatever hold is on it; None if one is in use. A switch keeps its slot locked until
    it has cleaned up, also when the program that asked for it is gone. So success proves that no switch is going on."""
    _check(resource)
    out: list[IO[str]] = []
    paths = {_lock_path(resource, 0), *(p for p in directory().iterdir() if (m := _LOCK_FILE_RE.match(p.name)) and m["name"] == resource.replace(":", "_"))}
    for path in sorted(paths):
        fh = os.fdopen(platforms.open_nofollow(path, os.O_RDWR | os.O_CREAT), "a+", encoding="utf-8")
        out.append(fh)
        try:
            platforms.lock(fh, blocking=False)
        except OSError:
            for x in out:
                x.close()
            return None
    return out


def lock_project(root: Path, *, label: str = "", owner: str = "") -> list[IO[str]] | None:
    """One writer at a time in a project, across every Atlas home; None if another writer is active.

    Takes the project folder exclusively and every folder above it shared, so a run in a project that
    contains (or lies inside) a project being written is refused too, while siblings do not disturb each
    other. Files are named by device and inode: spelling, letter case and links do not matter.
    Hand the open files to the worker process: the kernel then keeps the lock for as long as it can write.
    """
    d = directory() / "projects"
    d.mkdir(mode=0o700, exist_ok=True)
    held: list[IO[str]] = []
    root = Path(root).resolve()
    for folder in (root, *root.parents):
        st = os.stat(folder)
        path = d / f"{st.st_dev:x}-{st.st_ino:x}.lock"
        try:
            fd = platforms.open_nofollow(path, os.O_RDWR | os.O_CREAT)
        except OSError as e:
            unlock_project(held)
            raise CoordinationError(f"cannot open project lock file {path.name}: {e}") from e
        fh = os.fdopen(fd, "a+", encoding="utf-8")
        held.append(fh)
        try:
            platforms.lock(fh, shared=folder != root, blocking=False)
        except OSError:
            unlock_project(held)
            return None
        if folder == root:
            fh.truncate(0)
            fh.write(json.dumps({"project": str(root), "pid": os.getpid(), "label": label, "owner": owner, "since": now_iso()}) + "\n")
            fh.flush()
    return held


def unlock_project(held: list[IO[str]] | None) -> None:
    """Free a project taken with `lock_project`, also when a leftover process still has the files open."""
    for fh in held or []:
        with contextlib.suppress(OSError, ValueError):
            platforms.unlock(fh)
        with contextlib.suppress(OSError):
            fh.close()


# --------------------------------------------------------------------- holds

def hold(resource: str, *, reason: str, until: datetime | None = None, by: str = "owner", **more: str) -> dict:
    """Reserve `resource` manually (for example for a benchmark). Returns the record."""
    _check(resource)
    if not isinstance(reason, str) or len(reason.strip()) < 3:
        raise CoordinationError("hold reason must be at least 3 characters", code="invalid")
    until_iso: str | None = None
    if until is not None:
        if until.tzinfo is None:
            raise CoordinationError("hold 'until' must be timezone-aware", code="invalid")
        if until <= datetime.now(timezone.utc):
            raise CoordinationError("hold 'until' is in the past", code="invalid")
        until_iso = until.astimezone(timezone.utc).isoformat(timespec="seconds")
    existing = active_hold(resource)
    if existing is not None:
        raise CoordinationError(
            f"resource '{resource}' is already held: {existing.get('reason') or 'held'}", code="held")
    rec = {"resource": resource, "reason": reason, "by": by, "since": now_iso(), "until": until_iso, **more}
    write_json(_hold_path(resource), rec)
    return rec


def note(resource: str, by: str, **more: str) -> None:
    """Add facts to the hold that `by` placed, for `atlas resources status`. Does nothing if it is another's."""
    rec = active_hold(resource)
    if rec and rec.get("by") == by:
        write_json(_hold_path(resource), {**rec, **more})


def unhold(resource: str) -> bool:
    """Remove the hold of `resource`; True if one was there."""
    _check(resource)
    try:
        _hold_path(resource).unlink()
    except FileNotFoundError:
        return False
    return True


def active_hold(resource: str) -> dict | None:
    """The hold that currently blocks `resource`, or None.

    An expired hold is removed and ignored. A hold file that cannot be parsed
    counts as an active hold with reason "unreadable hold file" (fail closed).
    """
    _check(resource)
    path = _hold_path(resource)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError:
        return {"resource": resource, "reason": "unreadable hold file", "by": "", "since": None, "until": None}
    try:
        rec = json.loads(raw)
    except ValueError:
        rec = None
    if not isinstance(rec, dict):
        return {"resource": resource, "reason": "unreadable hold file", "by": "", "since": None, "until": None}
    until = rec.get("until")
    if until:
        end: datetime | None = None
        try:
            parsed = datetime.fromisoformat(str(until))
            end = parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            end = None                      # unparseable end time: keep blocking (fail closed)
        if end is not None and end <= datetime.now(timezone.utc):
            with contextlib.suppress(OSError):
                path.unlink()
            return None
    rec.setdefault("resource", resource)
    return rec


def _held_error(resource: str, hold: dict) -> Held:
    reason = hold.get("reason") or "held"
    end = hold.get("until") or "no end time"
    return Held(f"resource '{resource}' is held ({reason}) until {end}", hold)


# --------------------------------------------------------------------- status

def status() -> list[dict]:
    """One entry per resource seen in the folder, sorted by name.

    {"resource", "hold": dict|None, "in_use": [slot records], "slots_seen": int}
    A slot counts as in use only if its lock is really held (tested with
    LOCK_NB, then unlocked again at once); metadata left in an unlocked file
    is never reported.
    """
    d = directory()
    slots_by_resource: dict[str, set[int]] = {}
    holds: dict[str, Path] = {}
    for p in sorted(d.iterdir()):
        m = _LOCK_FILE_RE.match(p.name)
        if m:
            res = m.group("name").replace("_", ":")
            slots_by_resource.setdefault(res, set()).add(int(m.group("slot")))
            continue
        if p.name.endswith(_HOLD_SUFFIX):
            holds[p.name[: -len(_HOLD_SUFFIX)].replace("_", ":")] = p
    out: list[dict] = []
    for res in sorted(set(slots_by_resource) | set(holds)):
        in_use: list[dict] = []
        for n in sorted(slots_by_resource.get(res, ())):
            meta = _locked_slot_metadata(_lock_path(res, n))
            if meta is None:
                continue                    # lock free: any metadata left behind is stale
            in_use.append({"slot": n, "pid": meta.get("pid"), "label": meta.get("label", ""),
                           "owner": meta.get("owner", ""), "since": meta.get("since", "")})
        out.append({"resource": res, "hold": active_hold(res), "in_use": in_use,
                    "waiting": waiting(res), "slots_seen": len(slots_by_resource.get(res, ()))})
    return out


def _locked_slot_metadata(path: Path) -> dict | None:
    """Metadata of a slot whose lock is held right now; None if the lock is free."""
    try:
        fd = platforms.open_nofollow(path, os.O_RDWR)
    except OSError:
        return None
    try:
        try:
            platforms.lock(fd, blocking=False)
        except OSError:
            pass                            # really held: metadata below is meaningful
        else:
            platforms.unlock(fd)  # free: unlock at once
            return None
        try:
            data = os.read(fd, 4096)
        except OSError:
            data = b""
        lines = data.decode("utf-8", "replace").splitlines()
        try:
            meta = json.loads(lines[0]) if lines else {}
        except ValueError:
            meta = {}
        return meta if isinstance(meta, dict) else {}
    finally:
        os.close(fd)


def local_resource(endpoint: str | None) -> str | None:
    """Machine-wide name of the model server behind a local endpoint, the same for every Atlas home."""
    at = config.local_endpoint(endpoint)
    return f"local-llm:{at[0]}:{at[1]}" if at else None


def maintenance_gate_active() -> dict | None:
    """Return the active runtime maintenance hold (fails closed on unreadable hold file), or None."""
    try:
        path = _hold_path(MAINTENANCE_RESOURCE)
    except CoordinationError:
        return {"resource": MAINTENANCE_RESOURCE, "reason": "coordination directory unavailable", "by": "", "kind": MAINTENANCE_KIND}
    if not path.exists():
        return None
    return active_hold(MAINTENANCE_RESOURCE)


def acquire_maintenance_gate(*, reason: str, by: str = "upgrade", until: datetime | None = None) -> dict:
    """Place an exclusive runtime maintenance hold so runner and scheduler defer new work."""
    return hold(MAINTENANCE_RESOURCE, reason=reason, by=by, until=until, kind=MAINTENANCE_KIND)


def release_maintenance_gate(*, by: str | None = None) -> bool:
    """Lift the runtime maintenance hold (if owned by ``by``, or unconditionally when ``by`` is None)."""
    if by is not None:
        rec = active_hold(MAINTENANCE_RESOURCE)
        if rec is None:
            return False
        if rec.get("by") != by:
            return False
    return unhold(MAINTENANCE_RESOURCE)


def active_project_locks() -> list[dict]:
    """Return metadata for project lock files currently flock-held across any Atlas home."""
    d = directory() / "projects"
    if not d.is_dir():
        return []
    held: list[dict] = []
    for p in sorted(d.iterdir()):
        if not p.name.endswith(".lock") or not p.is_file():
            continue
        meta = _locked_slot_metadata(p)
        if meta is None:
            continue
        held.append({
            "file": p.name,
            "project": meta.get("project", ""),
            "pid": meta.get("pid"),
            "label": meta.get("label", ""),
            "owner": meta.get("owner", ""),
            "since": meta.get("since", ""),
        })
    return held
