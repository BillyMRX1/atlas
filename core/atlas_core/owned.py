"""Which processes belong to one run, and ending exactly those.

A process group is not enough: a program can leave it (setsid, a double fork) and go on writing after its run was
reported as finished. Atlas recognises the processes of a run in one of two ways.

* Marked runs: everything in a sandbox that Atlas made (local workers, checks, scheduled commands). On macOS the
  profile names one random service that nothing else on the machine knows, the kernel answers for any process whether
  its sandbox allows that name, and a sandbox is inherited by every child and can never be taken off. On Linux every
  run has its own process-number namespace, made by bubblewrap, whose command line carries the mark as
  `--hostname MARK`; the processes of the run are found by that namespace, and the kernel ends them all when its first
  process ends. On Windows the launcher cage.py starts every run: it holds a job object whose name is the mark, and
  everything of the run ends when the launcher ends, and the launcher ends when the Atlas process that watches it ends.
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
import weakref
from pathlib import Path
from types import SimpleNamespace

from . import platforms, winjob

GRACE = 5.0            # seconds between SIGTERM and SIGKILL for the group of a run whose watcher died
LOOK = 1.0             # seconds between two looks at the children of an unmarked run; a new process makes it look at once
KILL = getattr(signal, "SIGKILL", signal.SIGTERM)   # the strongest signal that exists on every system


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
    if platforms.WINDOWS:
        return platforms.alive(pgid)
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        # only unsignalable members remain (e.g. zombies already re-parented to launchd)
        return False


def signal_group(pgid: int, number: int) -> None:
    """Signal a group that may just be ending: macOS refuses to signal a group of ended processes, and that is no failure.
    On Windows there is no group: the process itself is ended."""
    if platforms.WINDOWS:
        platforms.end_process(pgid)
        return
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


def watched(env: dict[str, str]) -> dict[str, str]:
    """The environment for a run that this process watches. On Windows the launcher ends the run with its watcher, and
    a background run is prepared by one process and watched by another."""
    return {**env, "ATLAS_WATCHER_PID": str(os.getpid())} if platforms.WINDOWS else env


def kill_group(pgid: int, grace: float | None = None, reap=None, mark: str | None = None) -> dict:
    """SIGTERM the process group, SIGKILL after the grace period. `reap` (e.g.
    Popen.poll) lets the parent reap its own child so a zombie leader does not
    look alive. On Windows `mark` names the run's job: the job ends everything of
    the run with the launcher, and the launcher itself by its number. On other
    systems `mark` is ignored."""
    if platforms.WINDOWS:
        if not platforms.alive(pgid):
            return {"pgid": pgid, "result": "already_gone"}
        grace = GRACE if grace is None else grace
        if mark:
            deadline = time.monotonic() + grace
            while time.monotonic() < deadline:
                with contextlib.suppress(OSError):   # again each time: a launcher that was just starting may have made its job only now
                    Marked(mark).kill()
                if reap:
                    reap()
                if not platforms.alive(pgid):
                    return {"pgid": pgid, "result": "terminated", "signal": "job"}
                time.sleep(0.05)
        platforms.end_process(pgid)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if reap:
                reap()
            if not platforms.alive(pgid):
                return {"pgid": pgid, "result": "killed", "signal": "job"}
            time.sleep(0.05)
        return {"pgid": pgid, "result": "killed", "signal": "job"}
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
        os.killpg(pgid, KILL)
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


class _BySandbox:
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
            for sig in (signal.SIGSTOP, KILL):
                for pid in found:
                    if self.has(pid):
                        try:
                            os.kill(pid, sig)
                            stopped.add(pid)
                        except (ProcessLookupError, PermissionError):
                            pass
            time.sleep(0.03)
        return len(stopped), clean >= 2


def _close_namespaces(namespaces: dict) -> None:
    """Close every held namespace descriptor and empty the dict. It never refers to the object that owns them."""
    for fd in namespaces.values():
        with contextlib.suppress(OSError):
            os.close(fd)
    namespaces.clear()


class _ByNamespace:
    """All processes of the run's own process-number namespace. On Linux bubblewrap is started with the mark as
    `--hostname MARK`; every process of the run is in that namespace, and the kernel ends every process of a
    namespace when its first process ends. A remembered namespace is held open by an open descriptor, because
    the kernel gives the number of a namespace to the next one only once nobody holds it open any more."""

    def __init__(self, mark: str):
        self.mark, self.namespaces = mark, {}
        weakref.finalize(self, _close_namespaces, self.namespaces)

    def _carries(self, pid: int) -> bool:
        """Whether ONE process carries the mark: `--hostname MARK` among its arguments, before the first `--` that
        separates bubblewrap's own arguments from the command it runs. Another program with the mark in its
        arguments is no carrier, because its exe is not bwrap."""
        try:
            if os.stat(f"/proc/{pid}").st_uid != os.getuid():
                return False
            exe = os.readlink(f"/proc/{pid}/exe")
            if exe.endswith(" (deleted)"):
                exe = exe[: -len(" (deleted)")]
            if os.path.basename(exe) != "bwrap":
                return False
            args = Path(f"/proc/{pid}/cmdline").read_text(encoding="utf-8", errors="replace").split("\0")
        except (OSError, ValueError):
            return False
        for i, arg in enumerate(args):
            if arg == "--":
                break
            if arg == "--hostname" and args[i + 1:i + 2] == [self.mark]:
                return True
        return False

    def _carriers(self) -> set[int]:
        """Every number in /proc that now carries the mark."""
        found = set()
        for entry in os.listdir("/proc"):
            if entry.isdigit() and self._carries(int(entry)):
                found.add(int(entry))
        return found

    @staticmethod
    def _namespace(pid: int) -> str | None:
        try:
            return os.readlink(f"/proc/{pid}/ns/pid")
        except OSError:
            return None

    def pids(self) -> dict[int, int]:
        """pid -> resident memory in kB: the carriers and every process of this user in their namespaces. The
        namespaces are remembered, so a run whose carrier has already ended is still found. A process that cannot
        be read is left out, and never this process itself."""
        carriers, uid, self_pid = self._carriers(), os.getuid(), os.getpid()
        self_ns = self._namespace(self_pid)
        pending: dict[int, tuple[str, int]] = {}
        for pid in carriers:
            fd = None
            try:
                fd = os.open(f"/proc/{pid}/ns/pid", os.O_RDONLY | os.O_CLOEXEC)
                ns = os.readlink(f"/proc/self/fd/{fd}")
            except OSError:
                if fd is not None:
                    with contextlib.suppress(OSError):
                        os.close(fd)
                continue
            if ns == self_ns or ns in self.namespaces:
                with contextlib.suppress(OSError):
                    os.close(fd)
                continue
            pending[pid] = (ns, fd)
        if pending:                                  # read the carriers again, once: a carrier that has ended may have handed its number to a stranger
            alive = self._carriers()
            for pid, (ns, fd) in pending.items():
                if pid not in alive or ns in self.namespaces:
                    with contextlib.suppress(OSError):
                        os.close(fd)
                else:
                    self.namespaces[ns] = fd
        out = {}
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            pid = int(entry)
            if pid == self_pid:
                continue
            try:
                if os.stat(f"/proc/{entry}").st_uid != uid:
                    continue
                state = Path(f"/proc/{entry}/stat").read_text(encoding="utf-8", errors="replace").rpartition(")")[2].split()[0]
                if state in ("Z", "X"):
                    continue
                if self._namespace(pid) not in self.namespaces and not self._carries(pid):
                    continue
                rss = 0
                for line in Path(f"/proc/{entry}/status").read_text(encoding="utf-8", errors="replace").splitlines():
                    if line.startswith("VmRSS:"):
                        rss = int(line.split()[1])
                        break
            except (OSError, IndexError, ValueError):
                continue
            out[pid] = rss
        return out

    def has(self, pid: int) -> bool:
        return pid in self.pids()

    def rss_kb(self) -> int:
        return sum(self.pids().values())

    def kill(self, seconds: float = 10.0) -> tuple[int, bool]:
        """(processes stopped, all gone). The kernel ends every process of a namespace with its first process, so
        freezing is not needed: two passes in a row that find nothing mean the run is gone."""
        stopped, clean, deadline = set(), 0, time.monotonic() + seconds
        while clean < 2 and time.monotonic() < deadline:
            found = self.pids()
            clean = 0 if found else clean + 1
            for pid in found:
                try:
                    os.kill(pid, KILL)
                    stopped.add(pid)
                except (ProcessLookupError, PermissionError):
                    pass
            time.sleep(0.03)
        return len(stopped), clean >= 2


Marked = winjob.ByJob if platforms.WINDOWS else _ByNamespace if platforms.NAME == "linux" else _BySandbox


# ---------------------------------------------------------------- unmarked runs

def _table() -> dict[int, tuple[int, int, str]]:
    """pid -> (parent, group, start time) of this user's processes that still run."""
    if platforms.NAME == "linux":
        out, uid = {}, os.getuid()
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            try:
                if os.stat(f"/proc/{entry}").st_uid != uid:
                    continue
                fields = Path(f"/proc/{entry}/stat").read_text(encoding="utf-8", errors="replace").rpartition(")")[2].split()
                if not fields or fields[0] in ("Z", "X"):
                    continue
                start = platforms.started(int(entry))
                if start is None:
                    continue
                out[int(entry)] = (int(fields[1]), int(fields[2]), start)
            except (OSError, IndexError, ValueError):
                continue
        return out
    out = _ps("-axo", "pid=,ppid=,pgid=,uid=,stat=,lstart=")
    rows = [ln.split() for ln in out.splitlines()]
    return {int(r[0]): (int(r[1]), int(r[2]), " ".join(r[5:])) for r in rows if len(r) == 10 and int(r[3]) == os.getuid() and "Z" not in r[4]}


