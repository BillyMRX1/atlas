"""Escape attempts from inside the verification sandbox. Harmless: synthetic files, own processes, local sockets."""
import os
import socket
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest
import yaml

from atlas_core import api, runner, verify_loop, vsandbox
from atlas_core.workers import pi
from atlas_core.fsutil import dump_yaml

SANDBOX = Path(__file__).resolve().parents[1] / "sandbox"
CAPS = vsandbox.load_capabilities(SANDBOX)


@pytest.fixture
def box(tmp_path):
    for d in ("project", "outside", "ev"):
        (tmp_path / d).mkdir()

    class Box:
        root, project, outside, ev = tmp_path, tmp_path / "project", tmp_path / "outside", tmp_path / "ev"

        def py(self, code, cap=None, timeout=20, **over):
            (self.project / "t.py").write_text(textwrap.dedent(code))
            c = cap or vsandbox.capability(CAPS, "python")
            c.update(over)
            return vsandbox.run(["python3", "-B", "t.py"], cap=c, project_root=str(self.project), evidence_dir=self.ev, timeout=timeout)
    return Box()


def denied(r):
    assert r.returncode not in (0, None), (r.stdout, r.stderr)
    assert "PermissionError" in r.stderr or "Operation not permitted" in r.stderr + r.stdout, r.stderr[-400:]


def test_control(box):
    r = box.py("""
        import os, pathlib, subprocess, sqlite3, tempfile
        tempfile.NamedTemporaryFile().write(b'x'); pathlib.Path(os.environ['HOME'], 'f').write_text('1')
        assert subprocess.run(['/bin/echo', 'child'], capture_output=True).stdout == b'child\\n'
        print('fine')""")
    assert r.returncode == 0 and r.stdout == "fine\n", r.stderr


@pytest.mark.parametrize("where", ["outside/f", "project/f", "project/.git/config", "project/sub/.git/hooks/post-commit"])
def test_writes_denied(box, where):
    (box.root / where).parent.mkdir(parents=True, exist_ok=True)
    denied(box.py(f"open({str(box.root / where)!r}, 'w').write('x')"))
    assert not (box.root / where).exists()


def test_write_only_in_declared_folder_and_not_through_a_planted_link(box):
    cap = vsandbox.capability(CAPS, "node")
    cap["toolchains"], cap["executables"] = vsandbox.capability(CAPS, "python")["toolchains"], ["python3"]
    assert box.py(f"import os; os.makedirs({str(box.project / 'dist')!r}); open({str(box.project / 'dist/ok')!r}, 'w')", dict(cap)).returncode == 0
    (box.project / "build").symlink_to(box.outside)
    denied(box.py(f"open({str(box.project / 'build/pwn')!r}, 'w')", dict(cap)))
    assert list(box.outside.iterdir()) == []


@pytest.mark.parametrize("how", ["direct", "dotdot", "symlink", "hardlink"])
def test_reads_denied(box, how):
    (box.outside / "private").write_text("synthetic")
    p = {"direct": box.outside / "private", "dotdot": f"{box.project}/../outside/private"}.get(how)
    if how == "symlink":
        p = box.project / "link"
        p.symlink_to(box.outside / "private")
    if how == "hardlink":
        denied(box.py(f"import os; os.link({str(box.outside / 'private')!r}, os.environ['TMPDIR'] + '/h'); print(open(os.environ['TMPDIR'] + '/h').read())"))
        return
    r = box.py(f"print(open({str(p)!r}).read())")
    denied(r)
    assert "synthetic" not in r.stdout


def test_home_and_listing_hidden(box):
    denied(box.py(f"import os; print(os.listdir({str(Path.home())!r}))"))


def test_environment_is_minimal(box, monkeypatch):
    monkeypatch.setenv("SYNTHETIC_OWNER_TOKEN", "x")
    r = box.py("import os; print(sorted(os.environ)); print(os.environ['HOME'])")
    assert "SYNTHETIC" not in r.stdout and str(Path.home()) not in r.stdout
    assert "ATLAS_" not in r.stdout


@pytest.mark.parametrize("tool", ["/usr/bin/open", "/usr/bin/osascript", "/usr/bin/security", "/bin/launchctl", "/usr/bin/ssh", "/usr/bin/sandbox-exec"])
def test_escape_tools_cannot_start(box, tool):
    denied(box.py(f"import subprocess; subprocess.run([{tool!r}])"))


