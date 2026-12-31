"""The Windows branch of owned.py, judged by the contract on every system.

Everything here stands in for the system calls with monkeypatch, so the tests run on macOS and Linux too; only the
last two tests touch a real process, and only on Windows. Modules are imported once and patched, never reloaded.
"""
import os
import subprocess
import sys

import pytest

from atlas_core import owned, platforms, runner


class _Clock:
    """Stands in for the `time` module: every look at the clock is 0.05 seconds later than the last, and sleep
    does nothing, so a loop that runs for seconds of budget costs no real time."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        self.now += 0.05
        return self.now

    def sleep(self, _seconds):
        pass


class _Alive:
    """Stands in for platforms.alive: the number lives until the stand-in says it has ended."""

    def __init__(self, alive=True):
        self.alive, self.calls = alive, 0

    def __call__(self, _pid):
        self.calls += 1
        return self.alive


class _Ended:
    """Stands in for platforms.end_process; remembers every number it was told to end."""

    def __init__(self):
        self.called = []

    def __call__(self, pid):
        self.called.append(pid)
        return True


def windows(monkeypatch, *, alive=None, ended=None, marked=None, clock=True):
    """The Windows stand-ins kill_group needs, installed at once."""
    monkeypatch.setattr(platforms, "WINDOWS", True)
    if alive is not None:
        monkeypatch.setattr(platforms, "alive", alive)
    if ended is not None:
        monkeypatch.setattr(platforms, "end_process", ended)
    if marked is not None:
        monkeypatch.setattr(owned, "Marked", marked)
    if clock:
        monkeypatch.setattr(owned, "time", _Clock())


# ------------------------------------------------------------------ passed and apart

def test_passed_and_apart_follow_the_system(monkeypatch):
    monkeypatch.setattr(platforms, "WINDOWS", True)
    assert platforms.passed((3, 4)) == {}                 # a lock belongs to the process that took it
    assert platforms.apart() == {"creationflags": 0x08000200}
    monkeypatch.setattr(platforms, "WINDOWS", False)
    assert platforms.passed((3, 4)) == {"pass_fds": (3, 4)}
    assert platforms.apart() == {"start_new_session": True}


# ------------------------------------------------------------------ kill_group

def test_kill_group_of_a_group_that_already_gone(monkeypatch):
    alive, ended = _Alive(alive=False), _Ended()
    jobs = []
    windows(monkeypatch, alive=alive, ended=ended, marked=lambda mark: jobs.append(mark))
    out = owned.kill_group(4242, grace=0.2, mark="atlas.run.x")
    assert out == {"pgid": 4242, "result": "already_gone"}
    assert jobs == [] and ended.called == []              # nothing was opened, nothing was ended


def test_with_a_mark_the_launcher_ends_by_itself(monkeypatch):
    alive, ended = _Alive(), _Ended()
    jobs = []

    class Job:
        def __init__(self, mark):
            self.mark, self.kills = mark, 0

        def kill(self, seconds=10.0):
            self.kills += 1
            alive.alive = False                           # the job ended the run with its launcher
            return self.kills, True

    def make(mark):
        job = Job(mark)
        jobs.append(job)
        return job

    windows(monkeypatch, alive=alive, ended=ended, marked=make)
    reaped = []

    def reap():
        reaped.append(True)

    out = owned.kill_group(4242, grace=0.5, reap=reap, mark="atlas.run.x")
    assert out == {"pgid": 4242, "result": "terminated", "signal": "job"}
    assert len(jobs) >= 1 and jobs[0].mark == "atlas.run.x" and jobs[0].kills >= 1
    assert reaped, "the parent was asked to reap its own child"
    assert ended.called == [], "the job ended it: the number was never ended by force"


def test_with_a_mark_that_stays_the_launcher_is_ended_by_number(monkeypatch):
    alive, ended = _Alive(), _Ended()
    jobs = []

    class Job:
        def __init__(self, mark):
            self.mark, self.kills = mark, 0

        def kill(self, seconds=10.0):
            self.kills += 1
            return self.kills, False                      # it still lives

    def make(mark):
        job = Job(mark)
        jobs.append(job)
        return job

    windows(monkeypatch, alive=alive, ended=ended, marked=make)
    out = owned.kill_group(4242, grace=0.2, mark="atlas.run.x")
    assert out == {"pgid": 4242, "result": "killed", "signal": "job"}
    assert jobs and jobs[0].kills >= 1                    # the job was asked first ...
    assert ended.called == [4242]                         # ... then the number was ended by force


def test_without_a_mark_the_launcher_is_ended_by_number(monkeypatch):
    alive, ended = _Alive(), _Ended()
    jobs = []
    windows(monkeypatch, alive=alive, ended=ended, marked=lambda mark: jobs.append(mark))
    out = owned.kill_group(4242, grace=0.2, mark=None)
    assert out == {"pgid": 4242, "result": "killed", "signal": "job"}
    assert jobs == [], "on Windows a mark was not given: no job to end"
    assert ended.called == [4242]


# ------------------------------------------------------------------ the keeper of a Windows run

def test_job_keeper_ends_the_run_through_its_job(monkeypatch):
    monkeypatch.setattr(platforms, "WINDOWS", True)
    asked = []

    class Job:
        def __init__(self, mark):
            asked.append(mark)

        def kill(self, seconds=10.0):
            return 3, True

    monkeypatch.setattr(owned, "Marked", Job)
    keeper = owned._JobKeeper(mark="atlas.run.x")
    assert keeper.proc.pid == os.getpid()                 # no second process: this one is the watch
    assert keeper.watch(1, "s") is None and keeper.dismiss() is None
    assert keeper.end() == {"ended": 3, "gone": True, "spared": 0, "unknown": False}
    assert asked == ["atlas.run.x"]


def test_job_keeper_says_so_when_the_job_cannot_be_answered(monkeypatch):
    monkeypatch.setattr(platforms, "WINDOWS", True)

    class Job:
        def __init__(self, mark):
            pass

        def kill(self, seconds=10.0):
            raise OSError("the job cannot be opened")

    monkeypatch.setattr(owned, "Marked", Job)
    assert owned._JobKeeper(mark="atlas.run.x").end() == {"ended": 0, "gone": False, "spared": 0, "unknown": False}


def test_job_keeper_without_a_mark_refuses(monkeypatch):
    monkeypatch.setattr(platforms, "WINDOWS", True)
    with pytest.raises(owned.SandboxUnavailable, match="cannot follow a program that brings its own sandbox"):
        owned._JobKeeper()


def test_followed_refuses_on_windows(monkeypatch):
    monkeypatch.setattr(platforms, "WINDOWS", True)
    with pytest.raises(owned.SandboxUnavailable, match="cannot follow a program that brings its own sandbox"):
        owned.Followed(os.getpid(), "a start time")


# ------------------------------------------------------------------ the locks taken again by name

def test_take_again_takes_a_free_lock(tmp_path, monkeypatch):
    a, b = tmp_path / "a", tmp_path / "b"
    a.touch(), b.touch()
    monkeypatch.setattr(platforms, "WINDOWS", True)
    monkeypatch.setattr(runner, "time", _Clock())
    held = runner._take_again([str(a), str(b)])
    assert isinstance(held, list) and len(held) == 2
    for fh in held:
        fh.close()


def test_take_again_gives_none_for_a_lock_another_open_file_holds(tmp_path, monkeypatch):
    slot = tmp_path / "slot"
    slot.touch()
    holder = open(slot, "a+")
    platforms.lock(holder, blocking=False)                # taken with fcntl, before the Windows stand-in
    try:
        monkeypatch.setattr(platforms, "WINDOWS", True)
        monkeypatch.setattr(runner, "time", _Clock())     # the 10-second budget passes without real waiting
        assert runner._take_again([str(slot)]) is None
    finally:
        platforms.unlock(holder)
        holder.close()


# ------------------------------------------------------------------ real processes, Windows only

WINDOWS_ONLY = pytest.mark.skipif(sys.platform != "win32", reason="Windows")


@WINDOWS_ONLY
def test_real_started_of_an_ended_process():
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    assert owned.process_started(proc.pid) is None        # ended, though the number still answers while Popen holds it


@WINDOWS_ONLY
def test_real_end_process():
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        assert platforms.alive(proc.pid)
        assert platforms.end_process(proc.pid) is True    # it was told to end
        assert proc.wait(timeout=5) != 0
        assert not platforms.alive(proc.pid)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


@pytest.mark.parametrize("windows", [True, False])
def test_a_run_is_watched_by_the_process_that_starts_it(monkeypatch, windows):
    monkeypatch.setattr(owned.platforms, "WINDOWS", windows)
    before = {"A": "1"}
    assert owned.watched(before) == ({"A": "1", "ATLAS_WATCHER_PID": str(os.getpid())} if windows else {"A": "1"}) and before == {"A": "1"}


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_real_a_lock_is_found_again_by_the_path_of_its_open_file(tmp_path):
    path = tmp_path / "a folder" / "slot.lock"
    path.parent.mkdir()
    fh = os.fdopen(platforms.open_nofollow(path, os.O_RDWR | os.O_CREAT), "a+", encoding="utf-8")       # as coordination opens it: by number
    platforms.lock(fh, blocking=False)
    name = platforms.path_of(fh.fileno())
    assert os.path.samefile(name, path)
    fh.close()
    held = runner._take_again([name])
    assert held and len(held) == 1
    held[0].close()
