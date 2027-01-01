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
            return {"WaitForMultipleObjects": 0, "ResumeThread": 1}.get(name, 1)
        return call


@pytest.fixture
def world(tmp_path, monkeypatch):
    for d in ("a/work", "a/tools"):
        (tmp_path / d).mkdir(parents=True)
    spec = {"mark": "atlas.run.0123456789", "area": str(tmp_path / "a"), "cwd": str(tmp_path / "a/work"), "read": [str(tmp_path / "a/tools")], "write": [str(tmp_path / "a/work")],
            "model_port": None, "inside_port": None, "memory_mb": 64, "processes": 4, "data": [], "parent": None, "cpu_s": None}
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 5, raising=False)
    monkeypatch.setattr(cage, "_profiles", lambda: [])
    monkeypatch.setattr(cage.shutil, "which", lambda c, **k: c)
    monkeypatch.setattr(cage.time, "monotonic", iter(range(0, 100000, 3)).__next__)
    monkeypatch.setattr(cage.time, "sleep", lambda s: None)

    @contextlib.contextmanager
    def give(*v):
        yield v[0] if len(v) == 1 else v
    real_job = cage.job
    monkeypatch.setattr(cage, "container", lambda name: give(ctypes.c_void_p(1), SID))
    monkeypatch.setattr(cage, "job", lambda s: give(900))
    w = SimpleNamespace(spec=spec, granted=cage.granted, job=real_job)
    monkeypatch.setattr(cage, "granted", lambda *a: give(None))
    monkeypatch.setattr(cage, "desktop", lambda sid: give(None))          # tests/test_cage_desktop.py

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
        world.go(ResumeThread=0xFFFFFFFF, WaitForMultipleObjects=lambda *a: pytest.fail("waits for a command that never runs"))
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
    assert seen == [[world.spec["read"][0], "/grant", f"*{SID}:(OI)(CI)(RX)", "/Q"], [world.spec["write"][0], "/grant", f"*{SID}:(OI)(CI)(M)", "/Q"]]


def test_the_watcher_that_ends_ends_the_job(world):
    """The watcher dies while the run goes on: the job ends at once and the run gives 1."""
    assert world.go(WaitForMultipleObjects=lambda *a: 1) == 1
    c = world.k.calls
    assert "CreateProcessW" in c and "TerminateJobObject" in c and not world.k.open


def test_no_handle_for_the_watcher_starts_nothing(world):
    world.spec["parent"] = 4242
    with pytest.raises(cage.Refused, match="gone"):
        world.go(OpenProcess=0)
    assert world.k.calls == ["OpenProcess"]


def test_who_starts_the_run_watches_it_not_who_wrote_the_description(world, monkeypatch):
    world.spec["parent"] = 4242
    monkeypatch.setenv("ATLAS_WATCHER_PID", "5151")
    asked = []
    with pytest.raises(cage.Refused, match="gone"):
        world.go(OpenProcess=lambda *a: asked.append(a[2]) or 0)
    assert asked == [5151] and "ATLAS_WATCHER_PID" not in cage.os.environ          # and the program inside never sees it


def test_the_handle_of_the_watcher_is_closed(world):
    world.spec["parent"] = 4242

    def open_process(*a):
        assert a == (0x00100000, False, 4242)       # SYNCHRONIZE only
        return 777
    closed = []
    assert world.go(OpenProcess=open_process, CloseHandle=lambda h: closed.append(getattr(h, "value", h)) or 1) == 7
    assert closed.count(777) == 1


def test_the_rights_of_a_data_folder(world, monkeypatch):
    seen = []
    monkeypatch.setenv("SystemRoot", "C:\\Windows")
    monkeypatch.setattr(cage.subprocess, "run", lambda cmd, **k: seen.append(cmd[1:]) or SimpleNamespace(returncode=0, stdout=b"", stderr=b""))
    s = {**world.spec, "data": [world.spec["read"][0]]}
    with world.granted(SID, s):
        pass
    assert seen == [[s["read"][0], "/grant", f"*{SID}:(CI)(RX)", f"*{SID}:(OI)(IO)(R)", "/Q"],
                    [s["write"][0], "/grant", f"*{SID}:(OI)(CI)(M)", "/Q"]]


def test_the_rights_of_a_data_folder_that_is_written(world, monkeypatch):
    seen = []
    monkeypatch.setenv("SystemRoot", "C:\\Windows")
    monkeypatch.setattr(cage.subprocess, "run", lambda cmd, **k: seen.append(cmd[1:]) or SimpleNamespace(returncode=0, stdout=b"", stderr=b""))
    s = {**world.spec, "data": [world.spec["write"][0]]}
    with world.granted(SID, s):
        pass
    assert seen == [[s["read"][0], "/grant", f"*{SID}:(OI)(CI)(RX)", "/Q"],
                    [s["write"][0], "/grant", f"*{SID}:(CI)(M)", f"*{SID}:(OI)(IO)(R,W,D)", "/Q"]]