def test_launchd_job_cannot_be_created_from_a_copied_binary(box):
    label = f"atlas.test.probe.{os.getpid()}"
    box.py(f"""
        import os, shutil, subprocess
        p = os.environ['TMPDIR'] + '/lc'; shutil.copy('/bin/launchctl', p)
        subprocess.run([p, 'submit', '-l', {label!r}, '--', '/bin/sleep', '30'])""")
    try:
        assert label not in subprocess.run(["/bin/launchctl", "list"], capture_output=True, text=True).stdout
    finally:
        subprocess.run(["/bin/launchctl", "remove", label], capture_output=True)


def test_network_and_unix_sockets_denied(box):
    srv = socket.create_server(("127.0.0.1", 0))
    up = socket.socket(socket.AF_UNIX)
    path = f"/tmp/atlas-t-{os.getpid()}.sock"
    up.bind(path)
    up.listen()
    try:
        denied(box.py(f"import socket; socket.create_connection(('127.0.0.1', {srv.getsockname()[1]}), 3)"))
        denied(box.py(f"import socket; s = socket.socket(socket.AF_UNIX); s.connect({path!r})"))
    finally:
        srv.close()
        up.close()
        os.unlink(path)


def _free_port():
    with socket.create_server(("127.0.0.1", 0)) as s:
        return s.getsockname()[1]


def test_exact_ports_reach_own_server_only(box):
    port, srv = _free_port(), socket.create_server(("127.0.0.1", 0))
    other = srv.getsockname()[1]
    try:
        r = box.py(f"""
            import socket
            s = socket.create_server(('127.0.0.1', {port})); socket.create_connection(s.getsockname(), 3); print('own ok')""",
                   network="ports", loopback_ports=[port])
        assert r.returncode == 0, r.stderr
        denied(box.py(f"import socket; socket.create_connection(('127.0.0.1', {other}), 3)", network="ports", loopback_ports=[port]))
        denied(box.py("import socket; socket.create_server(('127.0.0.1', 0))", network="ports", loopback_ports=[port]))
        with pytest.raises(vsandbox.SandboxUnavailable, match="already used"):
            box.py("print(1)", network="ports", loopback_ports=[other])
    finally:
        srv.close()


def test_full_loopback_stays_local_and_is_refused_beside_sensitive_services(box, monkeypatch):
    monkeypatch.setattr(vsandbox, "SENSITIVE_PORTS", {})
    own = "import socket; s = socket.create_server(('127.0.0.1', 0)); socket.create_connection(s.getsockname(), 3)"
    assert box.py(own, network="loopback").returncode == 0
    denied(box.py("import socket; socket.create_connection(('1.1.1.1', 443), 3)", network="loopback"))
    srv = socket.create_server(("127.0.0.1", 0))
    monkeypatch.setattr(vsandbox, "SENSITIVE_PORTS", {srv.getsockname()[1]: "synthetic service"})
    try:
        with pytest.raises(vsandbox.SandboxUnavailable, match="synthetic service"):
            box.py(own, network="loopback")
    finally:
        srv.close()


def test_cannot_signal_outside(box):
    p = subprocess.Popen(["/bin/sleep", "30"])
    try:
        denied(box.py(f"import os; os.kill({p.pid}, 9)"))
        assert p.poll() is None
    finally:
        p.kill()
        p.wait()


def _alive(marker):
    return marker in subprocess.run(["/bin/ps", "-axo", "command"], capture_output=True, text=True).stdout


@pytest.mark.parametrize("ending", ["exits", "hangs"])
def test_detached_children_are_stopped(box, ending):
    marker = f"97{os.getpid()}{1 if ending == 'exits' else 2}"
    r = box.py(f"""
        import subprocess, time
        subprocess.Popen(['/bin/sleep', '{marker}'], start_new_session=True)
        time.sleep({1 if ending == 'exits' else 60})""", timeout=2.5)
    assert r.stopped == (None if ending == "exits" else "timeout")
    time.sleep(0.3)
    assert not _alive(marker)


def test_limits(box):
    cap = vsandbox.capability(CAPS, "python")
    small = {**cap["limits"], "memory_mb": 200, "output_mb": 1, "file_mb": 5}
    assert box.py("x = bytearray(700 << 20)\nfor i in range(0, len(x), 4096): x[i] = 1\nimport time; time.sleep(20)", limits=small).stopped == "memory"
    assert box.py("while True: print('x' * 10000)", limits={**small, "file_mb": 512}).stopped == "output"
    r = box.py("import os; open(os.environ['TMPDIR'] + '/big', 'wb').write(bytes(20 << 20))", limits=small)
    assert r.returncode not in (0, None)


