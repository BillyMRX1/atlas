"""The Linux backend. The first part looks at the command line; the second runs it, where bubblewrap works."""
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from atlas_core import bubble
from atlas_core.fence import Fence
from atlas_core.owned import SandboxUnavailable

MARK = "atlas.run.0123456789abcdef0123456789abcdef"
SYSTEM = Path("/usr")


def real():
    if sys.platform != "linux" or not shutil.which("bwrap"):
        return False
    return subprocess.run(["bwrap", "--unshare-all", "--ro-bind", "/", "/", "true"], capture_output=True).returncode == 0


REAL = pytest.mark.skipif(not real(), reason="needs Linux with a working bubblewrap")


@pytest.fixture
def w(tmp_path, monkeypatch):
    monkeypatch.setattr(bubble, "program", lambda: "/usr/bin/bwrap")
    for d in ("project/sub", "project/closed", "project/ro", "job", "other"):
        (tmp_path / d).mkdir(parents=True)
    (tmp_path / "project/a.txt").write_text("a")
    (tmp_path / "project/closed/k").write_text("KEY")
    (tmp_path / "project/closed.txt").write_text("KEY2")
    (tmp_path / "other/secret.txt").write_text("OTHER")
    return tmp_path


def fence(w, **kw):
    base = dict(mark=MARK, cwd=w / "project", read=(w / "project",), write=(w / "job",))
    return Fence(**{**base, **kw})


def after(cmd, option):
    """All values that follow an option, with their position."""
    return [(i, cmd[i + 1:]) for i, x in enumerate(cmd[:cmd.index("--")]) if x == option]


def test_the_command_line_closes_everything(w):
    c = bubble.command(fence(w), ["/usr/bin/true", "x"])
    assert c[0] == "/usr/bin/bwrap" and c[-3:] == ["--", "/usr/bin/true", "x"]
    for o in ("--unshare-user", "--unshare-pid", "--unshare-net", "--unshare-ipc", "--unshare-uts", "--die-with-parent", "--new-session", "--disable-userns"):
        assert o in c, o
    assert "--share-net" not in c and "--cap-add" not in c and "--dev-bind" not in c
    assert after(c, "--hostname")[0][1][0] == MARK and after(c, "--chdir")[0][1][0] == str(w / "project")
    assert "--setenv" not in c          # a command line can be read by everybody, and the environment may hold a key
    whole = [v[:2] for o in ("--bind", "--ro-bind") for _, v in after(c, o)]
    assert not [x for x in whole if x[0] in ("/", "/home", "/root", "/tmp", "/run", "/var", "/etc", str(Path.home()))], whole


def test_order_inner_rules_come_after_outer_ones(w):
    c = bubble.command(fence(w, write=(w / "project", w / "job"), read=(), closed=(w / "project/closed",), read_only=(w / "project/ro",)), ["true"])
    at = {v[1] if o != "--tmpfs" else v[0]: i for o in ("--bind", "--ro-bind", "--tmpfs") for i, v in after(c, o)}
    assert at[str(w / "project")] < at[str(w / "project/closed")] and at[str(w / "project")] < at[str(w / "project/ro")]


def test_what_does_not_exist_is_refused_or_left_out(w):
    with pytest.raises(SandboxUnavailable):
        bubble.command(fence(w, write=(w / "nothing",)), ["true"])
    with pytest.raises(SandboxUnavailable):
        bubble.command(fence(w, read=(w / "nothing",)), ["true"])
    bubble.command(fence(w, closed=(w / "project/not-there",), read_only=(w / "project/nor-this",)), ["true"])      # nothing to close


def test_too_broad_folders_are_refused(w):
    for bad in (Path("/"), Path.home(), Path.home().parent):
        with pytest.raises(SandboxUnavailable):
            bubble.command(fence(w, read=(bad,)), ["true"])


def test_without_bubblewrap_nothing_starts(w, monkeypatch):
    monkeypatch.setattr(bubble, "program", lambda: None)
    with pytest.raises(SandboxUnavailable):
        bubble.command(fence(w), ["true"])


def test_with_a_model_port_the_relay_stands_on_both_sides(w):
    c = bubble.command(fence(w, model_port=18080), ["/usr/bin/true"])
    i = c.index("--")
    assert c[1:3] == ["-I", "-S"] and c[3].endswith("relay.py") and c[4:6] == ["outer", "18080"] and c[i + 1] == "/usr/bin/bwrap"
    rest = c[i + 1:]
    j = rest.index("--")
    inner = rest[j + 1:]
    assert inner[1:3] == ["-I", "-S"] and inner[4:6] == ["inner", "18080"] and inner[-2:] == ["--", "/usr/bin/true"]
    assert any("{relay}" in x for x in rest[:j]) and "--unshare-net" in rest[:j]


def run(w, code, *args, **kw):
    c = bubble.command(fence(w, **kw), ["/usr/bin/python3", "-I", "-c", code, *map(str, args)])
    return subprocess.run(c, capture_output=True, text=True, timeout=120)


TRY = """
import os, sys
for a in sys.argv[1:]:
    how, path = a[0], a[1:]
    try:
        if how == 'r': os.listdir(path) if os.path.isdir(path) else open(path).read()
        else: open(path, 'a').write('x')
        print('yes', end=' ')
    except OSError as e: print('no', end=' ')
"""


