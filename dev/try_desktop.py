"""Temporary: which rights let a container start an ordinary program in a session without a desktop. Runs on a throw-away machine of GitHub over SSH."""
import ctypes
import json
import os
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "core"))
sys.path.insert(0, str(Path(__file__).parents[1] / "tests"))
from atlas_core import cage  # noqa: E402

WAYS = {"as it is": {}, "owner only": {"desk": "D:P(A;;GA;;;OW)(A;;0x200c3;;;{s})S:(ML;;NW;;;LW)"}, "all rights on the desktop": {"desk": "D:P(A;;GA;;;{u})(A;;GA;;;{s})S:(ML;;NW;;;LW)"},
        "all apps": {"desk": "D:P(A;;GA;;;{u})(A;;0x200c3;;;AC)S:(ML;;NW;;;LW)", "sid": "AC"}, "more of the station": {"station": "0x2037f"},
        "all rights everywhere": {"desk": "D:P(A;;GA;;;WD)(A;;GA;;;AC)S:(ML;;NW;;;LW)", "station": "0xf037f", "sid": "AC"},
        "the desktop of the session": {"own": True}, "the desktop of the session, all apps": {"own": True, "sid": "AC"}}


def one(way, spec, program):
    w = WAYS[way]
    if "desk" in w:
        cage._desk = lambda u, s: w["desk"].format(u=u, s=s)
    entry, without = cage._with_entry, cage._without_entry
    cage._with_entry = lambda sddl, s: entry(sddl, w.get("sid", s)).replace("0x20123", w.get("station", "0x20123"))
    cage._without_entry = lambda sddl, s: without(sddl, {"AC": "AC"}.get(w.get("sid"), s))
    if w.get("own"):
        @contextmanager
        def seat(sid):
            u, api = cage._user(), cage._api()
            u.GetThreadDesktop.argtypes, u.GetThreadDesktop.restype = [ctypes.c_uint32], ctypes.c_void_p
            for h, rights in ((u.GetProcessWindowStation(), "0x20123"), (u.GetThreadDesktop(ctypes.windll.kernel32.GetCurrentThreadId()), "0x200c3")):
                cage._station_set(u, api, api.kernel32, h, entry(cage._station_read(u, api, api.kernel32, h), w.get("sid", sid)).replace("0x20123", rights))
            yield None
        cage.desktop = seat
    return cage.main([spec, "--", program])


if len(sys.argv) > 1:
    sys.exit(one(*sys.argv[1:]))
from test_cage import spec  # noqa: E402

u, api = cage._user(), cage._api()
u.GetThreadDesktop.argtypes, u.GetThreadDesktop.restype = [ctypes.c_uint32], ctypes.c_void_p
for what, h in (("station", u.GetProcessWindowStation()), ("desktop", u.GetThreadDesktop(ctypes.windll.kernel32.GetCurrentThreadId()))):
    try:
        print(what, cage._station_read(u, api, api.kernel32, h), flush=True)
    except OSError as e:
        print(what, "cannot be read:", e, flush=True)
subprocess.run(["whoami", "/all"])
for way in WAYS:
    area = Path(tempfile.mkdtemp()) / "a"
    f = area.parent / "spec.json"
    f.write_text(json.dumps(spec(area)), encoding="utf-8")
    r = subprocess.run([sys.executable, __file__, way, str(f), os.path.join(os.environ["SystemRoot"], "System32", "whoami.exe")], capture_output=True, text=True, timeout=120)
    print(f"{way:40} exit {r.returncode & 0xffffffff:#x} {(r.stdout + r.stderr).strip()[-300:]}", flush=True)
