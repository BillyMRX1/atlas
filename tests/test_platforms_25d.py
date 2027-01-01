"""Atlas on other systems, as far as this host can show it. tests/portable is what counts as evidence on a system itself."""
import ast
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from atlas_core import api, config, gateway, owned, platforms, policy, resolver, runner, vsandbox

REPO = Path(__file__).resolve().parents[1]
CORE = REPO / "core" / "atlas_core"
# Only started after platforms.sandbox_refusal() said yes, which is macOS today.
SANDBOXED_ONLY = {"owned.py", "vsandbox.py", "local_models.py", "runner.py"}


def test_unix_only_calls_stay_in_one_module():
    """A new `import fcntl` or `os.getuid()` elsewhere would stop Atlas from starting on Windows."""
    calls = {"getuid", "geteuid", "getgid", "killpg", "fork", "setsid", "getpgid", "chown", "fchmod", "mkfifo", "O_NOFOLLOW", "O_CLOEXEC", "O_DIRECTORY"}
    found = []
    for f in sorted(CORE.rglob("*.py")):
        if f.name == "platforms.py":
            continue
        tree = ast.parse(f.read_text(encoding="utf-8"))
        for n in ast.walk(tree):
            if isinstance(n, (ast.Import, ast.ImportFrom)) and n in tree.body:
                names = {a.name for a in n.names} | {getattr(n, "module", None)}
                found += [f"{f.name}:{n.lineno} imports {x}" for x in names & {"fcntl", "pwd", "grp", "resource", "termios", "pty"}]
            if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id == "os" and n.attr in calls and f.name not in SANDBOXED_ONLY:
                found.append(f"{f.name}:{n.lineno} os.{n.attr}")
    allowed = {"launchagent.py", "coordination.py", "paths.py"}         # each behind a check for the system
    assert [x for x in found if x.split(":")[0] not in allowed] == []


def test_text_files_do_not_depend_on_the_systems_encoding():
    bad = []
    for f in sorted(CORE.rglob("*.py")):
        for n in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in ("read_text", "write_text"):
                if not any(k.arg == "encoding" for k in n.keywords) and len(n.args) < (1 if n.func.attr == "read_text" else 2):
                    bad.append(f"{f.name}:{n.lineno}")
    assert bad == []


@pytest.mark.parametrize("system", ["linux", "windows"])
def test_simulated_first_steps(tmp_path, system):
    env = {**os.environ, "ATLAS_HOME": str(tmp_path / "home ä日本"), "ATLAS_TARGET_HOME": str(tmp_path), "ATLAS_COORDINATION_DIR": str(tmp_path / "c")}

    def atlas(*args, code=(0,)):
        r = subprocess.run([sys.executable, "-B", str(REPO / "tests" / "platform_simulation.py"), system, *args], env=env, capture_output=True, text=True, timeout=120)
        assert r.returncode in code, r.stdout[-800:] + r.stderr[-2500:]
        return r.stdout + r.stderr
    atlas("init")
    rows = {r["check"]: r for r in json.loads(atlas("--json", "doctor", "--system", code=(0, 4)))}
    assert rows["platform"]["detail"].startswith(system) and rows["sandbox"]["state"] == "info"
    atlas("starter", "add", "code-reviewer", "--yes")
    atlas("agents", "load", "code-reviewer")
    atlas("scheduler", "status")
    atlas("resources", "status")
    (tmp_path / "home ä日本" / "config" / "providers.yaml").write_text(
        "schema_version: 1\nproviders:\n  pi-local:\n    delegation_authorized: true\n    model_allowlist: [m]\n    default_model: m\n    models: [{id: m, status: verified}]\n")
    (tmp_path / "project").mkdir()
    (tmp_path / "home ä日本" / "config" / "projects.yaml").write_text(json.dumps({"schema_version": 1, "projects": [{"id": "p", "path": str(tmp_path / "project"), "access": "read_only"}]}))
    said = atlas("run", "code-reviewer", "--task", "x", "--provider", "pi-local", "--model", "m", "--cwd", str(tmp_path / "project"), code=(2,))
    assert "isolation_unavailable" in said and "so Atlas does not start workers" in said, said


