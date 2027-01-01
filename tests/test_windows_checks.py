"""tests/test_windows_checks.py — the Windows branches of vsandbox judged by the contract, on every
system, and the real runs, only on Windows with a working sandbox."""
import json
import os
import shutil
import sys
import tempfile
import textwrap
import time
from pathlib import Path

import pytest

from atlas_core import paths, platforms, vsandbox

CAPS = vsandbox.load_capabilities(Path(__file__).resolve().parents[1] / "sandbox")
MARK = "atlas.verify." + "0" * 32
WIN = pytest.mark.skipif(sys.platform != "win32" or platforms.sandbox_refusal() is not None,
                         reason="needs Windows with a working sandbox")


# ------------------------------------------------------------------ on every system

def test_cannot_names_every_refused_key():
    cap = vsandbox.capability(CAPS, "python")
    assert vsandbox._cannot(cap) is None
    for key in sorted(vsandbox.LINUX_REFUSES):
        with pytest.raises(vsandbox.SandboxUnavailable) as e:
            vsandbox._cannot({**cap, key: True})
        assert key in str(e.value)
    for net in ("loopback", "outbound"):
        with pytest.raises(vsandbox.SandboxUnavailable) as e:
            vsandbox._cannot({**cap, "network": net})
        assert "network" in str(e.value)


def test_secret_files(tmp_path):
    root = tmp_path / "tool"
    (root / "sub").mkdir(parents=True)
    for n in ("credentials.json", "sub/.npmrc", "sub/fine", "sub/id_rsa", "keep.txt"):
        (root / n).write_text("TOP")
    assert set(vsandbox._secret_files([root])) == {root / "credentials.json", root / "sub/.npmrc", root / "sub/id_rsa"}


def test_roots_which_and_up(tmp_path, monkeypatch):
    scripts = tmp_path / "venv" / "Scripts"
    direct = tmp_path / "uv" / "cpython"
    scripts.mkdir(parents=True)
    direct.mkdir(parents=True)
    (scripts / "python.exe").write_text("")
    (direct / "python.exe").write_text("")
    found = {"a": str(direct / "python.exe"), "b": str(scripts / "python.exe")}
    monkeypatch.setattr(vsandbox.shutil, "which", lambda name, **kw: found[name])
    monkeypatch.setattr(platforms, "WINDOWS", True)
    # a python.exe directly in its folder: one step less is taken, so up 2 reaches the folder itself
    assert vsandbox._roots([{"which": "a", "up": 2}]) == [paths.canonical(direct)]
    assert vsandbox._roots([{"which": "a", "up": 1}]) == [paths.canonical(direct / "python.exe")]
    # the adjustment needs N > 0: up 0 takes no step anywhere
    assert vsandbox._roots([{"which": "a", "up": 0}]) == [paths.canonical(direct / "python.exe")]
    # a folder named Scripts keeps its steps
    assert vsandbox._roots([{"which": "b", "up": 1}]) == [paths.canonical(scripts)]
    assert vsandbox._roots([{"which": "b", "up": 2}]) == [paths.canonical(tmp_path / "venv")]
    if sys.platform == "win32":
        return                              # the rest is about the other systems, whose calls do not exist here
    monkeypatch.setattr(platforms, "WINDOWS", False)          # every step is taken
    assert vsandbox._roots([{"which": "a", "up": 1}]) == [paths.canonical(direct)]
    assert vsandbox._roots([{"which": "b", "up": 2}]) == [paths.canonical(tmp_path / "venv")]
    monkeypatch.setattr(vsandbox.shutil, "which", lambda name, **kw: None)
    with pytest.raises(vsandbox.SandboxUnavailable):
        vsandbox._roots([{"which": "a", "up": 1}])


