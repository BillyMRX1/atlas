"""Ownership of a run's processes on Linux, with real bubblewrap sandboxes. Runs in the Linux machine only."""
import json
import os
import shutil
import signal
import subprocess
import sys
import time

import pytest

from atlas_core import owned, platforms

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux")
REAL = pytest.mark.skipif(not shutil.which("bwrap") or subprocess.run(["bwrap", "--unshare-all", "--ro-bind", "/", "/", "true"], capture_output=True).returncode != 0,
                          reason="needs a working bubblewrap")
# leaves its session twice, clears its environment, goes on writing
STAY = "import os,sys,time\nif os.fork()==0:\n os.setsid()\n if os.fork()==0:\n  os.execve('/bin/sh',['/bin/sh','-c','while :; do echo x >> \"$0\"; sleep 0.1; done',sys.argv[1]],{'PATH':'/usr/bin:/bin'})\n os._exit(0)\ntime.sleep(60)"


def boxed(mark, tmp, code=STAY):
    return subprocess.Popen(["bwrap", "--unshare-user", "--unshare-pid", "--unshare-uts", "--die-with-parent", "--hostname", mark, "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin",
                             "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64", "--proc", "/proc", "--dev", "/dev", "--bind", str(tmp), "/w", "--",
                             "/usr/bin/python3", "-c", code, "/w/beat"], start_new_session=True)


def until(f, seconds=20):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if v := f():
            return v
        time.sleep(0.05)
    raise AssertionError("did not happen in time")


def still(f):
    n = f.stat().st_size
    time.sleep(0.5)
    return f.stat().st_size == n


@REAL
def test_everything_in_the_sandbox_is_found_and_ended_and_nothing_else(tmp_path):
    (tmp_path / "a").mkdir(), (tmp_path / "b").mkdir()
    one, two = owned.new_mark("run"), owned.new_mark("verify")
    a, b = boxed(one, tmp_path / "a"), boxed(two, tmp_path / "b")
    until(lambda: (tmp_path / "a/beat").exists() and (tmp_path / "b/beat").exists())
    m = owned.Marked(one)
    found = m.pids()
    assert len(found) >= 3 and os.getpid() not in found and b.pid not in found and a.pid in found and all(isinstance(v, int) for v in found.values())
    assert 1000 < m.rss_kb() < 2_000_000 and m.has(a.pid) and not m.has(b.pid) and not m.has(os.getpid())
    n, gone = m.kill()
    assert gone and n >= 1 and a.wait(10) != 0 and still(tmp_path / "a/beat") and not owned.Marked(one).pids()
    assert not still(tmp_path / "b/beat") and b.poll() is None
    assert owned.Marked(two).kill()[1] and b.wait(10) != 0 and still(tmp_path / "b/beat")


def test_a_mark_in_another_programs_arguments_matches_nothing():
    mark = owned.new_mark("run")
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "--hostname", mark])
    try:
        time.sleep(0.3)
        assert owned.Marked(mark).pids() == {} and owned.Marked(mark).kill(2) == (0, True) and p.poll() is None
    finally:
        p.kill()
        p.wait()


def test_the_process_table_speaks_like_platforms():
    t = owned._table()
    parent, group, start = t[os.getpid()]
    assert (parent, group, start) == (os.getppid(), os.getpgid(0), platforms.started(os.getpid()))
    p = subprocess.Popen(["/bin/sh", "-c", "exit 0"])
    time.sleep(0.3)
    assert p.pid not in owned._table()          # ended, but not collected yet: no longer a running process
    p.wait()


