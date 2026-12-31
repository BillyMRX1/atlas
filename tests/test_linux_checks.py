"""Project checks and registered commands on Linux, in the real sandbox."""
import os
import socket
import subprocess
import sys
import tempfile
import textwrap
import time
from pathlib import Path

import pytest

from atlas_core import platforms, verify_loop, vsandbox

pytestmark = pytest.mark.skipif(sys.platform != "linux" or platforms.sandbox_refusal() is not None, reason="needs Linux with a working bubblewrap")
CAPS = vsandbox.load_capabilities(Path(__file__).resolve().parents[1] / "sandbox")


@pytest.fixture
def box(tmp_path, monkeypatch):
    own = Path(tempfile.mkdtemp(prefix="t", dir=vsandbox.RUN_TMP))          # other runs on this computer use the real one
    monkeypatch.setattr(vsandbox, "RUN_TMP", str(own))
    for d in ("project", "outside", "ev"):
        (tmp_path / d).mkdir()

    class Box:
        root, project, outside, ev = tmp_path, tmp_path / "project", tmp_path / "outside", tmp_path / "ev"

        def py(self, code, timeout=60, inside=None, **over):
            (self.project / "t.py").write_text(textwrap.dedent(code))
            c = vsandbox.capability(CAPS, "python")
            c.update(over)
            return vsandbox.run(["python3", "-B", "t.py"], cap=c, project_root=str(self.project), evidence_dir=self.ev, timeout=timeout, inside=inside)
    yield Box()
    vsandbox.remove_tree(own)


def denied(r):
    assert r.returncode not in (0, None) and r.stopped is None, (r.stdout, r.stderr)
    assert any(x in r.stderr for x in ("PermissionError", "Read-only file system", "FileNotFoundError", "Network is unreachable", "Connection refused")), r.stderr[-400:]


def test_control(box):
    r = box.py("""
        import os, pathlib, subprocess, tempfile, socket
        tempfile.NamedTemporaryFile().write(b'x'); pathlib.Path(os.environ['HOME'], 'f').write_text('1')
        assert subprocess.run(['/bin/echo', 'child'], capture_output=True).stdout == b'child\\n'
        s = socket.create_server(('127.0.0.1', 0)); socket.create_connection(s.getsockname())
        print('fine')""")
    assert r.returncode == 0 and r.stdout == "fine\n", r.stderr
    assert not list(Path(vsandbox.RUN_TMP).glob("av*-*"))


@pytest.mark.parametrize("where", ["outside/f", "project/f", "project/.git/config"])
def test_writes_denied(box, where):
    (box.root / where).parent.mkdir(parents=True, exist_ok=True)
    denied(box.py(f"open({str(box.root / where)!r}, 'w').write('x')"))
    assert not (box.root / where).exists()


def test_reads_denied(box):
    (box.outside / "private").write_text("synthetic")
    (box.project / "link").symlink_to(box.outside / "private")
    for p in (box.outside / "private", f"{box.project}/../outside/private", box.project / "link", "/etc/shadow", Path.home() / ".ssh"):
        denied(box.py(f"import os; p={str(p)!r}; print(os.listdir(p) if os.path.isdir(p) else open(p).read())"))
    # of the home only the way to a toolchain that lies in it is there, and nothing beside it
    cap = vsandbox.capability(CAPS, "python")
    way = {t.relative_to(Path.home()).parts[0] for t in vsandbox._roots([*cap["toolchains"], *cap["read"]]) if t.is_relative_to(Path.home())}
    r = box.py(f"import os; p={str(Path.home())!r}; print('names', *(os.listdir(p) if os.path.isdir(p) else ()))")
    assert r.returncode == 0 and set(r.stdout.split()[1:]) <= way and set(os.listdir(Path.home())) - way, r


def test_a_toolchain_in_the_home_works(box, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "me"))
    t = tmp_path / "me/.tools/x"
    t.mkdir(parents=True)
    (t / "lib").write_text("tool")
    (tmp_path / "me/private").write_text("synthetic")
    r = box.py(f"import os; print(open({str(t / 'lib')!r}).read(), os.listdir({str(tmp_path / 'me')!r}))", toolchains=[str(t)])
    assert r.stdout == "tool ['.tools']\n", r


def test_a_write_folder_that_cannot_be_copied_is_a_refusal(box):
    (box.project / "dist").mkdir()
    (box.project / "dist/locked").write_text("x")
    (box.project / "dist/locked").chmod(0)
    with pytest.raises(vsandbox.SandboxUnavailable, match="locked"):
        box.py("print(1)", project_writes=["dist", "new/folder"])
    assert not (box.project / "new").exists() and not list(Path(vsandbox.RUN_TMP).glob("av*-*"))


def test_no_network(box):
    s = socket.create_server(("127.0.0.1", 0))
    for at in (s.getsockname(), ("1.1.1.1", 443)):
        denied(box.py(f"import socket; socket.create_connection({at!r}, 3)"))