def test_environment_on_windows(tmp_path, monkeypatch):
    tool = tmp_path / "toolchain"
    (tool / "bin").mkdir(parents=True)
    cap = vsandbox.capability(CAPS, "python")
    cap["toolchains"] = [str(tool)]
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(platforms, "WINDOWS", True)
    monkeypatch.setenv("SystemRoot", str(tmp_path / "Windows"))
    monkeypatch.setenv("ComSpec", str(tmp_path / "Windows" / "System32" / "cmd.exe"))
    monkeypatch.delenv("PATHEXT", raising=False)
    env = vsandbox._environment(cap, scratch)
    parts = env["PATH"].split(os.pathsep)
    # the system part is SystemRoot\System32 and SystemRoot, with a backslash as the contract spells it
    assert parts == [str(tool / "bin"), str(tool), str(tmp_path / "Windows") + "\\System32", str(tmp_path / "Windows")]
    assert "/usr/bin" not in parts and "/bin" not in parts
    assert env["HOME"] == env["USERPROFILE"] == str(scratch / "home")
    assert env["TEMP"] == env["TMP"] == env["TMPDIR"] == str(scratch / "tmp")
    assert env["SystemRoot"] == str(tmp_path / "Windows") and "ComSpec" in env and "PATHEXT" not in env
    monkeypatch.setenv("PATHEXT", ".EXE;.PY")
    assert vsandbox._environment(cap, scratch)["PATHEXT"] == ".EXE;.PY"


def test_resolve_argv0_on_windows(tmp_path, monkeypatch):
    tool = tmp_path / "toolchain"
    tool.mkdir()
    cap = vsandbox.capability(CAPS, "python")
    cap["toolchains"] = [str(tool)]
    bindir = tmp_path / "bindir"
    bindir.mkdir()
    exe = bindir / "python.EXE"
    exe.write_text("")
    os.chmod(exe, 0o755)
    monkeypatch.setattr(platforms, "WINDOWS", True)
    env = {"PATH": str(bindir), "PATHEXT": ".EXE;.PY"}
    got = vsandbox._resolve_argv0(cap, "python.EXE", tmp_path, tmp_path / "proj", env)     # no .exe, no case
    assert Path(got).parent == bindir and Path(got).name.lower() == "python.exe"
    with pytest.raises(vsandbox.SandboxUnavailable, match="not an executable"):
        vsandbox._resolve_argv0(cap, "/usr/bin/python", tmp_path, tmp_path / "proj", env)   # /usr is no root there
    proj = tmp_path / "proj"
    proj.mkdir()
    said = vsandbox._resolve_argv0(cap, "sub\\run.EXE", proj, proj, env)                    # "\\" counts like "/"
    assert said == str(Path(os.path.normpath(str(proj / "sub\\run.EXE"))))


def _staged(tmp_path, name, **over):
    base = tmp_path / name
    tool, project = base / "toolchain", base / "project"
    evidence, area = base / "evidence", base / "area"
    for d in (tool, project, evidence, area):
        d.mkdir(parents=True)
    (tool / "credentials.json").write_text("x")
    (project / "t.py").write_text("print(1)")
    (project / "shut").mkdir()
    (project / "shut" / "k").write_text("KEY")
    (evidence / "note").write_text("n")
    cap = vsandbox.capability(CAPS, "python")
    cap.update(toolchains=[str(tool)], project_executables=False, **over)
    return cap, project, evidence, area


def test_area_stages_project_evidence_and_write_folders(tmp_path):
    cap, project, evidence, area = _staged(tmp_path, "one", project_writes=["dist", "deep/cache"])
    inside = {"closed": (project / "shut",)}
    fence, scratch, pairs = vsandbox._area(cap, project, project, evidence, MARK, inside, area)
    assert scratch == area / "s" and (scratch / "home").is_dir() and (scratch / "tmp").is_dir()
    assert (area / "p" / "t.py").is_file() and not (area / "p" / "shut").exists()
    assert (area / "e" / "note").is_file() and (area / "p.json").is_file() and (area / "e.json").is_file()
    assert (area / "p" / "dist").is_dir() and (area / "p" / "deep" / "cache").is_dir()
    assert not (project / "dist").exists() and not (project / "deep").exists()
    assert fence.mark == MARK and fence.cwd == project and fence.write == (scratch,)
    assert fence.read == (paths.canonical(tmp_path / "one" / "toolchain"),)
    assert fence.shown_as == {project: area / "p", evidence: area / "e", project / "dist": area / "p" / "dist",
                              project / "deep" / "cache": area / "p" / "deep" / "cache"}
    assert fence.writable_views == frozenset({evidence, project / "dist", project / "deep" / "cache"})
    assert paths.canonical(project / "shut") in [paths.canonical(c) for c in fence.closed]
    assert any(str(c).endswith("credentials.json") for c in fence.closed)
    assert fence.programs == (paths.canonical(tmp_path / "one" / "toolchain"), scratch)
    assert pairs == [(area / "e.json", None), (area / "p.json", ["dist", "deep/cache"])]


