"""Coordination between Atlas homes: kernel locks across processes, holds, status.

Every test points ATLAS_COORDINATION_DIR at tmp_path (never the real home);
other processes are real children of sys.executable with PYTHONPATH at core/.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from atlas_core import coordination as coord

REPO_CORE = str(Path(__file__).resolve().parents[1] / "core")
TIMEOUT = 30

CHILD_ACQUIRE = (
    "import sys\n"
    "from atlas_core import coordination\n"
    "fh = coordination.acquire(sys.argv[1], slots=int(sys.argv[2]), owner=sys.argv[3])\n"
    "print('acquired' if fh is not None else 'busy')\n"
    "sys.exit(0 if fh is not None else 3)\n"
)
CHILD_HOLD = (
    "import os, sys, time\n"
    "from atlas_core import coordination\n"
    "fh = coordination.acquire(sys.argv[1], slots=int(sys.argv[2]), owner=sys.argv[3])\n"
    "if fh is None:\n"
    "    print('busy')\n"
    "    sys.exit(3)\n"
    "with open(sys.argv[4], 'w') as f:\n"
    "    f.write(str(os.getpid()))\n"
    "time.sleep(120)\n"
)
CHILD_INHERIT = (
    "import os, sys, time\n"
    "fh = os.fdopen(int(sys.argv[1]), 'a+')\n"
    "time.sleep(120)\n"
)


@pytest.fixture
def cdir(tmp_path, monkeypatch) -> Path:
    d = tmp_path / "coordination"
    monkeypatch.setenv("ATLAS_COORDINATION_DIR", str(d))
    return d


def _env(cdir: Path) -> dict:
    env = dict(os.environ)
    env["ATLAS_COORDINATION_DIR"] = str(cdir)
    env["PYTHONPATH"] = REPO_CORE
    return env


def _run_child(code: str, cdir: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-c", code, *args], env=_env(cdir),
                          capture_output=True, text=True, timeout=TIMEOUT)


def _spawn(code: str, cdir: Path, *args: str, **kw) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-c", code, *args], env=_env(cdir), **kw)


def _wait_ready(path: Path, proc: subprocess.Popen, timeout: float = 15.0) -> int:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            return int(path.read_text())
        if proc.poll() is not None:
            raise AssertionError(f"child exited early with {proc.returncode}")
        time.sleep(0.05)
    raise AssertionError("child never became ready")


def _stop(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.kill()
    try:
        proc.wait(timeout=TIMEOUT)
    except subprocess.TimeoutExpired:  # pragma: no cover - defensive
        proc.kill()


# --------------------------------------------------------------------- locks

def test_one_slot_excludes_a_second_process(cdir):
    fh = coord.acquire("gpu:server", slots=1)
    assert fh is not None
    r = _run_child(CHILD_ACQUIRE, cdir, "gpu:server", "1", "home-b")
    assert r.returncode == 3 and "busy" in r.stdout
    coord.release(fh)
    r = _run_child(CHILD_ACQUIRE, cdir, "gpu:server", "1", "home-b")
    assert r.returncode == 0 and "acquired" in r.stdout


def test_a_holding_process_blocks_the_parent(cdir, tmp_path):
    ready = tmp_path / "ready.pid"
    proc = _spawn(CHILD_HOLD, cdir, "gpu:server", "1", "home-a", str(ready))
    try:
        _wait_ready(ready, proc)
        assert coord.acquire("gpu:server", slots=1) is None
    finally:
        _stop(proc)
    assert coord.acquire("gpu:server", slots=1) is not None


def test_two_slots_allow_two_and_refuse_a_third(cdir):
    fh1 = coord.acquire("gpu", slots=2)
    fh2 = coord.acquire("gpu", slots=2)
    assert fh1 is not None and fh2 is not None
    assert coord.acquire("gpu", slots=2) is None
    coord.release(fh1)
    coord.release(fh2)
    assert coord.acquire("gpu", slots=2) is not None


def test_two_slots_across_processes_refuse_a_third(cdir, tmp_path):
    ready = tmp_path / "ready.pid"
    proc = _spawn(CHILD_HOLD, cdir, "gpu", "2", "home-a", str(ready))
    try:
        _wait_ready(ready, proc)
        fh = coord.acquire("gpu", slots=2)          # the second slot
        assert fh is not None
        r = _run_child(CHILD_ACQUIRE, cdir, "gpu", "2", "home-b")
        assert r.returncode == 3 and "busy" in r.stdout
    finally:
        _stop(proc)
        coord.release(fh)


def test_release_frees_the_slot(cdir):
    fh = coord.acquire("gpu", slots=1)
    assert fh is not None
    line = json.loads((cdir / "gpu.0.lock").read_text())
    assert line["resource"] == "gpu" and line["slot"] == 0 and line["pid"] == os.getpid()
    coord.release(fh)
    assert (cdir / "gpu.0.lock").exists()        # lock files are never deleted
    fh2 = coord.acquire("gpu", slots=1)
    assert fh2 is not None
    assert (cdir / "gpu.0.lock").read_text().strip()         # metadata is refreshed
    coord.release(fh2)
    coord.release(None)                               # None is accepted


def test_sigkill_frees_the_slot_without_cleanup(cdir, tmp_path):
    ready = tmp_path / "ready.pid"
    proc = _spawn(CHILD_HOLD, cdir, "gpu", "1", "home-a", str(ready))
    try:
        _wait_ready(ready, proc)
        proc.kill()
        proc.wait(timeout=TIMEOUT)
    finally:
        _stop(proc)
    lock = coord.directory() / "gpu.0.lock"
    assert lock.exists()                              # nobody cleaned up; the kernel did
    fh = coord.acquire("gpu", slots=1)
    assert fh is not None
    coord.release(fh)


def test_lock_survives_in_a_child_that_inherited_the_fd(cdir):
    fh = coord.acquire("gpu", slots=1)
    assert fh is not None
    proc = _spawn(CHILD_INHERIT, cdir, str(fh.fileno()), pass_fds=(fh.fileno(),))
    try:
        fh.close()                                    # parent drops its reference only
        time.sleep(0.3)                               # let the child inherit and stay alive
        assert coord.acquire("gpu", slots=1) is None  # child still holds the lock
    finally:
        _stop(proc)
    fh2 = coord.acquire("gpu", slots=1)
    assert fh2 is not None
    coord.release(fh2)


def test_two_owners_in_different_homes_exclude_each_other(cdir, tmp_path):
    ready = tmp_path / "ready.pid"
    a = _spawn(CHILD_HOLD, cdir, "model:llama", "1", "home-a", str(ready))
    try:
        _wait_ready(ready, a)
        b = _run_child(CHILD_ACQUIRE, cdir, "model:llama", "1", "home-b")
        assert b.returncode == 3 and "busy" in b.stdout
    finally:
        _stop(a)


# --------------------------------------------------------------------- holds

def test_hold_blocks_acquire_and_names_the_reason(cdir):
    rec = coord.hold("gpu", reason="benchmark run in progress", by="alice")
    assert rec["resource"] == "gpu" and rec["by"] == "alice"
    assert rec["until"] is None and rec["since"]
    assert (coord.directory() / "gpu.hold.json").exists()
    with pytest.raises(coord.Held) as excinfo:
        coord.acquire("gpu")
    assert "benchmark run in progress" in str(excinfo.value)
    assert excinfo.value.code == "held"
    assert excinfo.value.hold["resource"] == "gpu"
    assert coord.active_hold("gpu") is not None
    with pytest.raises(coord.CoordinationError) as excinfo2:
        coord.hold("gpu", reason="another hold")
    assert excinfo2.value.code == "held"
    assert coord.unhold("gpu") is True
    assert coord.unhold("gpu") is False
    assert coord.acquire("gpu") is not None


def test_expired_hold_is_ignored_and_removed(cdir):
    from atlas_core.fsutil import write_json
    end = datetime.now(timezone.utc) + timedelta(hours=1)
    coord.hold("gpu", reason="long benchmark", until=end)
    assert coord.active_hold("gpu") is not None
    hold_file = coord.directory() / "gpu.hold.json"
    write_json(hold_file, {"resource": "gpu", "reason": "long benchmark", "by": "owner",
                           "since": "2000-01-01T00:00:00+00:00",
                           "until": (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()})
    assert coord.active_hold("gpu") is None
    assert not hold_file.exists()
    fh = coord.acquire("gpu")
    assert fh is not None
    coord.release(fh)


def test_corrupt_hold_file_blocks_fail_closed(cdir):
    from atlas_core.fsutil import write_json
    coord.hold("gpu", reason="real benchmark")
    hold_file = coord.directory() / "gpu.hold.json"
    hold_file.write_text("this is { not json")
    hold = coord.active_hold("gpu")
    assert hold is not None and hold["reason"] == "unreadable hold file"
    with pytest.raises(coord.Held) as excinfo:
        coord.acquire("gpu")
    assert "unreadable hold file" in str(excinfo.value)
    write_json(hold_file, {"resource": "gpu", "reason": "fixed benchmark"})  # cleanup path
    assert coord.unhold("gpu") is True


@pytest.mark.parametrize("until", [
    datetime.now(),                                                  # naive
    datetime.now(timezone.utc) - timedelta(minutes=5),               # past
])
def test_naive_and_past_until_are_refused(cdir, until):
    with pytest.raises(coord.CoordinationError) as excinfo:
        coord.hold("gpu", reason="benchmark", until=until)
    assert excinfo.value.code == "invalid"
    assert coord.active_hold("gpu") is None


def test_short_reason_is_refused(cdir):
    with pytest.raises(coord.CoordinationError) as excinfo:
        coord.hold("gpu", reason="ab")
    assert excinfo.value.code == "invalid"


# --------------------------------------------------------------------- names and folder

@pytest.mark.parametrize("name", ["", "Bad", "GPU", "-gpu", ".gpu", "gpu server", "a/b", "x" * 82])
def test_invalid_names_are_refused(cdir, name):
    with pytest.raises(coord.CoordinationError) as excinfo:
        coord.acquire(name)
    assert excinfo.value.code == "invalid"
    with pytest.raises(coord.CoordinationError) as excinfo:
        coord.hold(name, reason="benchmark")
    assert excinfo.value.code == "invalid"
    with pytest.raises(coord.CoordinationError) as excinfo:
        coord.active_hold(name)
    assert excinfo.value.code == "invalid"


def test_colon_names_survive_in_status(cdir):
    fh = coord.acquire("model:llama", slots=1, label="chat", owner="home-a")
    assert fh is not None
    names = [e["resource"] for e in coord.status()]
    assert "model:llama" in names
    assert (coord.directory() / "model_llama.0.lock").exists()   # ':' became '_' on disk
    coord.release(fh)


def test_symlinked_coordination_folder_is_refused(tmp_path, monkeypatch):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    monkeypatch.setenv("ATLAS_COORDINATION_DIR", str(link))
    with pytest.raises(coord.CoordinationError):
        coord.directory()


def test_non_directory_coordination_folder_is_refused(tmp_path, monkeypatch):
    f = tmp_path / "plain-file"
    f.write_text("")
    monkeypatch.setenv("ATLAS_COORDINATION_DIR", str(f))
    with pytest.raises(coord.CoordinationError):
        coord.directory()


def test_default_folder_is_private_and_under_home(tmp_path, monkeypatch):
    monkeypatch.delenv("ATLAS_COORDINATION_DIR", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "fakehome"))
    d = coord.directory()
    assert d == tmp_path / "fakehome" / ".local" / "state" / "atlas" / "coordination"
    assert d.stat().st_mode & 0o777 == 0o700


# --------------------------------------------------------------------- status

def test_status_reports_holds_and_live_slots_but_not_leftovers(cdir, tmp_path):
    from atlas_core.fsutil import write_json
    coord.hold("bench", reason="measurement run")
    ready = tmp_path / "ready.pid"
    proc = _spawn(CHILD_HOLD, cdir, "gpu", "1", "home-a", str(ready))
    fh = None
    try:
        child_pid = _wait_ready(ready, proc)
        # leftover metadata in an unlocked lock file must not be reported
        write_json(coord.directory() / "leftover.0.lock",
                   {"resource": "leftover", "slot": 0, "pid": 999999,
                    "label": "dead", "owner": "home-x", "since": "2000-01-01T00:00:00+00:00"})
        entries = {e["resource"]: e for e in coord.status()}
        assert [e["resource"] for e in coord.status()] == sorted(entries)
        assert entries["bench"]["hold"]["reason"] == "measurement run"
        assert entries["bench"]["in_use"] == [] and entries["bench"]["slots_seen"] == 0
        assert entries["gpu"]["hold"] is None
        assert entries["gpu"]["slots_seen"] == 1
        assert len(entries["gpu"]["in_use"]) == 1
        live = entries["gpu"]["in_use"][0]
        assert live["slot"] == 0 and live["pid"] == child_pid
        assert live["owner"] == "home-a" and live["since"]
        assert entries["leftover"]["in_use"] == [] and entries["leftover"]["slots_seen"] == 1
    finally:
        _stop(proc)
        if fh is not None:
            coord.release(fh)
    assert coord.status() == [] or all(e["in_use"] == [] for e in coord.status())
