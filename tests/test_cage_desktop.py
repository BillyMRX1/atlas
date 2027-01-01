"""The rights of a container in a session that no person sees (SSH, a service). The first part runs everywhere; the second is the real thing and runs on Windows only."""
import json
import os
import subprocess
import sys

import pytest

from atlas_core import cage
from test_cage import MARK, WIN, spec

SID = "S-1-15-2-11111111-22222222-33333333-4444"
LONGER = SID + "5"                       # an sid of which SID is the beginning


def test_the_entry_goes_before_the_part_after_the_dacl():
    assert cage._with_entry("D:P(A;;GA;;;BA)", SID) == "D:P(A;;GA;;;BA)(A;;0x20123;;;" + SID + ")"
    assert cage._with_entry("D:P(A;;GA;;;BA)S:(ML;;NW;;;LW)", SID) == "D:P(A;;GA;;;BA)(A;;0x20123;;;" + SID + ")S:(ML;;NW;;;LW)"


def test_other_entries_stay():
    s = "D:P(A;;GA;;;BA)(A;;0x20123;;;" + SID + ")(A;;GR;;;" + LONGER + ")S:(ML;;NW;;;LW)"
    assert cage._without_entry(s, SID) == "D:P(A;;GA;;;BA)(A;;GR;;;" + LONGER + ")S:(ML;;NW;;;LW)"


def test_adding_twice_and_removing_takes_all():
    s = cage._with_entry(cage._with_entry("D:P(A;;GA;;;BA)", SID), SID)
    assert cage._without_entry(s, SID) == "D:P(A;;GA;;;BA)"


def test_an_sid_that_begins_another_is_not_confused():
    s = "D:P(A;;0x20123;;;" + SID + ")(A;;0x20123;;;" + LONGER + ")"
    assert cage._without_entry(s, SID) == "D:P(A;;0x20123;;;" + LONGER + ")"
    assert cage._without_entry(s, LONGER) == "D:P(A;;0x20123;;;" + SID + ")"


def test_an_empty_dacl_keeps_what_it_has():
    assert cage._with_entry("D:", SID) == "D:(A;;0x20123;;;" + SID + ")"
    assert cage._without_entry("D:(A;;0x20123;;;" + SID + ")", SID) == "D:"


def test_the_flags_of_the_station_stay():
    s = "D:AI(A;;GA;;;BA)(A;;0x20123;;;" + SID + ")"
    assert cage._without_entry(s, SID) == "D:AI(A;;GA;;;BA)"


class Session:
    """A session with a station (7) and a desktop (8); what is written goes into `put`."""
    def __init__(self, monkeypatch, visible=0, wait=0x80, broken=None, answers=1):
        from types import SimpleNamespace
        self.now, self.put = {7: "D:(A;;GA;;;BA)", 8: "D:(A;;GR;;;BA)"}, []
        say = self.put.append

        def flags(station, which, at, size, got):
            at._obj.dwFlags = visible
            return answers

        def write(u, api, k, handle, sddl):
            if handle == broken and SID in sddl:
                raise OSError(5, "set")
            self.now[handle] = sddl
            say((handle, sddl))
        monkeypatch.setattr(cage, "_user", lambda: SimpleNamespace(GetProcessWindowStation=lambda: 7, GetThreadDesktop=lambda t: 8, GetUserObjectInformationW=flags))
        monkeypatch.setattr(cage, "_station_read", lambda u, api, k, handle: self.now[handle])
        monkeypatch.setattr(cage, "_station_set", write)
        self.api = SimpleNamespace(kernel32=SimpleNamespace(GetCurrentThreadId=lambda: 3, CreateMutexW=lambda *a: 1, WaitForSingleObject=lambda *a: wait,
                                                            ReleaseMutex=lambda m: say("released"), CloseHandle=lambda m: say("closed")))
        monkeypatch.setattr(cage, "_api", lambda: self.api)
        monkeypatch.setattr(cage.ctypes, "get_last_error", lambda: 258, raising=False)


def test_what_a_killed_run_left_goes_and_nothing_else(monkeypatch):
    s = Session(monkeypatch)
    kept = "D:(A;;GA;;;BA)(A;;0x20123;;;" + LONGER + ")"
    s.now[7] = kept + "(A;;0x20123;;;" + SID + ")"
    cage._forget(s.api, [SID, "S-1-15-2-9-9"])
    assert s.put == [(7, kept), "released", "closed"]


def test_a_run_gets_its_few_rights_and_they_go_at_the_end_also_after_an_error(monkeypatch):
    s = Session(monkeypatch)
    before = dict(s.now)
    with pytest.raises(ValueError), cage.desktop(SID):
        assert s.now == {7: before[7] + "(A;;0x20123;;;" + SID + ")", 8: before[8] + "(A;;0x200c3;;;" + SID + ")"}
        raise ValueError
    assert s.now == before and s.put.count("released") == s.put.count("closed") == 2
    assert not int(cage._STATION, 16) & 0x204 and not int(cage._DESKTOP, 16) & 0x38      # no clipboard, no screen; no hooks, no journal