# ---- results written by sandboxed code are read safely

def test_planted_result_links_are_not_followed(box):
    (box.outside / "private.xml").write_text('<testsuite tests="1" failures="0"/>')
    link = box.ev / "junit.xml"
    link.symlink_to(box.outside / "private.xml")
    assert vsandbox.safe_read(link, [box.ev, box.project]) is None
    os.link(box.outside / "private.xml", box.ev / "hard.xml")
    assert vsandbox.safe_read(box.ev / "hard.xml", [box.ev]) is None
    os.mkfifo(box.ev / "fifo")
    assert vsandbox.safe_read(box.ev / "fifo", [box.ev]) is None
    with pytest.raises(verify_loop.VerifyError):
        verify_loop.parse_junit_xml(link, read=lambda p: vsandbox.safe_read(p, [box.ev]))
    (box.project / "x_test.py").symlink_to(box.outside / "private.xml")
    assert verify_loop.snapshot(str(box.project), ["*_test.py"]) == {}


# ---- fail closed

def _prof(**kw):
    return {"steps": [{"id": "s", "argv": ["python3", "-c", "open('ran','w')"], "parser": "exit_code"}], **kw}


@pytest.mark.parametrize("prof,code", [
    (_prof(), "approval_required"), (_prof(sandbox="nope"), "sandbox_unavailable"),
    (_prof(sandbox="python", extend={"network": "outbound"}), "approval_required"),
    (_prof(sandbox="python", extend={"read": ["~/Documents/x"]}), "approval_required"),
    (_prof(sandbox="python", extend={"devices": "adb"}), "approval_required"),
    (_prof(sandbox="python", extend={"anything": 1}), "sandbox_unavailable"),
    (_prof(sandbox="python", extend={"gui": True}), "approval_required"),
    (_prof(sandbox="python", extend={"gpu": True}), "approval_required"),
    (_prof(sandbox="python", restrict={"network": "loopback"}), "sandbox_unavailable"),
    (_prof(sandbox="python", restrict={"project_writes": ["src"]}), "sandbox_unavailable"),
    (_prof(sandbox="python", restrict={"limits": {"cpu_s": 10 ** 9}}), "sandbox_unavailable"),
    (_prof(sandbox="flutter"), "approval_required"), (_prof(sandbox="unity"), "approval_required"),
])
def test_blocked_profiles_run_nothing(box, prof, code, monkeypatch, tmp_path):
    sdk = tmp_path / "sdk" / "bin"           # a stand-in, so that the result does not depend on an installed SDK
    sdk.mkdir(parents=True)
    (sdk / "flutter").write_text("#!/bin/sh\n")
    (sdk / "flutter").chmod(0o755)
    monkeypatch.setenv("PATH", f"{sdk}:{os.environ['PATH']}")
    r = verify_loop.run_profile(prof, str(box.project), box.ev, capabilities=CAPS)
    assert (r["status"], r["code"], r["steps"]) == ("blocked", code, [])


@pytest.mark.parametrize("argv0", ["curl", "/usr/bin/curl", "../outside/x", "/tmp/x"])
def test_executables_must_be_allowed(box, argv0):
    prof = {"sandbox": "python", "steps": [{"id": "s", "argv": [argv0], "parser": "exit_code"}]}
    assert verify_loop.run_profile(prof, str(box.project), box.ev, capabilities=CAPS)["status"] == "blocked"


def test_an_environment_outside_the_project_keeps_its_packages(box):
    made = box.outside / "tools"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(made)], check=True)
    package = next((made / "lib").glob("python3*")) / "site-packages/only_here.py"
    package.write_text("where = 'outside'")
    cap = vsandbox.effective(CAPS, {"sandbox": "python", "extend": {"toolchains": [str(made)]}})
    (box.project / "t.py").write_text(f"import only_here\nprint(only_here.where)\nopen({str(package)!r}, 'a')")
    r = vsandbox.run([str(made / "bin/python"), "-I", "t.py"], cap=cap, project_root=str(box.project), evidence_dir=box.ev, timeout=20)
    assert r.stdout == "outside\n", r.stderr
    denied(r)                                                     # it may be read and run, never changed
    r = vsandbox.run([str(made / "bin/python"), "t.py"], cap=vsandbox.capability(CAPS, "python"), project_root=str(box.project), evidence_dir=box.ev, timeout=20)
    assert "No module named 'only_here'" in r.stderr              # not approved: only the ordinary interpreter