class Followed:
    """The children of a run's first process, and theirs, as far as they were seen. A pid counts only with its start time.
    Not followed: processes that a nested Atlas run owns (`others`), and a detached background service of the
    harness itself (`harness`), which may be serving the owner's other sessions."""

    def __init__(self, root: int, start: str, *, harness: str | None = None, others=lambda: set()):
        if platforms.WINDOWS:
            raise SandboxUnavailable("this system cannot follow a program that brings its own sandbox")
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
        if platforms.NAME == "linux":
            try:
                exe = os.readlink(f"/proc/{pid}/exe")
            except OSError:
                return False
        else:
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
            for sig in (signal.SIGSTOP, KILL):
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
    if platforms.WINDOWS:
        return str(release / ".venv" / "Scripts" / "python.exe") if (release / "RELEASE.json").is_file() else sys.executable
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


class _JobKeeper:
    """The keeper of a Windows run: the launcher cage.py holds the run's job object, so no second process is needed.
    The mark names that job; ending it ends everything of the run."""

    def __init__(self, *, mark: str | None = None, harness: str | None = None, jobs: Path | None = None, job: str | None = None, fds=()):
        if mark is None:
            raise SandboxUnavailable("this system cannot follow a program that brings its own sandbox")
        self.mark = mark
        self.proc = SimpleNamespace(pid=os.getpid())

    def watch(self, pid: int, start: str | None) -> None:
        """Nothing to watch: the job holds every process of the run."""

    def end(self, seconds: float = 20.0) -> dict:
        """End the run through its job object and say what was done."""
        try:
            n, gone = Marked(self.mark).kill(seconds)
        except OSError:
            return {"ended": 0, "gone": False, "spared": 0, "unknown": False}
        return {"ended": n, "gone": gone, "spared": 0, "unknown": False}

    def dismiss(self) -> None:
        """Nothing to dismiss: no separate keeper process exists."""


