"""Which processes belong to one run, and ending exactly those.

A process group is not enough: a program can leave it (setsid, a double fork) and go on writing after its run was
reported as finished. Atlas recognises the processes of a run in one of two ways.

* Marked runs: everything in a sandbox that Atlas made (local workers, checks, scheduled commands). The profile names
  one random service that nothing else on the machine knows. The kernel answers for any process whether its sandbox
  allows that name. A sandbox is inherited by every child and can never be taken off, so leaving the group, being
  re-parented or clearing the environment changes nothing, and nothing outside the run can match.
* Unmarked runs: programs with a sandbox of their own (the cloud harnesses), which cannot run inside another one.
  Atlas follows their children by parent process and process group while they run. This is best effort: a process that
  detaches twice within a few milliseconds is not seen, and one that cannot be proven to belong to the run is left alone.

Model servers, the scheduler and other runs are started by Atlas outside every worker's sandbox and never match.

The keeper is a small process beside each run. It holds the run's locks; when the process that watches the run dies in any way,
it ends the run's processes before the locks are free again.
"""
from __future__ import annotations

import contextlib
import ctypes
import json
import os
import secrets
import select
import signal
import subprocess
import sys
import time
from pathlib import Path

from . import platforms

GRACE = 5.0            # seconds between SIGTERM and SIGKILL for the group of a run whose watcher died
LOOK = 1.0             # seconds between two looks at the children of an unmarked run; a new process makes it look at once


class SandboxUnavailable(ValueError):
    """The step must not run. `code` is approval_required or sandbox_unavailable."""

    def __init__(self, message: str, code: str = "sandbox_unavailable", **details):
        super().__init__(message)
        self.code, self.details = code, details


def _ps(*what: str) -> str:
    """The process list. A slow answer on a busy computer is asked for again: a clean-up must not stop half-way."""
    for n in range(3):
        try:
            return subprocess.run(["/bin/ps", *what], capture_output=True, text=True, timeout=10, env={"TZ": "UTC", "LC_ALL": "C"}, encoding="utf-8").stdout
        except (OSError, subprocess.TimeoutExpired):
            if n == 2:
                raise
    raise AssertionError


# ------------------------------------------------------------------ any process that Atlas started

def process_started(pid: int | None) -> str | None:
    """Start time of a live process, as text that every Atlas process writes the same way (UTC, C locale)."""
    return platforms.started(int(pid)) if pid else None


def same_process(pid: int | None, start: str | None) -> bool:
    """That very process still runs: a pid alone may have been reused. If the system cannot tell right now, the
    answer is yes: taking living work for dead would start it a second time."""
    if not pid or not start:
        return False
    now = process_started(pid)
    if now is not None:
        return now == start
    return platforms.alive(int(pid))


def group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        # only unsignalable members remain (e.g. zombies already re-parented to launchd)
        return False


def signal_group(pgid: int, number: int) -> None:
    """Signal a group that may just be ending: macOS refuses to signal a group of ended processes, and that is no failure."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, number)


def stop_child(proc, steps: tuple[tuple[int, float | None], ...]) -> None:
    """End a child that leads its own group: each signal in turn, and its time to act on it. The last step should wait without limit
    where the child must be gone afterwards."""
    for number, seconds in steps:
        if proc.poll() is not None:
            return
        signal_group(proc.pid, number)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=seconds)


def kill_group(pgid: int, grace: float | None = None, reap=None) -> dict:
    """SIGTERM the process group, SIGKILL after the grace period. `reap` (e.g.
    Popen.poll) lets the parent reap its own child so a zombie leader does not
    look alive."""
    grace = GRACE if grace is None else grace
    try:
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return {"pgid": pgid, "result": "already_gone"}
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        if reap:
            reap()
        if not group_alive(pgid):
            return {"pgid": pgid, "result": "terminated", "signal": "SIGTERM"}
        time.sleep(0.05)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        return {"pgid": pgid, "result": "terminated", "signal": "SIGTERM"}
    if reap:
        reap()
    return {"pgid": pgid, "result": "killed", "signal": "SIGKILL"}


# ------------------------------------------------------------------ marked runs

_LIBSANDBOX = None
_FILTER_GLOBAL_NAME, _NO_REPORT = 2, 0x40000000


def _sandbox_allows(pid: int, service: str) -> bool:
    """Does this process's kernel sandbox allow looking up the named service?"""
    global _LIBSANDBOX
    if _LIBSANDBOX is None:
        try:
            lib = ctypes.CDLL("/usr/lib/libsandbox.dylib", use_errno=True)
            lib.sandbox_check.argtypes, lib.sandbox_check.restype = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int], ctypes.c_int
        except (OSError, AttributeError) as e:
            raise SandboxUnavailable("cannot identify sandboxed processes on this system, so they could not be stopped") from e
        _LIBSANDBOX = lib
    return _LIBSANDBOX.sandbox_check(pid, b"mach-lookup", _FILTER_GLOBAL_NAME | _NO_REPORT, ctypes.c_char_p(service.encode())) == 0