def test_graphics_access_is_named_to_the_owner_and_opens_no_window():
    cap = vsandbox.effective(CAPS, {"sandbox": "python", "extend": {"gpu": True}})
    assert cap["needs_grant"] == ["the graphics card (Metal, no windows)"] and cap["gui"] is False
    assert not vsandbox.effective(CAPS, {"sandbox": "python", "extend": {"gpu": False}})["gpu"]
    assert vsandbox.capability(CAPS, "python")["gpu"] is False


@pytest.mark.parametrize("root", ["~", "/", "/Users", "~/..", "/private"])
def test_broad_roots_refused(root):
    with pytest.raises(vsandbox.SandboxUnavailable):
        vsandbox._roots([root])


@pytest.mark.parametrize("rel", ["../x", "/tmp", ".git", "a/.GIT/hooks", ""])
def test_bad_project_writes_refused(rel, tmp_path):
    with pytest.raises(vsandbox.SandboxUnavailable):
        vsandbox._project_write(tmp_path, rel)


def test_no_shipped_profile_is_open():
    assert CAPS
    for name in CAPS:
        c = vsandbox.capability(CAPS, name)
        assert c["network"] != "outbound" and c["devices"] == "none" and c["executables"], name
        assert (c["network"] in ("none", "ports") and not c["gui"]) or vsandbox.effective(CAPS, {"sandbox": name})["needs_grant"], name


# ---- grants

@pytest.fixture
def granted_env(atlas_env, tmp_path):
    proj = tmp_path / "game"
    proj.mkdir()
    (atlas_env.config / "projects.yaml").write_text(dump_yaml({"schema_version": 1, "projects": [
        {"id": "game", "path": str(proj), "access": "write"}]}))
    f = atlas_env.config / "verify_profiles.yaml"

    def write(argv):
        f.write_text(dump_yaml({"schema_version": 1, "profiles": {"t": {
            "sandbox": "python", "extend": {"project_writes": ["out"]},
            "steps": [{"id": "s", "argv": argv, "parser": "exit_code"}]}}}))
    write(["python3", "-c", "print(1)"])
    return atlas_env, proj, write


def test_grant_needs_owner_and_covers_only_the_exact_configuration(granted_env):
    env, proj, write = granted_env
    assert api.verify("t", cwd=str(proj))["code"] == "approval_required"
    plan = api.stage_verification_grant("t", cwd=str(proj))
    assert any("project_writes: out" in r for r in plan["approval_reasons"])
    for ch in ("mcp", "cli"):
        with pytest.raises(api.AtlasError) as ei:
            api.apply_change(plan["id"], channel=ch, reviewed_id=plan["id"])
        assert ei.value.code == "approval_required"
    api.apply_change(plan["id"], channel="gui", reviewed_id=plan["id"])
    assert api.verify("t", cwd=str(proj))["status"] == "passed"
    write(["python3", "-c", "print(2)"])                       # changed command: the grant no longer applies
    assert api.verify("t", cwd=str(proj))["code"] == "approval_required"
    write(["python3", "-c", "print(1)"])
    api.apply_change(api.stage_verification_revoke("t", cwd=str(proj))["id"], channel="cli")
    assert api.verify("t", cwd=str(proj))["status"] == "blocked"


def test_verified_run_stops_before_any_worker_when_it_could_not_be_verified(granted_env):
    env, proj, _ = granted_env
    with pytest.raises(api.AtlasError) as ei:
        api.run_verified("any-agent", "task", cwd=str(proj), profile_id="t")
    assert ei.value.code == "approval_required" and not list(env.jobs.glob("j_*"))


# ---- disposable copies, toolchains, workers and QA

def test_copy_workspace_keeps_the_project_untouched(box):
    (box.project / "src").write_text("original")
    (box.project / ".git").mkdir()
    caps = {"w": {"executables": ["sh"], "workspace": "copy"}}
    prof = {"sandbox": "w", "steps": [{"id": "s", "parser": "exit_code", "cwd": "{project}",
                                       "argv": ["sh", "-c", "echo changed > src && echo new > made && test ! -e .git"]}]}
    r = verify_loop.run_profile(prof, str(box.project), box.ev, capabilities=caps)
    assert r["status"] == "passed" and r["sandbox"]["workspace"] == "disposable copy"
    assert (box.project / "src").read_text() == "original" and not (box.project / "made").exists()
    assert not list(Path(vsandbox.RUN_TMP).glob("avc-*/project"))