if platforms.WINDOWS:
    Keeper = _JobKeeper     # the launcher watches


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
    events = select.kqueue() if hasattr(select, "kqueue") else None      # the queue of events exists only on macOS
    watched = set()
    if events is not None:
        events.control([select.kevent(0, select.KQ_FILTER_READ, select.KQ_EV_ADD)], 0)

    def waited() -> bool:
        """One wait for the watcher: the queue of events where there is one, else a poll of the standard input. The
        poll is short for a followed run, so that its children are looked at after every wait; a marked run waits
        without a limit, because nothing of it can appear unseen."""
        if events is not None:
            return any(e.filter == select.KQ_FILTER_READ for e in events.control(None, 16, LOOK if followed else None))
        return bool(select.select([0], [], [], 0.05 if followed else None)[0])

    def orders() -> str | None:
        """Wait for the watcher and read what it says: the order when it gave one, None while it has not."""
        nonlocal buf, marked, followed, order
        if not waited():
            return None
        data = os.read(0, 65536)
        if not data:
            return "watcher died"
        *lines, buf = (buf + data).split(b"\n")
        for line in lines:
            said = json.loads(line)
            info.update(said)
            if said.get("gone"):
                return "gone"
            if said.get("end"):
                order = "end"
            if said.get("mark"):
                marked = Marked(said["mark"])
            elif "mark" in said:
                print("watching", flush=True)
            if said.get("pid") and said.get("start") and marked is None:
                followed = Followed(said["pid"], said["start"], harness=info.get("harness"), others=_nested(info.get("jobs"), info.get("job")))
        return order

    while order is None:
        said = orders()
        if said == "gone":
            return 0
        if said == "watcher died":
            order = "watcher died"
        if followed:
            if events is not None:
                with contextlib.suppress(OSError, subprocess.SubprocessError):
                    while new := followed.look().keys() - watched:           # again after each registration: it may have forked just before
                        watched |= new
                        for p in new:
                            with contextlib.suppress(OSError):               # it has ended meanwhile
                                events.control([select.kevent(p, select.KQ_FILTER_PROC, select.KQ_EV_ADD | select.KQ_EV_CLEAR, select.KQ_NOTE_FORK)], 0)
            else:
                with contextlib.suppress(OSError, subprocess.SubprocessError):
                    followed.look()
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