def test_area_pairs_and_writable_views_follow_the_workspace(tmp_path):
    cap, project, evidence, area = _staged(tmp_path, "two", project_writes=[])
    cap["workspace"] = "copy"
    fence, _scratch, pairs = vsandbox._area(cap, project, project, evidence, MARK, None, area)
    assert pairs == [(area / "e.json", None)]            # what is written in the copy is thrown away
    assert project in fence.writable_views
    area2 = area.parent / "area2"          # the area is an empty private folder: a second call needs its own
    area2.mkdir()
    cap["workspace"] = "project"
    fence2, _s2, pairs2 = vsandbox._area(cap, project, project, evidence, MARK, None, area2)
    assert pairs2 == [(area2 / "e.json", None)] and project not in fence2.writable_views


def test_largest_never_follows_a_link(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    (a / "small").write_bytes(b"x" * 10)
    (a / "sub").mkdir()
    (a / "sub" / "big").write_bytes(b"y" * 100)
    (tmp_path / "outside").write_bytes(b"z" * 1000)
    try:
        platforms.make_link(b / "link", str(tmp_path / "outside"))
    except OSError as e:                     # an ordinary Windows user may make a link to a folder, not to a file
        assert getattr(e, "winerror", None) == 1314, e
    (tmp_path / "far").mkdir()
    (tmp_path / "far" / "huge").write_bytes(b"z" * 1000)
    platforms.make_link(b / "folder", str(tmp_path / "far"))
    (tmp_path / "target").mkdir()
    platforms.make_link(a / "dlink", str(tmp_path / "target"))
    assert vsandbox._largest(a, b) == 100
    assert vsandbox._largest(tmp_path / "target") == 0


# ------------------------------------------------------------------ Windows only

@pytest.fixture
def box(tmp_path, monkeypatch):
    own = Path(tempfile.mkdtemp(prefix="t", dir=vsandbox.RUN_TMP))
    monkeypatch.setattr(vsandbox, "RUN_TMP", str(own))
    for d in ("project", "outside", "ev"):
        (tmp_path / d).mkdir()

    class Box:
        root, project, outside, ev = tmp_path, tmp_path / "project", tmp_path / "outside", tmp_path / "ev"

        def py(self, code, timeout=60, inside=None, env=None, **over):
            (self.project / "t.py").write_text(textwrap.dedent(code))
            cap = vsandbox.capability(CAPS, "python")
            cap["toolchains"] = [str(sys.base_prefix)]
            cap.update(over)
            if env:
                cap["env"].update(env)
            return vsandbox.run(["python", "-B", "t.py"], cap=cap, project_root=str(self.project),
                                evidence_dir=self.ev, timeout=timeout, inside=inside)
    yield Box()
    vsandbox.remove_tree(own)


def denied(r):
    assert r.returncode not in (0, None) and r.stopped is None, (r.stdout, r.stderr)
    assert any(x in r.stderr for x in ("PermissionError", "FileNotFoundError")), r.stderr[-400:]


@WIN
def test_real_control(box):
    r = box.py("""
        import os, pathlib, subprocess, sys, tempfile
        tempfile.NamedTemporaryFile().write(b'x')
        pathlib.Path(os.environ['HOME'], 'f').write_text('1')
        assert subprocess.run([sys.executable, '-c', 'print(2)'], capture_output=True).stdout == b'2' + os.linesep.encode()
        assert subprocess.run([sys.executable, '-c', 'import sys; print(sys.stdin.read())'], stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdout=subprocess.PIPE).stdout.strip() == b''
        with open(os.devnull, 'w') as f: f.write('gone')
        print('fine')""")
    assert r.returncode == 0 and r.stdout.split() == ["fine"], r.stderr
    assert not list(Path(vsandbox.RUN_TMP).glob("av*-*"))


@WIN
def test_real_writes_denied(box):
    for where in (box.outside / "f", box.project / "f"):
        where.parent.mkdir(parents=True, exist_ok=True)
        denied(box.py(f"open({str(where)!r}, 'w').write('x')"))
        assert not where.exists()


@WIN
def test_real_reads_denied(box):
    (box.outside / "private").write_text("synthetic")
    for p in (box.outside / "private", box.project.parent / "outside" / "private", box.project):
        denied(box.py(f"import os; p={str(p)!r}; print(os.listdir(p) if os.path.isdir(p) else open(p).read())"))


@WIN
def test_real_no_network(box):
    import socket
    s = socket.create_server(("127.0.0.1", 0))
    s.settimeout(0.2)
    try:
        socket.create_connection(s.getsockname(), 3).close()                  # the control: from outside it answers
        s.accept()[0].close()
        for where in (s.getsockname(), ("1.1.1.1", 443)):
            r = box.py(f"import socket; socket.create_connection({where!r}, 3); print('through')")
            assert r.returncode == 1 and "through" not in r.stdout and any(x in r.stderr for x in ("TimeoutError", "PermissionError")), r
        with pytest.raises(TimeoutError):                                     # Windows drops it silently; nobody arrived
            s.accept()
    finally:
        s.close()


@WIN
def test_real_project_programs(box):
    (box.project / "child.py").write_text("print('child ran')")
    r = box.py("""
        import subprocess, sys
        r = subprocess.run([sys.executable, '-B', 'child.py'], capture_output=True, text=True)
        print(r.returncode, r.stdout.strip())""")
    assert r.returncode == 0 and r.stdout.split() == ["0", "child", "ran"], r.stderr


@WIN
def test_real_limits(box):
    assert box.py("import time; time.sleep(60)", timeout=3).stopped == "timeout"
    lim = vsandbox.capability(CAPS, "python")["limits"]
    big = "x = bytearray(600 << 20)\nfor i in range(0, len(x), 4096): x[i] = 1\nprint('had it')"
    r = box.py(big, limits={**lim, "memory_mb": 300})          # Windows refuses the memory; the program sees that and ends
    assert r.returncode != 0 and "had it" not in r.stdout and "MemoryError" in r.stderr, r
    assert "had it" in box.py(big, limits={**lim, "memory_mb": 2048}).stdout
    assert box.py("while True: print('x' * 100000)", limits={**lim, "output_mb": 1}).stopped == "output"
    assert box.py("import os; open(os.path.join(os.environ['HOME'], 'big'), 'wb').write(b'0' * (3 << 20))\nimport time; time.sleep(60)",
                  limits={**lim, "file_mb": 1}).stopped == "output"


@WIN
def test_real_leftovers_are_ended(box):
    r = box.py("""
        import os, subprocess, sys, time
        child = 'import os,time\\nwhile True:\\n    open(os.path.join(os.environ["BEAT_DIR"], "beat"), "a").write("x")\\n    time.sleep(0.05)'
        subprocess.Popen([sys.executable, '-c', child])
        time.sleep(1.0)""", env={"BEAT_DIR": str(box.ev)})
    assert r.returncode == 0, r.stderr
    beat = box.ev / "beat"
    assert beat.stat().st_size > 0
    n = beat.stat().st_size
    time.sleep(0.5)
    assert beat.stat().st_size == n


@WIN
def test_real_write_folders_exist_only_where_declared(box):
    over = {"project_writes": ["dist", "deep/cache"]}
    r = box.py("import os; open('dist/ok', 'w').write('1'); os.makedirs('deep/cache/x'); open('deep/cache/x/y', 'w').write('2')", **over)
    assert r.returncode == 0 and (box.project / "dist/ok").read_text() == "1" and (box.project / "deep/cache/x/y").read_text() == "2", r.stderr
    denied(box.py("open('deep/other', 'w')", **over))
    box.py("import os; os.makedirs('dist/.git/hooks'); open('dist/.git/hooks/pre-commit', 'w').write('evil')", **over)
    assert not (box.project / "dist/.git").exists()


@WIN
def test_real_closed_folders(box):
    for d in ("shut", "dist/ro"):
        (box.project / d).mkdir(parents=True)
        (box.project / d / "k").write_text("KEY")
    inside = {"closed": (box.project / "shut",), "read_only": (box.project / "dist/ro",)}
    denied(box.py("print(open('shut/k').read())", inside=inside))
    box.py("open('dist/ro/n', 'w')", inside=inside, project_writes=["dist"])
    assert not (box.project / "dist" / "ro" / "n").exists()


@WIN
def test_real_copy_workspace(box):
    (box.project / "src").write_text("original")
    (box.project / ".git").mkdir()
    cap = vsandbox.capability(CAPS, "python")
    cap["toolchains"] = [str(sys.base_prefix)]
    cap["workspace"] = "copy"
    (box.project / "t.py").write_text(
        "import pathlib; pathlib.Path('src').write_text('changed'); pathlib.Path('made').write_text('x'); "
        "assert not pathlib.Path('.git').exists()")
    r = vsandbox.run(["python", "-B", "t.py"], cap=cap, project_root=str(box.project), evidence_dir=box.ev, timeout=60)
    assert r.returncode == 0, r.stderr
    assert (box.project / "src").read_text() == "original" and not (box.project / "made").exists()


@WIN
def test_real_a_pytest_run_of_a_project(box):
    (box.project / "test_x.py").write_text("def test_a(): assert 1 + 1 == 2\ndef test_b(): assert False\n")
    site = Path(sys.prefix) / "Lib" / "site-packages"
    if not site.is_dir():
        site = Path(sys.prefix) / "lib" / f"python{sys.version_info[0]}.{sys.version_info[1]}" / "site-packages"
    code = ("import subprocess, sys; sys.exit(subprocess.run([sys.executable, '-m', 'pytest', '-q', '-p', "
            "'no:cacheprovider', 'test_x.py']).returncode)")
    r = box.py(code, toolchains=[str(sys.base_prefix), str(site)], env={"PYTHONPATH": str(site)})
    assert r.returncode == 1 and "1 failed, 1 passed" in r.stdout, r.stdout + r.stderr


@WIN
def test_real_node_in_a_check_answers_at_once(box):
    """Node asks for its pipes by a name that a container may not use, and asked again for ever. Atlas gives it files instead; only a
    channel between two programs is refused, and at once."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("needs node")
    (box.project / "t.cjs").write_text(
        "const cp = require('child_process'), cmd = process.env.ComSpec; const out = [];"
        "out.push(String(cp.spawnSync(cmd, ['/d', '/c', 'echo one']).stdout).trim());"
        "out.push(String(cp.execFileSync(cmd, ['/d', '/c', 'echo two'])).trim());"
        "try { cp.fork('t.cjs'); out.push('open'); } catch (e) { out.push(e.code); }"
        "out.push(cp.spawnSync(cmd, ['/d', '/c', 'exit 3'], {stdio: 'inherit'}).status);"
        "out.push(require('fs').realpathSync('t.cjs').endsWith('t.cjs'));"
        "const c = cp.spawn(cmd, ['/d', '/c', 'echo three']); let said = ''; c.stdout.on('data', d => said += d);"
        "c.on('close', code => { out.push(said.trim(), code); console.log(JSON.stringify(out)); });")
    cap = vsandbox.capability(CAPS, "python")
    cap["executables"] = [*cap["executables"], "node"]
    cap["toolchains"] = [str(Path(node).resolve().parent)]
    r = vsandbox.run(["node", "--preserve-symlinks", "--preserve-symlinks-main", "t.cjs"], cap=cap, project_root=str(box.project), evidence_dir=box.ev, timeout=60)
    assert r.returncode == 0 and json.loads(r.stdout.strip().splitlines()[-1]) == ["one", "two", "EACCES", 3, True, "three", 0], r.stdout + r.stderr


def test_secret_files_in_any_letter_case_on_windows(tmp_path, monkeypatch):
    (tmp_path / "ID_RSA").write_text("x")
    monkeypatch.setattr(platforms, "WINDOWS", True)
    assert vsandbox._secret_files([tmp_path]) == [tmp_path / "ID_RSA"]


def test_a_file_of_atlas_beside_the_evidence_and_what_is_read_from_it(tmp_path):
    """On every system: a link under the name is replaced, never followed, and reading says which file was really open."""
    ev, other = tmp_path / "ev", tmp_path / "other"
    ev.mkdir()
    other.write_text("mine")
    try:
        (ev / "out.txt").symlink_to(other)
    except OSError:
        (ev / "out.txt").write_text("old")               # Windows without the right to make links
    assert vsandbox.safe_write(ev, "out.txt", "new") == ev / "out.txt"
    assert other.read_text() == "mine" and (ev / "out.txt").read_text() == "new"
    assert vsandbox.safe_read(ev / "out.txt", [ev]) == "new"
    assert vsandbox.safe_read(other, [ev]) is None