def test_at_the_desktop_of_a_person_nothing_is_changed(monkeypatch):
    s = Session(monkeypatch, visible=1)
    with cage.desktop(SID):
        pass
    assert s.put == []


def test_where_the_rights_cannot_be_given_the_run_is_refused_and_nothing_stays(monkeypatch):
    for how in ({"broken": 8}, {"wait": 0x102}, {"answers": 0}):
        s = Session(monkeypatch, **how)
        before = dict(s.now)
        with pytest.raises(cage.Refused), cage.desktop(SID):
            pytest.fail("the run started")
        assert s.now == before


HELPER = """
import ctypes, subprocess, sys
u = ctypes.WinDLL("user32", use_last_error=True)
u.GetProcessWindowStation.argtypes, u.GetProcessWindowStation.restype = [], ctypes.c_void_p
u.CreateWindowStationW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
u.CreateWindowStationW.restype = ctypes.c_void_p
u.GetUserObjectInformationW.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32)]
u.GetUserObjectInformationW.restype = ctypes.c_int
u.SetProcessWindowStation.argtypes, u.SetProcessWindowStation.restype = [ctypes.c_void_p], ctypes.c_int
old, new = u.GetProcessWindowStation(), u.CreateWindowStationW(None, 0, 0x37F, None)
def name(h):
    buf, got = (ctypes.c_wchar * 256)(), ctypes.c_uint32()
    return buf.value if u.GetUserObjectInformationW(h, 2, buf, ctypes.sizeof(buf), ctypes.byref(got)) else ""
if not new:
    sys.stderr.write("cannot make a new window station\\n"); sys.exit(70)
if name(new) == name(old):
    sys.stderr.write("the new station has the name of the old\\n"); sys.exit(70)
if not u.SetProcessWindowStation(new):
    sys.stderr.write("the process did not take the new station\\n"); sys.exit(70)
u.CreateDesktopW.argtypes = [ctypes.c_wchar_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
u.CreateDesktopW.restype, u.SetThreadDesktop.argtypes = ctypes.c_void_p, [ctypes.c_void_p]
if not u.SetThreadDesktop(u.CreateDesktopW("Default", None, None, 0, 0x10000000, None)):          # as in a session over SSH
    sys.stderr.write("the new station got no desktop\\n"); sys.exit(70)
f, cage_file, exe = sys.argv[1:]
r = subprocess.run([sys.executable, "-I", cage_file, f, "--", exe], capture_output=True, text=True)
sys.stdout.write(r.stdout)
sys.stderr.write(r.stderr)
sys.exit(r.returncode)
"""


@WIN
def test_a_program_that_needs_a_desktop_starts_in_a_session_without_one(tmp_path):
    """A new window station that no person sees: there the launcher lets the container in, and whoami, which loads user32.dll, ends well."""
    a = tmp_path / "a"
    f = a.parent / "spec.json"
    f.write_text(json.dumps(spec(a, mark=MARK)), encoding="utf-8")
    who = os.path.join(os.environ["SystemRoot"], "System32", "whoami.exe")
    env = {k: os.environ[k] for k in ("SystemRoot", "PATH", "ComSpec", "LOCALAPPDATA") if k in os.environ} | {"TEMP": str(a / "work"), "TMP": str(a / "work")}
    p = subprocess.run([sys.executable, "-I", "-c", HELPER, str(f), cage.__file__, who], capture_output=True, text=True, env=env, timeout=300)
    if p.returncode == 70:
        pytest.skip(p.stderr.strip())
    assert p.returncode == 0, (p.stdout, p.stderr)
    assert p.stdout.strip(), (p.stdout, p.stderr)


@WIN
def test_the_rights_are_given_and_taken_back_in_this_very_session():
    """The real calls. They once got a number where Windows wants a pointer, and nothing but a run over SSH could show it."""
    u, api = cage._user(), cage._api()
    places = [u.GetProcessWindowStation(), u.GetThreadDesktop(api.kernel32.GetCurrentThreadId())]

    def now():
        return [cage._station_read(u, api, api.kernel32, h) for h in places]
    one, before = "S-1-15-2-1-2-3-4-5-6-7", now()
    assert all(x.startswith("D:") and one not in x for x in before)
    with cage.desktop(one):
        assert [one in x for x in now()] == [bool(cage._places(u, api.kernel32))] * 2          # at the desktop of a person: no change
    after = now()
    if os.environ.get("SSH_CONNECTION"):
        assert cage._places(u, api.kernel32)                            # no person sees a session over SSH
    assert all(one not in x for x in after) and [x.count("(") for x in after] == [x.count("(") for x in before]