def test_write_folders_exist_only_where_declared(box):
    over = {"project_writes": ["dist", "deep/cache"]}
    r = box.py("import os; open('dist/ok', 'w').write('1'); os.makedirs('deep/cache/x'); open('deep/cache/x/y', 'w').write('2')", **over)
    assert r.returncode == 0 and (box.project / "dist/ok").read_text() == "1" and (box.project / "deep/cache/x/y").read_text() == "2", r.stderr
    denied(box.py("open('deep/other', 'w')", **over))
    r = box.py("import os; os.makedirs('dist/.git/hooks'); open('dist/.git/hooks/pre-commit', 'w').write('evil')", **over)
    assert not (box.project / "dist/.git").exists()


def test_an_unused_write_folder_leaves_nothing(box):
    assert box.py("print(1)", project_writes=["dist"]).returncode == 0 and not (box.project / "dist").exists()


def test_a_planted_link_is_refused(box):
    (box.project / "build").symlink_to(box.outside)
    (box.project / "deep").symlink_to(box.outside)
    for rel in ("build", "deep/x"):
        with pytest.raises(vsandbox.SandboxUnavailable):
            box.py("print(1)", project_writes=[rel])
    assert list(box.outside.iterdir()) == []


def test_closed_and_read_only_folders(box):
    for d in ("shut", "dist/ro"):
        (box.project / d).mkdir(parents=True)
        (box.project / d / "k").write_text("KEY")
    inside = {"closed": (box.project / "shut",), "read_only": (box.project / "dist/ro",)}
    denied(box.py("print(open('shut/k').read())", inside=inside))
    box.py("open('dist/ro/n', 'w')", inside=inside, project_writes=["dist"])
    assert not (box.project / "dist/ro/n").exists()


@pytest.mark.parametrize("over", [{"network": "loopback"}, {"network": "outbound"}, {"gpu": True}, {"list_folders": ["/tmp"]}, {"list_parents": True}, {"socket_prefixes": ["/private/tmp/abcd-"]}, {"shared_writes": ["/tmp/abc"]}, {"gui": True}])
def test_what_linux_cannot_keep_is_refused_and_named(box, over):
    with pytest.raises(vsandbox.SandboxUnavailable) as e:
        box.py("print(1)", **over)
    assert next(iter(over)).split("_")[0] in str(e.value)


def test_secret_files_in_a_toolchain_are_hidden(box, tmp_path):
    t = tmp_path / "tool"
    (t / "sub").mkdir(parents=True)
    for n in ("credentials.json", "sub/.npmrc", "sub/fine"):
        (t / n).write_text("TOP")
    r = box.py(f"""
        for n in ('credentials.json', 'sub/.npmrc', 'sub/fine'):
            try: print(open({str(t)!r} + '/' + n).read() or 'nothing')
            except PermissionError: print('nothing')""", toolchains=[str(t)])
    assert r.stdout == "nothing\nnothing\nTOP\n", (r.stdout, r.stderr)


def test_limits(box):
    assert box.py("import time; time.sleep(60)", timeout=3).stopped == "timeout"
    lim = vsandbox.capability(CAPS, "python")["limits"]
    assert box.py("x = bytearray(600 << 20)\nimport time; time.sleep(30)", limits={**lim, "memory_mb": 300}).stopped == "memory"
    assert box.py("while True: print('x' * 100000)", limits={**lim, "output_mb": 1}).stopped == "output"


def test_leftovers_are_ended(box):
    r = box.py(f"""
        import os, time
        if os.fork() == 0:
            os.setsid()
            while True: open({str(box.ev / 'beat')!r}, 'a').write('x'); time.sleep(0.05)
        time.sleep(0.5)""")
    assert r.returncode == 0
    n = (box.ev / "beat").stat().st_size
    time.sleep(0.5)
    assert (box.ev / "beat").stat().st_size == n


def test_copy_workspace(box):
    (box.project / "src").write_text("original")
    (box.project / ".git").mkdir()
    caps = {"w": {"executables": ["sh"], "workspace": "copy", "project_executables": True}}
    prof = {"sandbox": "w", "steps": [{"id": "s", "parser": "exit_code", "cwd": "{project}", "argv": ["sh", "-c", "echo changed > src && echo new > made && test ! -e .git"]}]}
    r = verify_loop.run_profile(prof, str(box.project), box.ev, capabilities=caps)
    assert r["status"] == "passed", r
    assert (box.project / "src").read_text() == "original" and not (box.project / "made").exists()


def test_a_real_pytest_run_of_a_project(box):
    if subprocess.run(["/usr/bin/python3", "-c", "import pytest"], capture_output=True).returncode:
        pytest.skip("blocked: the system's own Python has no pytest (apt install python3-pytest)")
    (box.project / "test_x.py").write_text("def test_a(): assert 1 + 1 == 2\ndef test_b(): assert False\n")
    code = "import subprocess, sys; sys.exit(subprocess.run(['/usr/bin/python3', '-m', 'pytest', '-q', '-p', 'no:cacheprovider', 'test_x.py']).returncode)"
    r = box.py(code)
    assert r.returncode == 1 and "1 failed, 1 passed" in r.stdout

