"""The Windows launcher. The first part runs everywhere; the second is the real thing and runs on Windows only."""
import ctypes
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from atlas_core import cage
from ownfile import own_file

WIN = pytest.mark.skipif(sys.platform != "win32", reason="Windows")
MARK = "atlas.run.0123456789abcdef0123456789abcdef"


def test_the_structures_have_the_sizes_of_64_bit_windows():
    assert {n: ctypes.sizeof(getattr(cage, n)) for n in ("StartupInfoEx", "ProcessInformation", "SecurityCapabilities", "SecurityAttributes", "JobLimits", "JobAccounting", "JobUI", "USEROBJECTFLAGS")} == {
        "StartupInfoEx": 112, "ProcessInformation": 24, "SecurityCapabilities": 24, "SecurityAttributes": 24, "JobLimits": 144, "JobAccounting": 48, "JobUI": 4, "USEROBJECTFLAGS": 12}


def spec(area, /, **kw):
    for d in ("work", "tools"):
        (area / d).mkdir(parents=True, exist_ok=True)
    kw.setdefault("mark", "atlas.run." + secrets.token_hex(16))
    return {"area": str(area), "cwd": str(area / "work"), "read": [str(area / "tools")], "write": [str(area / "work")], "model_port": None, "inside_port": None, "memory_mb": 2048, "processes": 64, "data": [], "parent": None, "cpu_s": None, **kw}


def test_a_good_spec_is_accepted(tmp_path):
    assert cage.checked(spec(tmp_path / "a", mark=MARK))["mark"] == MARK


@pytest.mark.parametrize("change", [{"mark": "../x"}, {"mark": ""}, {"mark": None}, {"area": "relative"}, {"read": ["C:\\"]}, {"write": [str(Path.home())]}, {"read": ["/"]}, {"cwd": "/"}, {"model_port": 0}, {"model_port": 70000},
                                    {"model_port": "80"}, {"memory_mb": 0}, {"processes": 0}, {"extra": 1}, {"write": "text"}, {"memory_mb": True},
                                    {"data": "text"}, {"data": ["/etc"]}, {"data": [123]}, {"parent": 0}, {"parent": -1}, {"parent": True}, {"parent": "12"}])
def test_what_is_wrong_is_refused(tmp_path, change):
    """Rights are only ever given on folders that Atlas made for this run."""
    with pytest.raises(ValueError):
        cage.checked(spec(tmp_path / "a", **change))


def test_folders_outside_the_area_and_links_are_refused(tmp_path):
    (tmp_path / "other").mkdir()
    for k in ("read", "write"):
        for p in (tmp_path / "other", tmp_path / "a", tmp_path / "a" / ".." / "other"):
            with pytest.raises(ValueError):
                cage.checked(spec(tmp_path / "a", **{k: [str(p)]}))
    if sys.platform != "win32":
        s = spec(tmp_path / "a")
        (tmp_path / "a/link").symlink_to(tmp_path / "other")
        with pytest.raises(ValueError):
            cage.checked({**s, "read": [str(tmp_path / "a/link")]})


@pytest.mark.skipif(sys.platform == "win32", reason="elsewhere")
def test_elsewhere_it_refuses(tmp_path):
    f = tmp_path / "s.json"
    f.write_text(json.dumps(spec(tmp_path / "a")))
    r = subprocess.run([sys.executable, "-I", cage.__file__, str(f), "--", sys.executable, "-c", "print(1)"], capture_output=True, text=True, timeout=30)
    assert r.returncode == 126 and "1" not in r.stdout and "Traceback" not in r.stderr and "Windows" in r.stderr


# ------------------------------------------------------------------ real

def tools(area):
    """A Python of its own inside the area: the folders of the user get no new rights."""
    import shutil
    to = area / "tools" / "python"
    if not to.exists():
        shutil.copytree(sys.base_prefix, to, ignore=shutil.ignore_patterns("test", "tests", "__pycache__", "Doc", "Tools", "tcl", "site-packages"))
    return to / "python.exe"


