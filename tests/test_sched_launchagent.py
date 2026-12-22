"""The background service: what it would start, and when it refuses. launchctl is never called."""
import plistlib
import subprocess
from types import SimpleNamespace

import pytest


@pytest.fixture
def released(atlas_env, monkeypatch):
    """The fixture home treats this code as the active release; only the integrity check is replaced."""
    from atlas_core import release
    monkeypatch.setattr(release, "active", lambda p: "r1")
    monkeypatch.setattr(release, "verify", lambda p, i: {"ok": True})
    (atlas_env.home / "Library" / "LaunchAgents").mkdir(parents=True)
    monkeypatch.setenv("PATH", "/opt/x/bin:relative:/usr/bin:/opt/x/bin")
    return atlas_env


def test_service_points_at_the_active_release_and_needs_the_owner(released):
    from atlas_core import changes
    from atlas_core.sched import launchagent as la
    plan = la.stage_install(released)
    with pytest.raises(changes.ApprovalRequired):
        changes.apply(released, plan["id"], channel="mcp")
    changes.apply(released, plan["id"], channel="gui")
    f = la.plist_file(released)
    assert str(f).startswith(str(released.home)) and f.stat().st_mode & 0o777 == 0o600
    d = plistlib.loads(f.read_bytes())
    assert d["ProgramArguments"][0] == str(released.runtime / "current" / ".venv" / "bin" / "python")
    assert d["EnvironmentVariables"]["PATH"] == "/opt/x/bin:/usr/bin" and d["AbandonProcessGroup"] and d["KeepAlive"]
    assert not any("KEY" in k or "TOKEN" in k for k in d["EnvironmentVariables"])
    assert subprocess.run(["/usr/bin/plutil", "-lint", str(f)], capture_output=True).returncode == 0
    changes.apply(released, la.stage_uninstall(released)["id"], channel="cli")
    assert not f.exists()


def test_refused_for_a_checkout_or_a_damaged_release(atlas_env, monkeypatch, tmp_path):
    from atlas_core import release
    from atlas_core.sched import launchagent as la
    monkeypatch.setattr(release, "active", lambda p: "r1")
    monkeypatch.setattr(release, "verify", lambda p, i: {"ok": False, "changed": ["x"]})
    with pytest.raises(la.ServiceError, match="damaged"):
        la.stage_install(atlas_env)
    monkeypatch.setenv("ATLAS_RUNTIME_DIR", str(tmp_path / "none"))
    with pytest.raises(la.ServiceError, match="not the active installed release"):
        la.stage_install(atlas_env)
    monkeypatch.setenv("ATLAS_DELEGATION_DEPTH", "1")
    with pytest.raises(Exception, match="workers cannot"):
        la.stage_install(atlas_env)


def test_launchctl_arguments(atlas_env):
    from atlas_core.sched import launchagent as la
    seen = []
    run = lambda argv, **k: (seen.append(argv), SimpleNamespace(returncode=0))[1]
    assert la.load(atlas_env, run=run) and la.unload(run=run)
    assert [a[:2] for a in seen] == [["/bin/launchctl", "bootstrap"], ["/bin/launchctl", "bootout"]]


def test_the_command_line_does_not_install_yet(atlas_env, capsys):
    from atlas_core import cli
    assert cli.main(["scheduler", "install"]) == 2 and "atlas scheduler start" in capsys.readouterr().err


def test_daemon_notices_a_new_release_only_as_a_service(atlas_env, monkeypatch, tmp_path):
    from atlas_core.sched import daemon
    cur = atlas_env.runtime / "current"
    monkeypatch.setenv("ATLAS_SERVICE", "1")
    assert not daemon.replaced(atlas_env)
    cur.unlink(); (tmp_path / "new").mkdir(); cur.symlink_to(tmp_path / "new")
    assert daemon.replaced(atlas_env)
    monkeypatch.delenv("ATLAS_SERVICE")
    assert not daemon.replaced(atlas_env)