def test_a_folder_in_both_lists_gets_only_the_rights_of_write(world, monkeypatch):
    seen = []
    monkeypatch.setenv("SystemRoot", "C:\\Windows")
    monkeypatch.setattr(cage.subprocess, "run", lambda cmd, **k: seen.append(cmd[1:]) or SimpleNamespace(returncode=0, stdout=b"", stderr=b""))
    both = world.spec["read"][0]
    s = {**world.spec, "write": [both], "data": [both]}
    with world.granted(SID, s):
        pass
    assert seen == [[both, "/grant", f"*{SID}:(CI)(M)", f"*{SID}:(OI)(IO)(R,W,D)", "/Q"]]


def test_the_cpu_limit_reaches_the_job(world, monkeypatch):
    seen = []

    def set_info(h, cls, info, size):
        seen.append((cls, getattr(info._obj, "LimitFlags", None), getattr(info._obj, "PerProcessUserTimeLimit", None)))
        return 1
    k = Kernel(CreateJobObjectW=900, SetInformationJobObject=set_info)
    monkeypatch.setattr(cage, "_api", lambda: SimpleNamespace(kernel32=k, userenv=k, advapi32=k))
    with world.job({**world.spec, "cpu_s": 30}):
        pass
    assert seen[0] == (9, 0x2000 | 0x8 | 0x200 | 0x400 | 0x2, 30 * 10_000_000) and seen[1][0] == 4
    seen.clear()
    with world.job(world.spec):
        pass
    assert seen[0] == (9, 0x2000 | 0x8 | 0x200 | 0x400, 0)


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


def test_the_job_is_made_before_the_container(world, monkeypatch):
    order = []

    @contextlib.contextmanager
    def make_job(spec):
        order.append("job")
        yield 900

    @contextlib.contextmanager
    def make_container(name):
        order.append("container")
        yield ctypes.c_void_p(1), SID

    monkeypatch.setattr(cage, "job", make_job)
    monkeypatch.setattr(cage, "container", make_container)
    assert world.go() == 7
    assert order == ["job", "container"]


def test_the_sweep_leaves_the_living_and_removes_the_dead(world, monkeypatch):
    """A living run keeps its profile; a dead one loses it; a foreign name is never opened nor deleted."""
    live, dead = "atlas.run." + "a" * 32, "atlas.run." + "b" * 32
    monkeypatch.setattr(cage, "_profiles", lambda: [live, dead, "microsoft.windows.x", "atlas.run.short"])
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 2)
    opened, deleted = [], []

    def open_job(access, inherit, name):
        opened.append((access, name))
        return 900 if name == live else 0
    api = SimpleNamespace(kernel32=SimpleNamespace(OpenJobObjectW=open_job, CloseHandle=lambda h: None),
                          userenv=SimpleNamespace(DeleteAppContainerProfile=deleted.append, DeriveAppContainerSidFromAppContainerName=lambda name, sid: 0),
                          advapi32=SimpleNamespace(ConvertSidToStringSidW=lambda sid, text: setattr(text._obj, "value", ctypes.addressof(said)) or 1, FreeSid=lambda sid: None))
    said = ctypes.create_unicode_buffer(SID)
    api.kernel32.LocalFree = lambda p: None
    forgotten = []
    monkeypatch.setattr(cage, "_forget", lambda api, sids: forgotten.append(sids))
    cage._sweep(api)
    assert opened == [(0x4, live), (0x4, dead)] and deleted == [dead] and forgotten == [[SID]]


def test_tidy_is_the_sweep_of_the_next_run(monkeypatch):
    swept = []
    monkeypatch.setattr(cage, "_api", lambda: "api")
    monkeypatch.setattr(cage, "_sweep", swept.append)
    monkeypatch.setattr(cage, "os", SimpleNamespace(name="posix"))
    cage.tidy()
    assert swept == []
    monkeypatch.setattr(cage, "os", SimpleNamespace(name="nt"))
    cage.tidy()
    assert swept == ["api"]


def test_the_sweep_leaves_what_an_error_five_says(world):
    dead = "atlas.run." + "b" * 32
    monkeypatch = None                     # the world fixture has already made the last error 5
    cage._profiles_orig = cage._profiles   # keep the fixture's stand-in below
    cage._profiles = lambda: [dead]
    deleted = []
    api = SimpleNamespace(kernel32=SimpleNamespace(OpenJobObjectW=lambda *a: 0, CloseHandle=lambda h: None),
                          userenv=SimpleNamespace(DeleteAppContainerProfile=deleted.append), advapi32=SimpleNamespace())
    try:
        cage._sweep(api)
    finally:
        cage._profiles = cage._profiles_orig
    assert not deleted