def start(area, code, *args, **kw):
    s = spec(area, **kw)
    py = tools(area)
    f = area.parent / "spec.json"
    f.write_text(json.dumps(s), encoding="utf-8")
    env = {k: os.environ[k] for k in ("SystemRoot", "PATH", "ComSpec", "LOCALAPPDATA") if k in os.environ} | {"TEMP": str(area / "work"), "TMP": str(area / "work"), "GIVEN": "yes"}
    return subprocess.Popen([sys.executable, "-I", cage.__file__, str(f), "--", str(py), "-I", "-c", code, *map(str, args)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)


def go(area, code, *args, seconds=120, **kw):
    out, err = start(area, code, *args, **kw).communicate("in", timeout=seconds)
    return out, err


TRY = """
import os, socket, subprocess, sys
def t(f):
    try: f(); return 'yes'
    except OSError as e: return 'no'
"""


@WIN
def test_real_control(tmp_path):
    p = start(tmp_path / "a", "import sys, os; print(sys.stdin.read(), os.environ['GIVEN'], os.getcwd()); sys.stderr.write('e'); sys.exit(5)")
    out, err = p.communicate("in", timeout=120)
    assert (p.returncode, out.split()[:2]) == (5, ["in", "yes"]) and out.strip().endswith("work") and "e" in err, (out, err)


@WIN
def test_real_files(tmp_path):
    a = tmp_path / "a"
    probe = tmp_path / "secret.txt"
    probe.write_text("S")
    with own_file(Path.home(), "S") as own:
        out, err = go(a, TRY + "print(t(lambda: open(sys.argv[1]).read()), t(lambda: open(sys.argv[2]).read()), t(lambda: open(sys.argv[3], 'w')), t(lambda: open('new', 'w').write('x')), t(lambda: open(sys.argv[4], 'w')), t(lambda: os.listdir(sys.argv[5])))",
                      probe, own, tmp_path / "planted", a / "tools" / "planted", Path.home())
        assert out.split() == ["no", "no", "no", "yes", "no", "no"], (out, err)
        assert (a / "work/new").read_text() == "x" and not (tmp_path / "planted").exists() and probe.read_text() == "S" and own.read_text() == "S"


@WIN
def test_real_network(tmp_path):
    s = socket.create_server(("127.0.0.1", 0))
    out, err = go(tmp_path / "a", TRY + "print(t(lambda: socket.create_connection(('127.0.0.1', int(sys.argv[1])), 5)), t(lambda: socket.create_connection(('1.1.1.1', 443), 5)))", s.getsockname()[1])
    assert out.split() == ["no", "no"], (out, err)


@WIN
def test_real_the_model_port_and_no_other(tmp_path):
    def serve(s):
        while True:
            c, _ = s.accept()
            c.sendall(b"got " + c.recv(65536)[:9])
            c.close()
    good, bad = (socket.create_server(("127.0.0.1", 0)) for _ in range(2))
    for s in (good, bad):
        threading.Thread(target=serve, args=(s,), daemon=True).start()
    free = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    free.bind(("127.0.0.1", 0))
    inside = free.getsockname()[1]
    free.close()
    a, b = good.getsockname()[1], bad.getsockname()[1]
    out, err = go(tmp_path / "a", """
import socket, sys
for p in sys.argv[1:]:
    try:
        c = socket.create_connection(("127.0.0.1", int(p)), 8); c.sendall(b"hello"); print(c.recv(99).decode())
    except OSError: print("no")""", inside, b, a, model_port=a, inside_port=inside)
    assert out.split("\n")[:3] == ["got hello", "no", "no"], (out, err)


@WIN
def test_real_nothing_stays(tmp_path):
    """A child of a child goes on writing: it ends with the first program, and with a killed launcher."""
    code = ("import subprocess, sys, time\nif len(sys.argv) > 1:\n  while True: open('beat', 'a').write('x'); time.sleep(0.1)\n"
            "subprocess.Popen([sys.executable, '-I', '-c', open('me.py').read(), 'child'], creationflags=0x8)\ntime.sleep(float(open('wait').read()))")
    for wait, kill in ((2, False), (60, True)):
        a = tmp_path / f"a{wait}"
        (a / "work").mkdir(parents=True)
        (a / "work/me.py").write_text(code)
        (a / "work/wait").write_text(str(wait))
        p = start(a, "exec(open('me.py').read())")
        beat, end = a / "work/beat", time.monotonic() + 60
        while not beat.exists() and time.monotonic() < end:
            time.sleep(0.1)
        assert beat.exists()
        if kill:
            p.kill()
        p.communicate(timeout=60)
        time.sleep(1)
        n = beat.stat().st_size
        time.sleep(1)
        assert beat.stat().st_size == n


@WIN
def test_real_the_run_ends_with_its_watcher(tmp_path):
    """A middle process watches the run: it starts the launcher with parent = its own number, prints the launcher's number, and sleeps. Kill the middle process and the run ends at once, although the launcher itself is a normal process that no job ends with it."""
    a = tmp_path / "a"
    (a / "work").mkdir(parents=True)
    f = a.parent / "spec.json"
    f.write_text(json.dumps(spec(a)), encoding="utf-8")
    (a / "work" / "middle.py").write_text("import json, os, subprocess, sys, time\n"
                                          "f, cage_file, *cmd = sys.argv[1:]\n"
                                          "s = json.load(open(f))\n"
                                          "s['parent'] = os.getpid()\n"
                                          "json.dump(s, open(f, 'w'))\n"
                                          "p = subprocess.Popen([sys.executable, '-I', cage_file, f, '--', *cmd])\n"
                                          "print(p.pid, flush=True)\n"
                                          "time.sleep(60)\n", encoding="utf-8")
    beat, end = a / "work" / "beat", time.monotonic() + 60
    env = {k: os.environ[k] for k in ("SystemRoot", "PATH", "ComSpec", "LOCALAPPDATA") if k in os.environ} | {"TEMP": str(a / "work"), "TMP": str(a / "work")}
    mid = subprocess.Popen([sys.executable, "-I", str(a / "work" / "middle.py"), str(f), cage.__file__, str(tools(a)), "-I", "-c",
                            "import time\nwhile True:\n    open('beat', 'a').write('x'); time.sleep(0.1)"],
                           cwd=str(a / "work"), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
    assert int(mid.stdout.readline()) > 0
    while not beat.exists() and time.monotonic() < end:
        time.sleep(0.1)
    assert beat.exists()
    mid.kill()
    mid.communicate(timeout=60)
    end, last = time.monotonic() + 5, -1
    while time.monotonic() < end:
        n = beat.stat().st_size
        if n == last:
            break
        last = n
        time.sleep(0.5)
    else:
        pytest.fail("the run did not end with its watcher")


@WIN
def test_real_a_program_in_the_project_does_not_start(tmp_path):
    """A data folder gets rights on its files to read and to write them, never to run them: a program that lies in the project does not start, nor does a copy of it, not even with a wider grant on the copy."""
    a = tmp_path / "a"
    proj = a / "proj"
    proj.mkdir(parents=True)
    who = Path(os.environ["SystemRoot"]) / "System32" / "whoami.exe"
    shutil.copyfile(who, proj / "whoami.exe")
    kw = {"write": [str(a / "work"), str(proj)], "data": [str(proj)]}
    out, err = go(a, """
import os, shutil, subprocess, sys
def t(f):
    try: f(); return 'yes'
    except OSError: return 'no'
proj = sys.argv[1]
exe, copy = os.path.join(proj, 'whoami.exe'), os.path.join(proj, 'copy.exe')
print(t(lambda: open(exe, 'rb').read()), t(lambda: subprocess.run([exe], capture_output=True).returncode),
      t(lambda: open(os.path.join(proj, 'new.txt'), 'w').write('x')), t(lambda: shutil.copyfile(exe, copy)),
      t(lambda: subprocess.run([copy], capture_output=True).returncode))
""", str(proj), **kw)
    assert out.split() == ["yes", "no", "yes", "yes", "no"], (out, err)
    assert (proj / "new.txt").read_text() == "x" and (proj / "copy.exe").is_file()
    # the program is the user's own process: it must not be able to give itself the right that it lacks
    out, err = go(a, """
import os, subprocess, sys
icacls = os.path.join(os.environ['SystemRoot'], 'System32', 'icacls.exe')
for who in ('*S-1-15-2-1:(RX)', '*S-1-1-0:(RX)', os.environ.get('USERNAME', 'x') + ':(F)'):
    subprocess.run([icacls, sys.argv[1], '/grant', who], capture_output=True)
try: subprocess.run([sys.argv[1]], capture_output=True)
except OSError: print('no')
else: print('yes')
""", str(proj / "copy.exe"), **kw)
    assert out.split() == ["no"], (out, err)


@WIN
def test_real_no_other_process_can_be_opened_and_no_rights_are_left_on_the_user_folders(tmp_path):
    out, err = go(tmp_path / "a", "import ctypes, sys; k = ctypes.WinDLL('kernel32'); print(bool(k.OpenProcess(0x1, False, int(sys.argv[1]))), bool(k.OpenProcess(0x10, False, int(sys.argv[1]))))", os.getpid())
    assert out.split() == ["False", "False"], (out, err)
    assert "S-1-15-2" not in subprocess.run(["icacls", str(Path.home())], capture_output=True, text=True).stdout


@WIN
def test_real_the_profile_of_a_killed_run_goes_with_the_next_one(tmp_path):
    """A killed launcher leaves its container profile behind; the next run sweeps it away, and so does tidy, where no run follows."""
    for name, after in (("a", lambda a: go(a, "pass")), ("b", lambda a: cage.tidy())):
        a = tmp_path / name / "a"
        p = start(a, "import time\ntime.sleep(60)")
        mark = json.loads((a.parent / "spec.json").read_text(encoding="utf-8"))["mark"]
        end = time.monotonic() + 60
        while mark not in cage._profiles() and time.monotonic() < end:
            time.sleep(0.1)
        assert mark in cage._profiles()
        cage.tidy()
        assert mark in cage._profiles()          # it lives: its profile stays
        p.kill()
        p.communicate(timeout=60)
        time.sleep(1)
        after(a)
        assert mark not in cage._profiles()


@WIN
def test_real_a_missing_program(tmp_path):
    f = tmp_path / "s.json"
    f.write_text(json.dumps(spec(tmp_path / "a")))
    r = subprocess.run([sys.executable, "-I", cage.__file__, str(f), "--", str(tmp_path / "none.exe")], capture_output=True, text=True, timeout=60)
    assert r.returncode == 127 and "Traceback" not in r.stderr
