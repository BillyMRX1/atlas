"""ByJob against a stand-in for kernel32 on every system; the real named job runs on Windows only."""
import ctypes
import subprocess
import sys
import uuid

import pytest

from atlas_core import winjob


class Kernel:
    """A stand-in for kernel32: it records the calls, keeps the handles it opened, and answers as the test says."""

    def __init__(self, **answers):
        self.calls, self.answers, self.open = [], dict(answers), set()

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)

        def call(*a):
            self.calls.append(name)
            if name in self.answers:
                v = self.answers[name]
                return v(*a) if callable(v) else v
            if name == "OpenJobObjectW":
                self.open.add(900)
                return 900
            if name == "OpenProcess":
                self.open.add(a[2])
                return a[2]
            if name == "CloseHandle":
                self.open.discard(getattr(a[0], "value", a[0]))
                return 1
            if name == "QueryInformationJobObject":
                if a[1] == 3:
                    a[2]._obj.listed = a[2]._obj.assigned = 1
                    a[2]._obj.ids[0] = 4242
                else:
                    a[2]._obj.ActiveProcesses = 1
                return 1
            if name == "K32GetProcessMemoryInfo":
                a[1]._obj.WorkingSetSize = 2048 * 1024
                return 1
            return 1
        return call


@pytest.fixture
def world(monkeypatch):
    """A run with a stand-in kernel32; `last` is the number the next get_last_error gives."""
    def go(last=5, **answers):
        monkeypatch.setattr(ctypes, "get_last_error", lambda: last, raising=False)
        k = Kernel(**answers)
        monkeypatch.setattr(winjob, "_k", lambda: k)
        return k
    return go


def test_a_new_one_calls_nothing():
    assert winjob.ByJob("atlas.run.0123456789").mark == "atlas.run.0123456789"


def test_the_sizes():
    assert ctypes.sizeof(winjob.Accounting) == 48
    if ctypes.sizeof(ctypes.c_size_t) == 8:
        assert ctypes.sizeof(winjob.Memory) == 72


def test_a_run_with_no_job(world):
    k = world(last=2, OpenJobObjectW=lambda *a: 0)
    by = winjob.ByJob("atlas.run.0123456789")
    assert by.pids() == {}
    assert by.kill() == (0, True)
    assert k.calls == ["OpenJobObjectW", "OpenJobObjectW"] and not k.open


def test_another_failure_says_its_number(world):
    world(last=5, OpenJobObjectW=lambda *a: 0)
    with pytest.raises(OSError, match="winerror 5"):
        winjob.ByJob("atlas.run.0123456789").pids()


def test_the_memory_sum(world):
    k = world()
    by = winjob.ByJob("atlas.run.0123456789")
    assert by.pids() == {4242: 2048}
    assert by.rss_kb() == 2048
    assert by.has(4242) and not by.has(1)
    assert not k.open


def test_one_unreadable_process_counts_zero(world):
    world(K32GetProcessMemoryInfo=0)
    assert winjob.ByJob("atlas.run.0123456789").pids() == {4242: 0}


def test_one_process_that_cannot_be_opened_counts_zero(world):
    world(OpenProcess=0)
    assert winjob.ByJob("atlas.run.0123456789").pids() == {4242: 0}


def test_more_processes_than_fit_is_accepted(world):
    def too_many(h, kind, info, *rest):
        info._obj.assigned = 2
        info._obj.listed = 2
        info._obj.ids[0], info._obj.ids[1] = 11, 12
        return 0
    world(last=234, QueryInformationJobObject=too_many)
    assert winjob.ByJob("atlas.run.0123456789").pids() == {11: 2048, 12: 2048}


def test_kill_waits_until_the_number_is_zero(world, monkeypatch):
    seen = {"n": 2}

    def query(h, kind, info, *rest):
        info._obj.ActiveProcesses = seen["n"]
        return 1

    def terminate(h, code):
        seen["n"] = 0
        return 1

    k = world(QueryInformationJobObject=query, TerminateJobObject=terminate)
    monkeypatch.setattr(winjob.time, "monotonic", iter(range(0, 100000, 3)).__next__)
    monkeypatch.setattr(winjob.time, "sleep", lambda s: None)
    assert winjob.ByJob("atlas.run.0123456789").kill() == (2, True)
    assert k.calls.index("TerminateJobObject") > k.calls.index("QueryInformationJobObject")
    assert not k.open


def test_kill_gives_false_when_processes_stay(world, monkeypatch):
    def query(h, kind, info, *rest):
        info._obj.ActiveProcesses = 1
        return 1
    world(QueryInformationJobObject=query)
    monkeypatch.setattr(winjob.time, "monotonic", iter(range(0, 100000, 3)).__next__)
    monkeypatch.setattr(winjob.time, "sleep", lambda s: None)
    assert winjob.ByJob("atlas.run.0123456789").kill(1.0) == (1, False)


def test_a_failed_end_closes_the_job_handle(world):
    k = world(TerminateJobObject=0)
    with pytest.raises(OSError):
        winjob.ByJob("atlas.run.0123456789").kill()
    assert not k.open


def test_a_failed_count_closes_the_job_handle(world):
    k = world(QueryInformationJobObject=0)
    with pytest.raises(OSError):
        winjob.ByJob("atlas.run.0123456789").kill()
    assert not k.open


def test_a_broken_read_closes_every_handle(world):
    def boom(*a):
        raise RuntimeError("the read broke")
    k = world(K32GetProcessMemoryInfo=boom)
    with pytest.raises(RuntimeError):
        winjob.ByJob("atlas.run.0123456789").pids()
    assert not k.open


@pytest.mark.skipif(sys.platform != "win32", reason="Windows")
def test_real_named_job():
    name = "atlas.test." + uuid.uuid4().hex
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateJobObjectW.restype = ctypes.c_void_p
    k.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
    k.AssignProcessToJobObject.restype = ctypes.wintypes.BOOL
    k.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    k.CloseHandle.restype = ctypes.wintypes.BOOL
    k.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = k.CreateJobObjectW(None, name)
    assert handle
    inside = subprocess.Popen([sys._base_executable, "-c", "import time; time.sleep(60)"])
    outside = subprocess.Popen([sys._base_executable, "-c", "import time; time.sleep(60)"])
    try:
        assert k.AssignProcessToJobObject(handle, int(inside._handle))
        by = winjob.ByJob(name)
        pids = by.pids()
        assert pids.get(inside.pid, 0) > 0
        assert outside.pid not in pids
        assert by.kill() == (1, True)
        assert inside.wait(10) is not None
        assert outside.poll() is None
    finally:
        outside.kill()
        outside.wait()
        k.CloseHandle(handle)