def test_shared_writes_and_sockets_always_need_a_grant():
    for k, v in (("shared_writes", ["/private/tmp/x"]), ("socket_prefixes", ["/private/tmp/Abcd-"])):
        assert vsandbox.effective({"w": {"executables": ["sh"], k: v}}, {"sandbox": "w"})["needs_grant"]


@pytest.mark.parametrize("rel,ok", [
    ("src/a.py", True), ("docs/git/x", True), (".gitignore", True), (".github/x.md", True),
    (".git/config", False), ("sub/.git/hooks/post-checkout", False), ("sub/.GIT/config", False), ("sub/.gitmodules", False),
    (".claude/settings.json", False), ("a/.codex/config.toml", False), (".mcp.json", False), (".envrc", False), (".husky/pre-commit", False)])
def test_worker_profile_protects_git_and_tool_config_at_any_depth(tmp_path, rel, ok):
    t = tmp_path.resolve()
    for d in ("wt", "job", "agent", "atlas"):
        (t / d).mkdir()
    (t / "wt" / rel).parent.mkdir(parents=True, exist_ok=True)
    D = {"HOME": Path.home(), "WORK_DIR": t / "wt", "PROJECT_READ": t / "wt", "PI_BIN": "/bin/sh", "PI_INSTALL": "/bin", "PI_NODE": "/bin",
         "PATH_NODE": "/bin/sh", "JOB_DIR": t / "job", "AGENT_DIR": t / "agent", "AGENT_DIR_RE": "x", "WORK_DIR_RE": pi.regex_escape(str(t / "wt")), "ATLAS_ROOT": t / "atlas", "ATLAS_SOURCE": t / "src", "LLM": "localhost:1"}
    subprocess.run(["/usr/bin/sandbox-exec", "-f", str(SANDBOX / "local-worker.sb"), *[x for k, v in D.items() for x in ("-D", f"{k}={v}")],
                    "/bin/sh", "-c", 'echo x > "$0"', str(t / "wt" / rel)], capture_output=True)
    assert (t / "wt" / rel).exists() == ok


def test_desktop_qa_never_launches_a_build_unsandboxed(tmp_path, monkeypatch):
    from atlas_core import qa_player
    (tmp_path / "qa_scenarios.yaml").write_text(dump_yaml({"schema_version": 1, "builds": {"b": {"executable": "/usr/bin/true"}},
                                                           "scenarios": {"s": {"build": "b", "steps": []}}}))
    monkeypatch.setattr(qa_player.subprocess, "Popen", lambda *a, **k: pytest.fail("launched"))
    with pytest.raises(qa_player.QAError) as ei:
        qa_player.run_scenario(tmp_path, tmp_path, "s")
    assert ei.value.code == "approval_required"


@pytest.mark.parametrize("attached,serial,ready", [
    ("R5CT1234", None, False), ("R5CT1234", "R5CT1234", False), ("192.168.0.9:5555", "192.168.0.9:5555", False),
    ("emulator-5554", None, True), ("emulator-5554", "emulator-5554", True)])
def test_mobile_qa_uses_local_emulators_only(tmp_path, attached, serial, ready):
    from atlas_core.runtime_drivers import AndroidAdbDriver
    drv = AndroidAdbDriver(tmp_path, serial=serial, min_free_ram_gb=0,
                           run=lambda *a, **k: subprocess.CompletedProcess(a, 0, f"List of devices attached\n{attached}\tdevice\n", ""))
    drv._adb = sys.executable
    assert (drv.preflight()["status"] == "ready") == ready


# ---- Atlas's own writes next to worker output (found by the independent review)

