"""The empty desktop of the container in a session that has none. The first part runs everywhere; the second is the real thing and runs on Windows only."""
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


def test_what_a_killed_run_left_on_the_station_goes_and_nothing_else(monkeypatch):
    from types import SimpleNamespace
    kept = "D:(A;;GA;;;BA)(A;;0x20123;;;" + LONGER + ")"
    put = []
    k = SimpleNamespace(CreateMutexW=lambda *a: 1, WaitForSingleObject=lambda *a: 0x80, ReleaseMutex=lambda m: put.append("released"), CloseHandle=lambda m: put.append("closed"))
    monkeypatch.setattr(cage, "_user", lambda: SimpleNamespace(GetProcessWindowStation=lambda: 7))
    monkeypatch.setattr(cage, "_station_read", lambda *a: kept + "(A;;0x20123;;;" + SID + ")")
    monkeypatch.setattr(cage, "_station_set", lambda u, api, k, station, sddl: put.append(sddl))
    cage._forget(SimpleNamespace(kernel32=k), [SID, "S-1-15-2-9-9"])
    assert put == [kept, "released", "closed"]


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
f, cage_file, exe = sys.argv[1:]
r = subprocess.run([sys.executable, "-I", cage_file, f, "--", exe], capture_output=True, text=True)
sys.stdout.write(r.stdout)
sys.stderr.write(r.stderr)
sys.exit(r.returncode)
"""


@WIN
def test_a_program_that_needs_a_desktop_starts_in_a_session_without_one(tmp_path):
    """A new window station that no person sees: there the container gets the empty desktop of the launcher, and whoami, which loads user32.dll, ends well."""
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
def test_the_security_of_the_station_can_be_read():
    """The real call, read only. It once got a number where Windows wants a pointer, and nothing but a run over SSH could show it."""
    u, api = cage._user(), cage._api()
    assert cage._station_read(u, api, api.kernel32, u.GetProcessWindowStation()).startswith("D:")
