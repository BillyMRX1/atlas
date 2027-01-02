"""CLI tests for `atlas upgrade` and its `atlas update` alias, JSON output and approval gates."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from atlas_core import cli

REPO = Path(__file__).resolve().parents[1]


def _run_cli(tmp_path: Path, *args: str) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith("ATLAS_")} | {
        "HOME": str(tmp_path / "u"),
        "ATLAS_HOME": str(tmp_path / "h"),
        "ATLAS_TARGET_HOME": str(tmp_path / "u"),
        "ATLAS_RUNTIME_DIR": str(tmp_path / "rt"),
        "ATLAS_COORDINATION_DIR": str(tmp_path / "c"),
        "PYTHONPATH": str(REPO / "core"),
    }
    return subprocess.run(
        [sys.executable, "-P", "-m", "atlas_core.cli", *args],
        capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL, timeout=30,
    )


def test_upgrade_and_update_parsers_support_required_interface():
    parser = cli.build()
    for cmd in ("upgrade", "update"):
        assert parser.parse_args([cmd]).cmd == cmd
        assert parser.parse_args([cmd, "--check"]).check is True
        assert parser.parse_args([cmd, "--dry-run"]).dry_run is True
        assert parser.parse_args([cmd, "--version", "0.5.0a3"]).target_version == "0.5.0a3"
        assert parser.parse_args([cmd, "--rollback"]).rollback is True
        assert parser.parse_args([cmd, "--recover"]).recover is True
        assert parser.parse_args([cmd, "auto", "enable"]).auto_sub == "enable"
        assert parser.parse_args([cmd, "auto", "disable"]).auto_sub == "disable"
        assert parser.parse_args([cmd, "auto", "status"]).auto_sub == "status"
        assert parser.parse_args([cmd, "auto", "plan", "--system", "linux"]).system == "linux"
    # Top-level --version still works
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(["--version"])
    assert exc.value.code == 0


def test_cli_auto_status_and_update_alias_json_no_network(tmp_path: Path):
    (tmp_path / "u").mkdir()
    r1 = _run_cli(tmp_path, "--json", "upgrade", "auto", "status")
    r2 = _run_cli(tmp_path, "update", "auto", "status", "--json")
    assert r1.returncode == 0 and r2.returncode == 0, r1.stderr + r2.stderr
    d1, d2 = json.loads(r1.stdout), json.loads(r2.stdout)
    assert d1["enabled"] is False
    assert d1["channel"] == "stable"
    assert d1["unattended_ready"] is False
    assert d1 == d2


def test_cli_auto_plan_all_systems(tmp_path: Path):
    (tmp_path / "u").mkdir()
    for system in ("macos", "linux", "windows"):
        r = _run_cli(tmp_path, "--json", "upgrade", "auto", "plan", "--system", system)
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        assert data["system"] == system
        assert data["interval_hours"] == 6
        assert data["enable"] and data["disable"]


def test_cli_auto_enable_requires_owner_approval_non_tty(tmp_path: Path):
    (tmp_path / "u").mkdir()
    assert _run_cli(tmp_path, "init").returncode == 0
    # Applying directly without TTY must fail with approval_required
    r = _run_cli(tmp_path, "--json", "upgrade", "auto", "enable", "--yes")
    assert r.returncode == 2
    err = json.loads(r.stderr)
    assert err["code"] == "approval_required"
    # Staging only works cleanly
    rs = _run_cli(tmp_path, "--json", "upgrade", "auto", "enable", "--stage-only")
    assert rs.returncode == 0
    plan = json.loads(rs.stdout)
    assert plan["requires_owner_approval"] is True


def test_real_api_paths_without_injected_service_hooks(tmp_path: Path, monkeypatch):
    """Exercise api.upgrade_* entry points directly without injected service hooks."""
    from atlas_core import api
    from atlas_core.errors import AtlasError

    (tmp_path / "u").mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(tmp_path / "u"))
    monkeypatch.setenv("ATLAS_HOME", str(tmp_path / "h"))
    monkeypatch.setenv("ATLAS_TARGET_HOME", str(tmp_path / "u"))
    monkeypatch.setenv("ATLAS_RUNTIME_DIR", str(tmp_path / "rt"))
    monkeypatch.setenv("ATLAS_COORDINATION_DIR", str(tmp_path / "c"))

    st = api.upgrade_auto_status()
    for key in (
        "preference_enabled",
        "owner_authorized",
        "recovery_helper",
        "timer_registered",
        "timer_healthy",
        "publisher_verification_available",
        "unattended_eligible",
        "last_check",
        "last_upgrade",
    ):
        assert key in st, f"missing 9-dimension key: {key}"
    assert st["preference_enabled"] is False
    assert st["unattended_eligible"] is False

    rec = api.upgrade_recover()
    assert rec["recovered"] is False
    assert rec["state"] == "clean"

    with pytest.raises(AtlasError) as exc_run:
        api.upgrade_run(owner_channel="mcp")
    assert exc_run.value.code == "approval_required"

    with pytest.raises(AtlasError) as exc_rb:
        api.upgrade_rollback(owner_channel="mcp")
    assert exc_rb.value.code == "approval_required"


def test_cli_rollback_and_recover_exit_nonzero_when_health_unverified(tmp_path: Path, monkeypatch):
    from atlas_core import api

    monkeypatch.setattr(cli, "is_tty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: "01a945")
    monkeypatch.setattr(api, "upgrade_active_id", lambda: {"self_upgrade_supported": True, "active_release_id": "0.5.0a3-01a945"})
    monkeypatch.setattr(
        api,
        "upgrade_rollback",
        lambda **kw: {
            "state": "rollback_unhealthy",
            "status": "rollback_health_failed",
            "switched": True,
            "health_verified": False,
            "restored_id": "0.5.0a1-8236743e3a50",
            "restored_version": "0.5.0a1",
            "reason": "health failed",
            "recovery_note": "check doctor --system",
        },
    )
    rc_rb = cli.main(["upgrade", "--rollback"])
    assert rc_rb == 2

    monkeypatch.setattr(
        api,
        "upgrade_recover",
        lambda: {"recovered": True, "switched": True, "health_verified": False, "state": "recovered_unhealthy", "restored_id": "0.5.0a1-8236743e3a50"},
    )
    rc_rec = cli.main(["upgrade", "--recover"])
    assert rc_rec == 2