def new_mark(kind: str) -> str:
    """`verify`: for a profile that denies by default and allows this name. `run`: for one that allows by default and denies it."""
    return f"atlas.{kind}.{secrets.token_hex(16)}"


class Marked:
    """All processes whose sandbox carries the mark. A second random name excludes processes without a sandbox and
    those whose sandbox answers every name alike."""

    def __init__(self, mark: str):
        self.mark, self.denied, self.decoy = mark, mark.startswith("atlas.run."), f"atlas.decoy.{secrets.token_hex(16)}"
        _sandbox_allows(os.getpid(), self.decoy)         # fail before anything starts if the check is unavailable

    def has(self, pid: int) -> bool:
        return (_sandbox_allows(pid, self.mark), _sandbox_allows(pid, self.decoy)) == ((False, True) if self.denied else (True, False))

    def pids(self) -> dict[int, int]:
        out = _ps("-axo", "pid=,uid=,rss=")
        rows = [tuple(map(int, ln.split())) for ln in out.splitlines() if len(ln.split()) == 3]
        return {p: rss for p, uid, rss in rows if uid == os.getuid() and p != os.getpid() and self.has(p)}

    def rss_kb(self) -> int:
        return sum(self.pids().values())

    def kill(self, seconds: float = 10.0) -> tuple[int, bool]:
        """(processes stopped, all gone). Freeze first so nothing can fork away between passes."""
        stopped, clean, deadline = set(), 0, time.monotonic() + seconds
        while clean < 2 and time.monotonic() < deadline:
            found = self.pids()
            clean = 0 if found else clean + 1
            for sig in (signal.SIGSTOP, signal.SIGKILL):
                for pid in found:
                    if self.has(pid):
                        try:
                            os.kill(pid, sig)
                            stopped.add(pid)
                        except (ProcessLookupError, PermissionError):
                            pass
            time.sleep(0.03)
        return len(stopped), clean >= 2


# ---------------------------------------------------------------- unmarked runs

def _table() -> dict[int, tuple[int, int, str]]:
    """pid -> (parent, group, start time) of this user's processes that still run."""
    out = _ps("-axo", "pid=,ppid=,pgid=,uid=,stat=,lstart=")
    rows = [ln.split() for ln in out.splitlines()]
    return {int(r[0]): (int(r[1]), int(r[2]), " ".join(r[5:])) for r in rows if len(r) == 10 and int(r[3]) == os.getuid() and "Z" not in r[4]}


class Followed:
    """The children of a run's first process, and theirs, as far as they were seen. A pid counts only with its start time.
    Not followed: processes that a nested Atlas run owns (`others`), and a detached background service of the
    harness itself (`harness`), which may be serving the owner's other sessions."""

    def __init__(self, root: int, start: str, *, harness: str | None = None, others=lambda: set()):
        self.root, self.harness, self.others = root, harness, others
        self.seen: dict[int, str] = {root: start}
        self.spared: set[int] = set()
        self.groups = {root}                          # led by a member, and never without a process since then

    def look(self) -> dict[int, str]:
        """The members that run now."""
        table, foreign = _table(), self.others()
        alive = {p: s for p, s in self.seen.items() if p in table and table[p][2] == s and p not in foreign}
        self.groups &= {group for _, group, _ in table.values()}
        grown = True
        while grown:
            grown = False
            for p, (parent, group, start) in table.items():
                if p not in alive and p not in foreign and (parent in alive or group in self.groups):
                    alive[p], grown = start, True
            self.groups |= {p for p in alive if table[p][1] == p}
        self.seen.update(alive)
        return alive

    def _is_service(self, pid: int, table: dict) -> bool:
        """A program of the harness that left the run's group and was handed to the system: its shared background service."""
        if not self.harness or pid not in table or table[pid][0] != 1 or table[pid][1] == self.root:
            return False
        exe = _ps("-o", "comm=", "-p", str(pid)).strip()
        return bool(exe) and os.path.realpath(exe) == os.path.realpath(self.harness)

    def kill(self, seconds: float = 10.0) -> tuple[int, bool]:
        stopped, clean, deadline = set(), 0, time.monotonic() + seconds
        while clean < 2 and time.monotonic() < deadline:
            found, table = self.look(), _table()
            for p in [p for p in found if self._is_service(p, table)]:
                self.spared.add(p)
            found = {p: s for p, s in found.items() if p not in self.spared}
            clean = 0 if found else clean + 1
            for sig in (signal.SIGSTOP, signal.SIGKILL):
                now = _table()
                for p, s in found.items():
                    if p in now and now[p][2] == s:
                        try:
                            os.kill(p, sig)
                            stopped.add(p)
                        except (ProcessLookupError, PermissionError):
                            pass
            time.sleep(0.03)
        return len(stopped), clean >= 2


# ------------------------------------------------------------------- the keeper

def python() -> str:
    """The interpreter of this Atlas. A program that embeds Atlas may use another one than an installed release."""
    release = Path(__file__).resolve().parents[2]
    return str(release / ".venv" / "bin" / "python") if (release / "RELEASE.json").is_file() else sys.executable