@REAL
def test_the_keeper_ends_a_run_when_its_watcher_dies(tmp_path):
    mark = owned.new_mark("run")
    code = f"""
import subprocess, sys, time; sys.path.insert(0, {str(owned.Path(owned.__file__).parents[1])!r})
from atlas_core import owned
k = owned.Keeper(mark={mark!r}); p = subprocess.Popen(sys.argv[1:], start_new_session=True); k.watch(p.pid, owned.process_started(p.pid)); print(p.pid, flush=True); time.sleep(60)"""
    argv = [x.replace("--die-with-parent", "--unshare-ipc") for x in boxed_argv(mark, tmp_path)]          # so that only the keeper can end it
    w = subprocess.Popen([sys.executable, "-c", code, *argv], stdout=subprocess.PIPE, text=True)
    w.stdout.readline()
    until(lambda: (tmp_path / "beat").exists())
    w.send_signal(signal.SIGKILL)
    w.wait()
    until(lambda: not owned.Marked(mark).pids())
    assert still(tmp_path / "beat")


def boxed_argv(mark, tmp):
    p = boxed(mark + "x", tmp, "pass")
    p.wait()
    (tmp / "beat").unlink(missing_ok=True)
    return [mark if x == mark + "x" else STAY if x == "pass" else x for x in p.args]


@REAL
def test_the_keeper_ends_a_run_when_told(tmp_path):
    mark = owned.new_mark("run")
    k = owned.Keeper(mark=mark)
    p = boxed(mark, tmp_path)
    until(lambda: (tmp_path / "beat").exists())
    said = k.end()
    assert said["gone"] is True and said["ended"] >= 1 and p.wait(10) != 0 and still(tmp_path / "beat")
    k = owned.Keeper(mark=owned.new_mark("run"))
    k.dismiss()
    assert k.proc.returncode == 0


def test_an_unmarked_run_is_followed(tmp_path):
    beat = tmp_path / "beat"
    k = owned.Keeper(harness="/usr/bin/true")
    p = subprocess.Popen(["/bin/sh", "-c", f"setsid sh -c 'while :; do echo x >> {beat}; sleep 0.1; done' & sleep 3"], start_new_session=True)
    k.watch(p.pid, owned.process_started(p.pid))
    until(beat.exists)
    p.wait()
    said = k.end()
    assert said["gone"] is True and still(beat), json.dumps(said)


def test_a_later_run_with_the_same_namespace_number_is_not_touched():
    """The kernel gives the number of a namespace that has ended to the next one. A run must not end a stranger for that."""
    def start(mark):
        return subprocess.Popen(["bwrap", "--unshare-pid", "--ro-bind", "/", "/", "--proc", "/proc", "--unshare-uts", "--hostname", mark, "--", "sleep", "60"])

    def wait(m):
        end = time.monotonic() + 20
        while len(m.pids()) < 3 and time.monotonic() < end:
            time.sleep(0.05)
        assert len(m.pids()) >= 3
    first = owned.Marked(owned.new_mark("run"))
    p = start(first.mark)
    wait(first)
    p.kill()
    p.wait()
    end = time.monotonic() + 20
    while first.pids() and time.monotonic() < end:
        os.system("pkill -KILL -f 'hostname " + first.mark + "'")
        time.sleep(0.05)
    later = [owned.Marked(owned.new_mark("run")) for _ in range(6)]
    procs = [start(m.mark) for m in later]
    try:
        for m in later:
            wait(m)
        assert first.pids() == {} and first.kill() == (0, True) and all(q.poll() is None for q in procs)
    finally:
        for m in later:
            m.kill()
        for q in procs:
            q.wait()


def test_a_finished_run_leaves_no_open_files():
    before = len(os.listdir("/proc/self/fd"))
    for _ in range(3):
        m = owned.Marked(owned.new_mark("run"))
        q = subprocess.Popen(["bwrap", "--unshare-pid", "--ro-bind", "/", "/", "--unshare-uts", "--hostname", m.mark, "--", "sleep", "60"])
        end = time.monotonic() + 20
        while len(m.pids()) < 2 and time.monotonic() < end:
            time.sleep(0.05)
        assert m.kill()[1]
        q.wait()
        del m
    assert len(os.listdir("/proc/self/fd")) == before
