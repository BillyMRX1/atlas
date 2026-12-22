"""Cross-home coordination for hardware shared by several Atlas homes on one Mac.

Several independent Atlas homes (different $ATLAS_HOME folders) share the same
physical resources: one local model server, the GPU, CPU-heavy builds. Each
home keeps its own lock files today, so two homes can use the same hardware at
once. This module gives all homes of one macOS user a common folder
(~/.local/state/atlas/coordination, or $ATLAS_COORDINATION_DIR) in which they
coordinate through kernel-held advisory locks (flock) and manual reservations.

Programs outside Atlas do not take part: only code that calls this module
honours these locks, and the locks are advisory. Nothing here is a security
boundary between users; it is a politeness mechanism between homes of the same
user.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import stat
from datetime import datetime, timezone
from pathlib import Path
from typing import IO

from .events import now_iso
from .fsutil import write_json

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._:-]{0,80}$")
_LOCK_FILE_RE = re.compile(r"^(?P<name>.+)\.(?P<slot>\d+)\.lock$")
_HOLD_SUFFIX = ".hold.json"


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
    """The folder shared by every Atlas home of this macOS user, created mode 0o700.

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
    if st.st_uid != os.getuid():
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

def acquire(resource: str, *, slots: int = 1, label: str = "", owner: str = "") -> IO[str] | None:
    """Take one free slot of `resource`; None if every slot is busy.

    Returns an open text file object holding the flock; the caller keeps it for
    as long as the resource is needed. The kernel drops the lock when the last
    process holding the open file exits, so a killed holder never leaves a
    stale lock and lock files are never deleted. The object's `fileno()` may be
    handed to a child process (pass_fds), which then keeps the lock.
    Raises Held if an active hold blocks the resource.
    """
    _check(resource)
    if slots < 1:
        raise CoordinationError("slots must be at least 1", code="invalid")
    hold = active_hold(resource)
    if hold is not None:
        raise _held_error(resource, hold)
    for n in range(slots):
        path = _lock_path(resource, n)
        try:
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0), 0o600)
        except OSError as e:
            raise CoordinationError(f"cannot open lock file {path.name}: {e}") from e
        fh = os.fdopen(fd, "a+", encoding="utf-8")
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            continue
        # a hold may have been placed while we were locking: fail closed
        hold = active_hold(resource)
        if hold is not None:
            fh.close()
            raise _held_error(resource, hold)
        meta = {"resource": resource, "slot": n, "pid": os.getpid(),
                "label": label, "owner": owner, "since": now_iso()}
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
        fcntl.flock(fh, fcntl.LOCK_UN)
    except OSError:
        pass
    finally:
        with contextlib.suppress(OSError):
            fh.close()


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
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        except OSError as e:
            unlock_project(held)
            raise CoordinationError(f"cannot open project lock file {path.name}: {e}") from e
        fh = os.fdopen(fd, "a+", encoding="utf-8")
        held.append(fh)
        try:
            fcntl.flock(fh, (fcntl.LOCK_EX if folder == root else fcntl.LOCK_SH) | fcntl.LOCK_NB)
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
            fcntl.flock(fh, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            fh.close()


# --------------------------------------------------------------------- holds

def hold(resource: str, *, reason: str, until: datetime | None = None, by: str = "owner") -> dict:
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
    rec = {"resource": resource, "reason": reason, "by": by, "since": now_iso(), "until": until_iso}
    write_json(_hold_path(resource), rec)
    return rec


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
        raw = path.read_text()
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
                    "slots_seen": len(slots_by_resource.get(res, ()))})
    return out


def _locked_slot_metadata(path: Path) -> dict | None:
    """Metadata of a slot whose lock is held right now; None if the lock is free."""
    try:
        fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0))
    except OSError:
        return None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            pass                            # really held: metadata below is meaningful
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)  # free: unlock at once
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