@REAL
def test_real_files(w):
    p = w / "project"
    usr, tmp = f"/usr/atlas-probe-{secrets.token_hex(16)}", f"/tmp/atlas-probe-{secrets.token_hex(16)}"
    r = run(w, TRY, f"r{p}/a.txt", f"w{p}/a.txt", f"w{w}/job/x", f"r{w}/other/secret.txt", f"r{Path.home()}", "r/etc/shadow", "r/etc/passwd", f"w{usr}", f"w{tmp}")
    assert r.stdout.split() == ["yes", "no", "yes", "no", "no", "no", "yes", "no", "yes"], r.stderr
    assert not Path(usr).exists() and not Path(tmp).exists()      # its /tmp is its own


@REAL
def test_real_closed_and_read_only_inside_a_writable_folder(w):
    p = w / "project"
    r = run(w, TRY, f"w{p}/a.txt", f"r{p}/closed/k", f"w{p}/closed/n", f"r{p}/closed.txt", f"w{p}/ro/n", f"r{p}/ro",
            read=(), write=(p, w / "job"), closed=(p / "closed", p / "closed.txt"), read_only=(p / "ro",))
    got = r.stdout.split()
    assert got[0] == "yes" and got[1] == "no" and got[4] == "no" and got[5] == "yes", r.stderr
    assert "KEY" not in run(w, "import sys; print(open(sys.argv[1]).read())", p / "closed.txt", read=(), write=(p, w / "job"), closed=(p / "closed.txt",)).stdout
    assert (p / "closed/k").read_text() == "KEY" and not (p / "closed/n").exists() and (p / "closed.txt").read_text() == "KEY2"


@REAL
def test_real_a_staged_copy_is_seen_at_the_place_of_the_project(w):
    (w / "copy").mkdir()
    (w / "copy/a.txt").write_text("copy")
    p = w / "project"
    r = run(w, "import sys; f = sys.argv[1]; print(open(f).read()); open(f, 'w').write('new')", p / "a.txt", read=(), shown_as={p: w / "copy"}, writable_views=frozenset({p}))
    assert r.stdout == "copy\n" and (w / "copy/a.txt").read_text() == "new" and (p / "a.txt").read_text() == "a", r.stderr
    r = run(w, TRY, f"w{p}/a.txt", read=(), shown_as={p: w / "copy"})
    assert r.stdout.split() == ["no"], r.stderr


@REAL
def test_real_no_network_no_processes_no_rights(w):
    s = socket.create_server(("127.0.0.1", 0))
    r = run(w, """
import json, os, socket, subprocess, sys
def can(f):
    try: f(); return True
    except OSError: return False
print(json.dumps({"local": can(lambda: socket.create_connection(("127.0.0.1", int(sys.argv[1])), 3)), "out": can(lambda: socket.create_connection(("1.1.1.1", 443), 3)),
 "pids": len([x for x in os.listdir("/proc") if x.isdigit()]), "user": os.getuid(),
 "caps": [x.split()[1] for x in open("/proc/self/status") if x.startswith("CapEff")], "nnp": [x.split()[1] for x in open("/proc/self/status") if x.startswith("NoNewPrivs")],
 "links": len(os.listdir("/sys/class/net")) if os.path.isdir("/sys/class/net") else 0, "own_loopback": can(lambda: socket.create_server(("127.0.0.1", 0)))}))""", s.getsockname()[1])
    d = json.loads(r.stdout)
    assert d["local"] is False and d["out"] is False and d["pids"] <= 3, d
    assert int(d["caps"][0], 16) == 0 and d["nnp"] == ["1"] and d["own_loopback"] is True and d["user"] == os.getuid()


@REAL
def test_real_the_model_port_and_no_other(w):
    def serve(s):
        while True:
            c, _ = s.accept()
            c.sendall(b"model")
            c.close()
    good, bad = (socket.create_server(("127.0.0.1", 0)) for _ in range(2))
    for s in (good, bad):
        threading.Thread(target=serve, args=(s,), daemon=True).start()
    a, b = good.getsockname()[1], bad.getsockname()[1]
    r = run(w, """
import socket, sys
for p in sys.argv[1:]:
    try: print(socket.create_connection(("127.0.0.1", int(p)), 5).recv(9).decode())
    except OSError: print("no")""", a, b, model_port=a)
    assert r.stdout.split() == ["model", "no"], r.stderr


@REAL
def test_real_exit_code_and_input(w):
    c = bubble.command(fence(w), ["/usr/bin/python3", "-c", "import sys; print(sys.stdin.read()); sys.exit(5)"])
    r = subprocess.run(c, capture_output=True, text=True, input="in", timeout=60)
    assert (r.returncode, r.stdout) == (5, "in\n")


def test_what_the_staged_copy_does_not_hold_needs_no_closing(w):
    """A mount point would appear as a new file in the copy and look like something the worker wrote."""
    (w / "copy").mkdir()
    p = w / "project"
    kw = dict(read=(), shown_as={p: w / "copy"}, writable_views=frozenset({p}), closed=(p / "closed", p / "closed.txt"), read_only=(p / "ro",))
    c = " ".join(bubble.command(fence(w, **kw), ["true"]))
    assert str(p / "closed") not in c
    (w / "copy/closed").mkdir()          # it is there after all: then it is closed
    assert f"--tmpfs {p / 'closed'}" in " ".join(bubble.command(fence(w, **kw), ["true"]))


@REAL
def test_real_no_trace_of_closed_files_in_the_copy(w):
    (w / "copy").mkdir()
    p = w / "project"
    r = run(w, TRY, f"r{p}/closed.txt", f"w{p}/x", read=(), shown_as={p: w / "copy"}, writable_views=frozenset({p}), closed=(p / "closed", p / "closed.txt"))
    assert r.stdout.split() == ["no", "yes"] and [x.name for x in (w / "copy").iterdir()] == ["x"], r.stderr
