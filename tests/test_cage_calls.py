"""The order of the Windows calls, tried on every system against a stand-in for Windows. It shows no protection: tests/test_cage.py does, on Windows."""
import contextlib
import ctypes
from types import SimpleNamespace

import pytest

from atlas_core import cage

SID = "S-1-15-2-1-2-3"


class Kernel:
    def __init__(self, **answers):
        self.calls, self.answers, self.open = [], answers, set()

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)

        def call(*a):
            self.calls.append(name)
            if name in self.answers:
                v = self.answers[name]
                return v(*a) if callable(v) else v
            if name == "InitializeProcThreadAttributeList":
                if a[0] is None:                     # by design: the size, and an error
                    a[3]._obj.value = 96
                    return 0
                assert ctypes.sizeof(a[0]) >= 96
            if name == "DuplicateHandle":
                assert a[6] == 2                     # without it the copy has no rights at all
                a[3]._obj.value = 100 + len(self.open)
                self.open.add(a[3]._obj.value)
            if name == "CreateProcessW":
                assert a[4] and a[5] == 0x80000 | 0x4 | 0x08000000 and a[8]._obj.cb == 112 and a[8]._obj.lpAttributeList
                a[9]._obj.hProcess, a[9]._obj.hThread = 501, 502
                self.open |= {501, 502}
            if name == "GetExitCodeProcess":
                a[1]._obj.value = 7
            if name == "CloseHandle":
                self.open.discard(getattr(a[0], "value", a[0]))
            return {"WaitForSingleObject": 0, "ResumeThread": 1}.get(name, 1)
        return call


@pytest.fixture
def world(tmp_path, monkeypatch):
    for d in ("a/work", "a/tools"):
        (tmp_path / d).mkdir(parents=True)
    spec = {"mark": "atlas.run.0123456789", "area": str(tmp_path / "a"), "cwd": str(tmp_path / "a/work"), "read": [str(tmp_path / "a/tools")], "write": [str(tmp_path / "a/work")],
            "model_port": None, "memory_mb": 64, "processes": 4}
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 5, raising=False)
    monkeypatch.setattr(cage.shutil, "which", lambda c, **k: c)
    monkeypatch.setattr(cage.time, "monotonic", iter(range(0, 100000, 3)).__next__)
    monkeypatch.setattr(cage.time, "sleep", lambda s: None)

    @contextlib.contextmanager
    def give(*v):
        yield v[0] if len(v) == 1 else v
    monkeypatch.setattr(cage, "container", lambda name: give(ctypes.c_void_p(1), SID))
    monkeypatch.setattr(cage, "job", lambda s: give(900))
    w = SimpleNamespace(spec=spec, granted=cage.granted)
    monkeypatch.setattr(cage, "granted", lambda *a: give(None))

    def go(**answers):
        w.k = Kernel(**answers)
        monkeypatch.setattr(cage, "_api", lambda: SimpleNamespace(kernel32=w.k, userenv=w.k, advapi32=w.k))
        return cage.run(spec, ["C:\\x.exe", "a b"])
    w.go = go
    return w


def test_a_command_goes_into_the_job_before_it_runs(world):
    assert world.go() == 7
    c = world.k.calls
    assert c.index("CreateProcessW") < c.index("AssignProcessToJobObject") < c.index("ResumeThread") < c.index("TerminateJobObject") and not world.k.open


@pytest.mark.parametrize("name, value", [("DuplicateHandle", 0), ("UpdateProcThreadAttribute", 0), ("CreateProcessW", 0), ("AssignProcessToJobObject", 0), ("InitializeProcThreadAttributeList", 0)])
def test_a_failed_step_never_lets_it_run(world, name, value):
    with pytest.raises(cage.Refused):
        world.go(**{name: value})
    assert "ResumeThread" not in world.k.calls and not world.k.open
    assert ("TerminateProcess" in world.k.calls) is (name == "AssignProcessToJobObject")


def test_a_command_that_cannot_go_on_is_no_endless_wait(world):
    with pytest.raises(cage.Refused):
        world.go(ResumeThread=0xFFFFFFFF, WaitForSingleObject=lambda *a: pytest.fail("waits for a command that never runs"))
    assert not world.k.open


def test_processes_that_do_not_end_are_told(world):
    def query(h, kind, info, *rest):
        info._obj.ActiveProcesses = 2
        return 1
    with pytest.raises(cage.Refused, match="end"):
        world.go(QueryInformationJobObject=query)


def test_the_rights(world, monkeypatch):
    seen = []
    monkeypatch.setenv("SystemRoot", "C:\\Windows")
    monkeypatch.setattr(cage.subprocess, "run", lambda cmd, **k: seen.append(cmd[1:]) or SimpleNamespace(returncode=0, stdout=b"", stderr=b""))
    with world.granted(SID, world.spec):
        pass
    assert seen[:2] == [[world.spec["read"][0], "/grant", f"*{SID}:(OI)(CI)(RX)", "/T", "/Q"], [world.spec["write"][0], "/grant", f"*{SID}:(OI)(CI)(M)", "/T", "/Q"]]


def test_the_shapes_of_the_calls(monkeypatch):
    class Dll:
        def __getattr__(self, name):
            setattr(self, name, SimpleNamespace())
            return getattr(self, name)
    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **k: Dll(), raising=False)
    monkeypatch.setattr(cage, "_API", None)
    k = cage._api().kernel32
    ctypes.POINTER(ctypes.c_size_t).from_param(ctypes.byref(ctypes.c_size_t()))
    k.InitializeProcThreadAttributeList.argtypes[3].from_param(ctypes.byref(ctypes.c_size_t()))
    assert k.CreateProcessW.argtypes[8].from_param(ctypes.byref(cage.StartupInfoEx())) and len(k.CreateProcessW.argtypes) == 10