class Keeper:
    """The keeper as seen by the process that watches the run."""

    def __init__(self, *, mark: str | None = None, harness: str | None = None, jobs: Path | None = None, job: str | None = None, fds=()):
        env = {k: os.environ[k] for k in ("PATH", "HOME", "TMPDIR") if k in os.environ} | {"PYTHONPATH": str(Path(__file__).resolve().parents[1])}
        self.proc = subprocess.Popen([python(), "-P", "-m", "atlas_core.owned"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     env=env, cwd="/", start_new_session=True, close_fds=True, pass_fds=tuple(fds))
        self._say({"mark": mark, "harness": harness, "jobs": str(jobs) if jobs else None, "job": job})
        if mark is None and select.select([self.proc.stdout], [], [], 10)[0]:      # it must be looking before the first child can come and go
            self.proc.stdout.readline()

    def _say(self, what: dict) -> None:
        with contextlib.suppress(OSError, ValueError):
            self.proc.stdin.write(json.dumps(what).encode() + b"\n")
            self.proc.stdin.flush()

    def watch(self, pid: int, start: str | None) -> None:
        self._say({"pid": pid, "start": start})

    def end(self, seconds: float = 20.0) -> dict | None:
        """End what is left of the run and say what was done; None if the keeper itself is gone or does not answer."""
        self._say({"end": True})
        out = b""
        try:
            out, _ = self.proc.communicate(timeout=seconds)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.communicate()
        except (OSError, ValueError):
            pass
        try:
            return json.loads(out)
        except ValueError:
            return None

    def dismiss(self) -> None:
        """The run's processes are known to be gone."""
        self._say({"gone": True})
        with contextlib.suppress(OSError):
            self.proc.stdin.close()
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        self.proc.stdout.close()


def end_group(pid: int, start: str | None, grace: float = GRACE) -> None:
    """What the keeper does when the process that watched the run is gone: the group of the run's first process, if that very
    process still leads it. Unlike `kill_group` it proves ownership and waits for the whole group in one step."""
    if not start or _table().get(pid, (0, 0, ""))[1:] != (pid, start):
        return
    for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 1.0)):
        try:
            os.killpg(pid, sig)
        except (ProcessLookupError, PermissionError):
            return
        end = time.monotonic() + wait
        while time.monotonic() < end and any(g == pid for _, g, _ in _table().values()):
            time.sleep(0.1)


def _nested(jobs: str | None, job: str | None):
    """Processes that watch other runs of this Atlas home: a run inside a run has its own owner."""
    ended = {job}

    def pids() -> set[int]:
        out = set()
        for f in Path(jobs).glob("j_*.json") if jobs else ():
            if f.stem in ended:
                continue
            try:
                r = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if r.get("status") in ("starting", "running"):
                out |= {r.get("supervisor_pid"), r.get("keeper_pid")} - {None}
            else:
                ended.add(f.stem)
        return out
    return pids


def keep() -> int:
    """Main loop of the keeper. Standard input is the only link to the watcher: its end means that the watcher died."""
    for s in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM):
        signal.signal(s, signal.SIG_IGN)              # it leaves when its run has ended, not before
    buf, marked, followed, info, order = b"", None, None, {}, None
    events, watched = select.kqueue(), set()
    events.control([select.kevent(0, select.KQ_FILTER_READ, select.KQ_EV_ADD)], 0)
    while order is None:
        if any(e.filter == select.KQ_FILTER_READ for e in events.control(None, 16, LOOK if followed else None)):
            data = os.read(0, 65536)
            if not data:
                order = "watcher died"
                break
            *lines, buf = (buf + data).split(b"\n")
            for line in lines:
                said = json.loads(line)
                info.update(said)
                if said.get("gone"):
                    return 0
                if said.get("end"):
                    order = "end"
                if said.get("mark"):
                    marked = Marked(said["mark"])
                elif "mark" in said:
                    print("watching", flush=True)
                if said.get("pid") and said.get("start") and marked is None:
                    followed = Followed(said["pid"], said["start"], harness=info.get("harness"), others=_nested(info.get("jobs"), info.get("job")))
        if followed:
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                while new := followed.look().keys() - watched:           # again after each registration: it may have forked just before
                    watched |= new
                    for p in new:
                        with contextlib.suppress(OSError):               # it has ended meanwhile
                            events.control([select.kevent(p, select.KQ_FILTER_PROC, select.KQ_EV_ADD | select.KQ_EV_CLEAR, select.KQ_NOTE_FORK)], 0)
    if order != "end" and info.get("pid"):
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            end_group(info["pid"], info.get("start"))
    if order != "end":
        time.sleep(0.5)                               # a program started at the last moment is in its sandbox by now
    who = marked or followed
    ended, gone = 0, False
    for _ in range(3):
        try:
            n, gone = who.kill() if who else (0, True)
            ended += n
            break
        except (OSError, subprocess.SubprocessError):          # the process list did not answer; nothing is known to be gone
            time.sleep(1)
    with contextlib.suppress(OSError):
        print(json.dumps({"ended": ended, "gone": gone, "spared": len(followed.spared) if followed else 0,
                          "unknown": who is None and "pid" in info}), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(keep())