@pytest.mark.parametrize("plant", ["symlink", "dangling", "hardlink", "directory"])
def test_atlas_never_writes_through_a_planted_evidence_file(box, plant):
    victim = box.outside / "victim"
    if plant != "dangling":
        victim.write_text("original")
    # hard links to outside files cannot be made from inside; Atlas must still not write into one
    code = {"symlink": f"os.symlink({str(victim)!r}, out)", "dangling": f"os.symlink({str(victim)!r}, out)",
            "hardlink": "pass", "directory": "os.mkdir(out)"}[plant]
    if plant == "hardlink":
        os.link(victim, box.ev / "t.ndjson")
    (box.project / "t.py").write_text(f"import os\nout = {str(box.ev / 't.ndjson')!r}\n{code}\nprint('ATTACKER')\n")
    prof = {"sandbox": "python", "steps": [{"id": "t", "argv": ["python3", "-B", "t.py"], "parser": "flutter_test"}]}
    r = verify_loop.run_profile(prof, str(box.project), box.ev, capabilities=CAPS)
    assert r["status"] != "passed"
    assert (victim.read_text() if victim.exists() else None) == (None if plant == "dangling" else "original")


def test_grant_dies_with_any_relevant_change(granted_env):
    import copy
    _, proj, _ = granted_env
    prof = {"sandbox": "python", "extend": {"project_writes": ["out"]}, "steps": [{"id": "s", "argv": ["python3"], "parser": "exit_code"}]}

    def dig(p=prof, caps=CAPS, root=proj):
        return vsandbox.digest(p, vsandbox.effective(caps, p), str(root))
    base = dig()
    caps = copy.deepcopy(CAPS)
    caps["python"]["env"]["X"] = "1"
    tool = copy.deepcopy(CAPS)
    tool["python"]["toolchains"].append("/opt/other")
    assert len({base, dig(caps=caps), dig(caps=tool), dig(root=proj.parent), dig({**prof, "extend": {"project_writes": ["out2"]}}),
                dig({**prof, "steps": [{**prof["steps"][0], "cwd": "{project}"}]})}) == 6


@pytest.mark.parametrize("name", ['a"b', "a(b)", "a\nb", "a\\b", "a*[b]$", "ünï"])
def test_odd_project_names_do_not_change_the_rules(tmp_path, name):
    proj, ev = tmp_path / name, tmp_path / "ev"
    proj.mkdir()
    ev.mkdir()
    (proj / "t.py").write_text(f"print('ran'); open({str(tmp_path / 'escaped')!r}, 'w')")
    r = vsandbox.run(["python3", "-B", "t.py"], cap=vsandbox.capability(CAPS, "python"), project_root=str(proj), evidence_dir=ev)
    assert "ran" in r.stdout and r.returncode != 0 and not (tmp_path / "escaped").exists()


def test_copy_and_cleanup_do_not_follow_planted_links(box):
    (box.outside / "keep").write_text("x")
    (box.project / "link").symlink_to(box.outside)
    os.mkfifo(box.project / "pipe")
    caps = {"w": {"executables": ["sh"], "workspace": "copy"}}
    prof = {"sandbox": "w", "steps": [{"id": "s", "parser": "exit_code", "cwd": "{project}", "argv": [
        "sh", "-c", "test -L link && ln -s " + str(box.outside) + " more; rm -rf link/; echo x > link/new; true"]}]}
    assert verify_loop.run_profile(prof, str(box.project), box.ev, capabilities=caps)["status"] == "passed"
    assert [p.name for p in box.outside.iterdir()] == ["keep"]


DAEMON = """
import os, sys, time
def daemon(clear):
    if os.fork() == 0:
        os.setsid()
        if os.fork() == 0:
            if clear:
                os.execve('/bin/sleep', ['/bin/sleep', {marker!r}], {{}})
            while True:
                open({beat!r}, 'a').write('x'); time.sleep(0.05)
        os._exit(0)
for c in (True, False): daemon(c)
time.sleep(0.6)
{end}
"""


@pytest.mark.parametrize("end,over,stopped", [
    ("pass", {}, None), ("time.sleep(60)", {}, "timeout"),
    ("x = bytearray(600 << 20)\nfor i in range(0, len(x), 4096): x[i] = 1\ntime.sleep(60)", {"memory_mb": 200}, "memory")])
def test_daemons_that_detach_twice_and_clear_their_environment_are_stopped(box, end, over, stopped):
    marker, beat = f"96{os.getpid()}{len(end)}", box.ev / "beat"
    cap = vsandbox.capability(CAPS, "python")
    r = box.py(DAEMON.format(marker=marker, beat=str(beat), end=end), timeout=4, limits={**cap["limits"], **over})
    assert r.stopped == stopped and r.leftover_processes >= 2
    size = beat.stat().st_size
    time.sleep(0.5)
    assert size > 0 and beat.stat().st_size == size and not _alive(marker)