@pytest.fixture
def no_sandbox(monkeypatch):
    monkeypatch.setattr(platforms, "NAME", "windows")


def test_no_setting_starts_a_worker_where_there_is_no_sandbox(atlas_env, no_sandbox, monkeypatch):
    monkeypatch.setattr(config, "policy", lambda p, _real=config.policy: {**_real(p), "allow_unsandboxed_cloud_runs": True})
    for pid, prov in config.providers(atlas_env).items():
        got = resolver.delegation(atlas_env, pid, prov, sandbox_required=False)
        assert not got["eligible"] and got["blockers"][0]["code"] == "isolation_unavailable"
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("a process was started"))
    with pytest.raises(vsandbox.SandboxUnavailable, match="no sandbox for windows"):
        vsandbox._run(["true"], cap={}, project_root=str(atlas_env.root), evidence_dir=atlas_env.root)
    # atlas qa: an app in an emulator is only spoken to through adb; a program of the project would run on this computer
    program = atlas_env.root / "game"
    program.write_text("x")
    (atlas_env.config / "qa_scenarios.yaml").write_text(json.dumps({
        "schema_version": 1, "builds": {"game": {"executable": str(program)}}, "scenarios": {"play": {"build": "game", "steps": [{"op": "sleep"}]}}}))
    with pytest.raises(Exception) as e:
        api.qa("play")
    assert e.value.code == "approval_required" and "desktop QA is blocked" in str(e.value)


@pytest.mark.parametrize("name", ["sandbox-exec missing", "linux", "windows"])
def test_the_sandbox_state_never_flatters(monkeypatch, name):
    if name == "sandbox-exec missing":
        monkeypatch.setattr(platforms, "SANDBOX_EXEC", "/nonexistent")
        assert platforms.sandbox()["state"] == platforms.UNAVAILABLE
    else:
        monkeypatch.setattr(platforms, "NAME", name)
        monkeypatch.setattr(platforms.shutil, "which", lambda n: "/nonexistent/" + n)      # a program of that name is no proof: it must work
        platforms.bubblewrap_trial.cache_clear()
        assert platforms.sandbox()["state"] in ((platforms.UNSUPPORTED,) if name == "windows" else (platforms.UNAVAILABLE, platforms.UNVERIFIED))
        platforms.bubblewrap_trial.cache_clear()
    assert platforms.sandbox_refusal()


@pytest.mark.parametrize("command", ["npx", "npx.cmd", r"C:\Program Files\nodejs\npx.CMD", "/usr/local/bin/npx", "UVX.EXE"])
def test_a_launcher_that_downloads_is_recognised_under_its_windows_name(command):
    assert policy.runtime_download({"command": command, "args": ["-y", "some-server"]})


def test_windows_names_are_quoted_for_powershell(monkeypatch):
    monkeypatch.setattr(platforms, "WINDOWS", True)
    assert platforms.quote(r"C:\Users\ana\.atlas") == r"C:\Users\ana\.atlas"
    assert platforms.quote(r"C:\Users\Ana O'Neil\x") == r"'C:\Users\Ana O''Neil\x'"


def test_unknown_hardware_is_called_unknown(monkeypatch):
    monkeypatch.setattr(platforms, "NAME", "linux")
    monkeypatch.setattr(platforms.shutil, "which", lambda n: None)
    monkeypatch.setattr(Path, "glob", lambda self, p: iter(()))
    assert platforms.accelerator()["kind"] == "unknown"
    assert set(platforms.memory()) == {"total", "available"}


def test_a_reused_process_number_is_not_the_old_process():
    p = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
    try:
        start = platforms.started(p.pid)
        assert start and owned.same_process(p.pid, start) and not owned.same_process(p.pid, "another time")
    finally:
        p.communicate(b"\n")
    assert platforms.started(p.pid) is None and not platforms.alive(p.pid) and not platforms.alive(0) and not platforms.alive(-1)
