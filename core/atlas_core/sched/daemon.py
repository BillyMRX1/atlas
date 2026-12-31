"""The scheduler loop: notices due times, lets executions start when there is room, replaces dead hosts, reports.

It compares wall-clock time every few seconds, so sleep, wake and clock changes need no special handling: some due
times are simply in the past. All work happens in host processes, so stopping or killing the daemon stops no work.
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone

from .. import owned, platforms, worker_policy
from ..events import log_event
from ..fsutil import write_json
from ..paths import AtlasPaths
from . import admission, definitions, notify, planning, records, triggers
from .host import MAX_WAIT, child_env, open_store
from .store import ACTIVE, TERMINAL, WAITING, Store
from ..platforms import is_link

TICK, BUSY_TICK = 15.0, 3.0
LOOK = 1.0                     # between rounds, how often to look whether somebody asked for a run
SPAWN_PATIENCE = 20             # seconds a new host gets to claim its execution
MAX_TAKEOVERS = 5               # a run that keeps killing its host is given up
MAX_HOST_FAILURES = 3


def utc(seconds: float) -> datetime:
    return datetime.fromtimestamp(seconds, timezone.utc)


def frozen(paths: AtlasPaths, d: definitions.Definition) -> dict:
    """The definition an execution keeps: exactly what was approved, with the digests of the commands it names."""
    used = {s["command"] for s in d.data["work"] if s["kind"] == "command"}
    known = definitions.load_commands(paths)
    return {**d.data, "_commands": {c: definitions.command_digest(known[c]) for c in sorted(used) if c in known}}


def next_fire(d: definitions.Definition, after: float) -> int | None:
    """The next due time after a moment, or None when the schedule has ended."""
    due = triggers.next_due(definitions.with_anchor(d.data, utc(d.activated_at)), utc(after))
    return int(due.at.timestamp()) if due and not ended(d, due.at) else None


def ended(d: definitions.Definition, at: datetime) -> bool:
    raw = d.data.get("expires_at")
    if not raw:
        return False
    end = datetime.fromisoformat(raw)
    if end.tzinfo is None:
        end = end.replace(tzinfo=triggers.time_zone(d.data["trigger"].get("timezone", triggers.DEFAULT_TZ)))
    return at >= end


def spawn_host(paths: AtlasPaths, xid: str, fence: int | None) -> subprocess.Popen:
    log = paths.scheduler / "hosts.log"
    with open(log, "ab") as err:
        os.chmod(log, 0o600)
        return subprocess.Popen([sys.executable, "-P", "-m", "atlas_core.sched.host", xid, *([str(fence)] if fence is not None else [])],
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err, env=child_env(paths), cwd=str(paths.root),
                                start_new_session=True, close_fds=True)


class Daemon:
    def __init__(self, paths: AtlasPaths, *, store: Store | None = None, clock=time.time, spawn=spawn_host, gate=None, quota_source=None, show=notify.macos):
        self.paths, self.clock, self.spawn, self.show = paths, clock, spawn, show
        self.store = store or open_store(paths)
        self.gate, self.quota_source = gate, quota_source
        self.gatekeeper: admission.Admission | None = None
        self.hosts: dict[str, tuple[subprocess.Popen, float]] = {}
        self.failures: dict[str, int] = {}
        self.defs: dict[str, definitions.Definition] = {}
        self.pruned_day = ""

    def now(self) -> int:
        return int(self.clock())

    def tick(self) -> float:
        """One round. Returns how many seconds to sleep. One broken schedule never stops the others."""
        settings = admission.scheduler_settings(self.paths)
        if self.gatekeeper is None or self.gatekeeper.settings != settings:
            self.gatekeeper = admission.Admission(self.paths, self.store, gate=self.gate, quota_source=self.quota_source, clock=self.clock)
        self._reap()
        for part in (self.sync, self.fire, self.recover, self.admit, self.report, self.housekeeping):
            try:
                part()
            except Exception as e:
                self._problem(part.__name__, e)
        if self.hosts or self.store.count(("queued", *ACTIVE)):
            return BUSY_TICK
        soon = min((s["next_fire_at"] for s in self.store.schedules() if s["next_fire_at"] and not s["paused"]), default=None)
        return TICK if soon is None else max(0.5, min(TICK, soon - self.clock()))

    def _problem(self, where: str, e: Exception, **ctx) -> None:
        log_event(self.paths, "schedule.error", where=where, error=f"{e.__class__.__name__}: {e}"[:300], **ctx)

    def _reap(self) -> None:
        for xid, (proc, since) in list(self.hosts.items()):
            if proc.poll() is None:
                continue
            del self.hosts[xid]
            row = self.store.execution(xid)
            if row and row["state"] == "queued" and proc.returncode != 0:
                self.failures[xid] = self.failures.get(xid, 0) + 1
                if self.failures[xid] >= MAX_HOST_FAILURES:
                    self.store.transition(xid, "failed", expect="queued", actor="scheduler", reason="the process for this run could not start; see hosts.log")
            else:
                self.failures.pop(xid, None)

    # ---- definitions

    def sync(self) -> None:
        """Bring the cursors in line with the files. Only an approved, unchanged definition has a next due time."""
        found, broken = definitions.load_all(self.paths)
        known = {s["schedule_id"]: s for s in self.store.schedules()}
        self.defs = {d.id: d for d in found if d.active}
        for d in self.defs.values():
            mark, row = f"{d.digest}@{d.activated_at}", known.get(d.id)
            if row is None or row["digest"] != mark:
                self.store.set_schedule(d.id, mark, next_fire(d, d.activated_at))
        for sid, row in known.items():
            if sid in self.defs or row["digest"] == "" or any(b["id"] == sid for b in broken):
                continue                           # unreadable (perhaps being edited): nothing new starts, nothing is lost
            d = next((x for x in found if x.id == sid), None)
            why = d.why if d else "the definition was removed"
            self.store.set_schedule(sid, "", None)
            for e in self.store.executions(sid, states=("queued", *WAITING), limit=1000):
                self.store.request_cancel(e["id"], "scheduler")
            log_event(self.paths, "schedule.deactivated", schedule=sid, reason=why)
            if why != "not activated":
                self._notify(sid, (d.data if d else {}).get("name", sid), {}, "deactivated", None)

    # ---- due times

    def fire(self) -> None:
        now = self.now()
        for row in self.store.schedules():
            d = self.defs.get(row["schedule_id"])
            if d is None or row["next_fire_at"] is None or row["next_fire_at"] > now:
                continue
            try:
                self._fire_one(d, row, now)
            except Exception as e:
                self._problem("fire", e, schedule=d.id)

    def _fire_one(self, d: definitions.Definition, row: dict, now: int) -> None:
        if row["paused"]:                          # time passes while paused; nothing is caught up afterwards
            return self.store.set_schedule(d.id, row["digest"], next_fire(d, now))
        trigger = definitions.with_anchor(d.data, utc(d.activated_at))
        dues = [x for x in triggers.due_between(trigger, utc(row["next_fire_at"] - 1), utc(now), limit=20000) if not ended(d, x.at)]
        plans = planning.plan_due(dues, now, d.data.get("missed"))
        active, pending = self.store.count(ACTIVE, d.id), self.store.count(("queued", *WAITING), d.id)
        action, why = planning.overlap(d.data.get("overlap", "skip"), active=active, pending=pending)
        definition, following = frozen(self.paths, d), next_fire(d, now)
        if not plans:
            return self.store.set_schedule(d.id, row["digest"], following)
        earlier = self.store.executions(d.id, states=("queued", *WAITING, *ACTIVE), limit=1000) if action == "cancel_and_queue" else []
        rows = []
        for p in plans:
            state, reason = ("skipped", why) if p.state == "queued" and action == "skip" else (p.state, p.reason)
            rows.append({"fire_key": p.due.key, "digest": d.digest, "definition": definition, "scheduled_for": int(p.due.at.timestamp()),
                         "priority": d.data.get("priority", 50), "state": state, "reason": reason})
        if self.store.fire_batch(d.id, rows, planned_from=row["next_fire_at"], next_fire_at=following) and any(r["state"] == "queued" for r in rows):
            for e in earlier:
                self.store.request_cancel(e["id"], "scheduler")

    # ---- hosts

    def recover(self) -> None:
        """An expired lease alone proves nothing (the Mac may have slept): only a host that is gone is replaced."""
        for e in self.store.active():
            if e["id"] in self.hosts or owned.same_process(e["host_pid"], e["host_start_time"]):
                continue
            if sum(t["reason"] == "taken over" for t in self.store.transitions(e["id"])) >= MAX_TAKEOVERS:
                fence = self.store.take_over(e["id"], e["fence"], "scheduler", 60, os.getpid(), owned.process_started(os.getpid()) or "unknown")
                if fence:
                    self.store.transition(e["id"], "interrupted", expect=e["state"], actor="scheduler", fence=fence, reason="the process for this run died repeatedly")
                continue
            self._spawn(e["id"], e["fence"])

    def _spawn(self, xid: str, fence: int | None = None) -> None:
        self.hosts[xid] = (self.spawn(self.paths, xid, fence), self.clock())

    def admit(self) -> None:
        now, room = self.now(), self.gatekeeper.settings.get("max_running", 2) - self.store.count(ACTIVE)
        room -= sum((self.store.execution(x) or {}).get("state") == "queued" for x in self.hosts)
        for e in self.store.waiting():
            if planning.give_up(now, e["wait_deadline"]):
                self.store.transition(e["id"], "skipped", expect=e["state"], actor="scheduler", reason=f"waited too long: {e['reason']}")
        rows = [*self.store.ready(), *(e for e in self.store.waiting() if (e["not_before"] or 0) <= now)]
        rows.sort(key=lambda e: (-(e["priority"] + (now - e["created_at"]) / 600), e["scheduled_for"]))      # the one that waits longest is not passed by newer ones
        busy = {e["schedule_id"] for e in self.store.active()}
        for e in rows:
            if e["id"] in self.hosts:
                continue
            alone = e["definition"].get("overlap", "skip") != "allow"
            if alone and e["schedule_id"] in busy:
                continue
            try:
                d = self.gatekeeper.decide(e)
            except Exception as err:
                self._problem("admit", err, execution=e["id"])
                continue
            if d.action == "fail":
                self.store.transition(e["id"], "failed", expect=e["state"], actor="scheduler", reason=d.reason)
            elif d.action == "wait":
                if e["state"] != d.state:
                    self.store.transition(e["id"], d.state, expect=e["state"], actor="scheduler", reason=d.reason, not_before=self._recheck(d, now),
                                          wait_deadline=e["wait_deadline"] or now + e["definition"].get("max_wait_seconds", MAX_WAIT))
            elif room > 0:
                if e["state"] == "queued" or self.store.transition(e["id"], "queued", expect=e["state"], actor="scheduler", reason=d.reason):
                    self._spawn(e["id"])
                    room -= 1
                    busy.add(e["schedule_id"])

    def _recheck(self, d: admission.Decision, now: int) -> int | None:
        """Quota that resets at a known time is not worth checking every few seconds."""
        return min(d.retry_at, now + 1800) if d.state == "waiting_quota" and d.retry_at and d.retry_at > now else None

    # ---- telling the owner

    def report(self) -> None:
        seq = int(self.store.meta("reported_seq", "0"))
        for t in self.store.transitions_after(seq):
            e = self.store.execution(t["execution_id"])
            if e and (t["to_state"] in TERMINAL or t["to_state"] in ("waiting_approval", "waiting_quota")):
                name = e["definition"].get("name", e["schedule_id"])
                self._notify(e["schedule_id"], name, e["definition"], t["to_state"], e["id"])
                log_event(self.paths, "schedule.run", schedule=e["schedule_id"], execution=e["id"], status=t["to_state"])
                row = self.store.schedule(e["schedule_id"])
                limit = e["definition"].get("auto_pause_after_failures", 3)
                if row and not row["paused"] and row["consecutive_failures"] >= limit:
                    self.store.pause(e["schedule_id"], f"{row['consecutive_failures']} failures in a row")
                    self._notify(e["schedule_id"], name, e["definition"], "paused", e["id"])
            self.store.set_meta("reported_seq", str(t["seq"]))

    def _notify(self, sid: str, name: str, definition: dict, kind: str, xid: str | None) -> None:
        channels = notify.wanted(definition, kind)
        if not channels:
            return
        title = notify.title(name, kind)
        if records.notify(self.store._db, schedule_id=sid, kind=kind, execution_id=xid, title=title, now=self.now()) and "macos" in channels \
                and (self.gatekeeper.settings.get("notify") or {}).get("macos"):
            threading.Thread(target=self.show, args=(title,), daemon=True).start()

    def housekeeping(self) -> None:
        """Once a day: remove old output first, later the history itself."""
        today = f"{utc(self.clock()):%Y-%m-%d}"
        if today == self.pruned_day:
            return
        import shutil
        keep = {"history_days": 90, "output_days": 30, **(self.gatekeeper.settings.get("retention") or {})}
        now, runs = self.now(), self.paths.scheduler / "runs"
        for folder in runs.iterdir() if runs.is_dir() else ():
            e = self.store.execution(folder.name)
            if not is_link(folder) and (e is None or (e["ended_at"] and e["ended_at"] < now - keep["output_days"] * 86400)):
                shutil.rmtree(folder, ignore_errors=True)
        records.prune(self.store._db, now - keep["history_days"] * 86400)
        self.pruned_day = today


def status(paths: AtlasPaths) -> dict:
    """Is a scheduler running for this home? The lock decides; the file only adds details."""
    from ..fsutil import read_json
    f = paths.scheduler / "daemon.lock"
    running = False
    if f.exists():
        with open(f, "a+", encoding="utf-8", newline="\n") as fh:
            try:
                platforms.lock(fh, blocking=False)
                platforms.unlock(fh)
            except BlockingIOError:
                running = True
    return {"running": running, **({k: v for k, v in (read_json(paths.scheduler / "daemon.json", {}) or {}).items()} if running else {})}


def replaced(paths: AtlasPaths) -> bool:
    """As a background service: another release was activated since this process started."""
    current = paths.runtime / "current"
    return os.environ.get("ATLAS_SERVICE") == "1" and current.exists() and current.resolve() != paths.source.resolve()


def _rest(d: Daemon, stop: threading.Event, pause: float) -> None:
    """Sleep until the next round, or less if a new run was asked for: a person may be waiting for it."""
    until, seen = time.monotonic() + pause, d.store.last_seq()
    while (left := until - time.monotonic()) > 0 and not stop.wait(min(LOOK, left)):
        try:
            if d.store.last_seq() != seen:
                return
        except Exception:                      # a busy database: the next round is soon enough
            pass


def main() -> int:
    worker_policy.check_not_worker()
    paths = AtlasPaths.from_env()
    from .. import home
    home.require(paths)
    paths.ensure_private_dirs()
    paths.scheduler.mkdir(mode=0o700, exist_ok=True)
    lock = open(paths.scheduler / "daemon.lock", "a+", encoding="utf-8", newline="\n")
    try:
        platforms.lock(lock, blocking=False)
    except BlockingIOError:
        print("a scheduler is already running for this Atlas home", file=sys.stderr)
        return 0
    stop = threading.Event()
    for s in (signal.SIGTERM, signal.SIGINT):
        signal.signal(s, lambda *_: stop.set())
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
    asked = paths.scheduler / "daemon.stop"          # written by `atlas scheduler stop` on Windows
    asked.unlink(missing_ok=True)
    d = Daemon(paths)
    log_event(paths, "schedule.daemon", status="started", pid=os.getpid())
    while not stop.is_set():
        try:
            pause = d.tick()
        except Exception as e:                # for example a configuration file that is being edited
            d._problem("tick", e)
            pause = TICK
        write_json(paths.scheduler / "daemon.json", {"pid": os.getpid(), "beat_at": int(time.time()), "source": str(paths.source), "started": owned.process_started(os.getpid())})
        if replaced(paths):                   # launchd starts the new release; running work is not affected
            log_event(paths, "schedule.daemon", status="replaced", pid=os.getpid())
            return 0
        _rest(d, stop, pause)
        if asked.exists() and asked.read_text(encoding="utf-8") == str(os.getpid()):
            asked.unlink(missing_ok=True)
            stop.set()
    log_event(paths, "schedule.daemon", status="stopped", pid=os.getpid())
    return 0


if __name__ == "__main__":
    sys.exit(main())