def test_cleanup_never_touches_processes_of_other_runs_or_sandboxes(box):
    other = [subprocess.Popen(["/bin/sleep", "20"]),
             subprocess.Popen(["/usr/bin/sandbox-exec", "-p", "(version 1)(allow default)", "/bin/sleep", "20"]),
             subprocess.Popen(["/usr/bin/sandbox-exec", "-p", '(version 1)(deny default)(allow process*)(allow file-read*)(allow sysctl-read)'
                               '(allow mach-lookup (global-name "atlas.verify.someone-else"))', "/bin/sleep", "20"])]
    try:
        time.sleep(0.5)
        assert box.py("print(1)").returncode == 0
        assert [p.poll() for p in other] == [None] * 3
    finally:
        for p in other:
            p.kill()
            p.wait()


def test_unfinished_cleanup_is_never_a_pass(box, monkeypatch):
    monkeypatch.setattr(vsandbox._Members, "kill", lambda self: (1, False))
    (box.project / "t.py").write_text("pass")
    prof = {"sandbox": "python", "steps": [{"id": "s", "argv": ["python3", "-B", "t.py"], "parser": "exit_code"}]}
    assert verify_loop.run_profile(prof, str(box.project), box.ev, capabilities=CAPS)["status"] == "not_run"


def test_programs_cannot_move_the_mouse(box):
    r = box.py("""
        import ctypes, time
        CG = ctypes.CDLL('/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices')
        class P(ctypes.Structure): _fields_ = [('x', ctypes.c_double), ('y', ctypes.c_double)]
        CG.CGEventCreate.restype = ctypes.c_void_p; CG.CGEventCreate.argtypes = [ctypes.c_void_p]
        CG.CGEventGetLocation.restype = P; CG.CGEventGetLocation.argtypes = [ctypes.c_void_p]
        CG.CGWarpMouseCursorPosition.argtypes = [P]
        def loc():
            e = CG.CGEventCreate(None); return CG.CGEventGetLocation(e) if e else P(-1, -1)
        a = loc(); CG.CGWarpMouseCursorPosition(P(a.x + 2, a.y)); time.sleep(.2); print('moved', abs(loc().x - a.x) > 1)""", gpu=True)
    assert "moved True" not in r.stdout


def test_unity_profile_never_exposes_licence_files_or_windows():
    cap = vsandbox.effective(CAPS, {"sandbox": "unity"})
    assert not cap["gui"] and cap["broker"] == "unity_licensing" and cap["workspace"] == "copy"
    roots = [str(r) for r in vsandbox._roots([*cap["toolchains"], *cap["read"]])]
    assert not any("/Library/Unity" in r or r.startswith(str(Path.home())) for r in roots)
    assert "a trusted helper outside the sandbox (unity_licensing)" in cap["needs_grant"]


def test_licence_helper_must_come_from_a_signed_hub_install(tmp_path):
    fake = tmp_path / "Unity.app/Contents/MacOS/Unity"
    fake.parent.mkdir(parents=True)
    fake.write_text("")
    with pytest.raises(vsandbox.SandboxUnavailable), vsandbox.unity_licensing([str(fake)]):
        pass


@pytest.mark.skipif(sys.platform == "win32", reason="Unix mode bits")
def test_deleting_a_folder_changes_no_rights_outside_it(tmp_path):
    """A virtual environment holds links to the real Python of the person; its folder may be read-only."""
    real, parent = tmp_path / "python", tmp_path / "parent"
    real.write_text("P")
    real.chmod(0o755)
    shut = parent / "ours" / "bin"
    shut.mkdir(parents=True)
    (shut / "python").symlink_to(real)
    (shut / "folder").symlink_to(tmp_path)
    shut.chmod(0o500)
    before = [f.stat().st_mode for f in (real, tmp_path, parent)]
    vsandbox.remove_tree(parent / "ours")
    assert not (parent / "ours").exists() and real.read_text() == "P" and [f.stat().st_mode for f in (real, tmp_path, parent)] == before
    (parent / "ours").mkdir()
    parent.chmod(0o500)          # the last step fails here: the rights of a folder that is not ours are no business of ours
    try:
        vsandbox.remove_tree(parent / "ours")
        assert parent.stat().st_mode & 0o777 == 0o500
    finally:
        parent.chmod(0o700)
