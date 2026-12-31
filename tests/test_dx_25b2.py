"""developer-experience diagnostics regressions."""
import pytest

from atlas_core import api, cli


def test_status_reports_providers_and_delegatable_set(atlas_env):
    s = api.status()
    assert isinstance(s["providers"], dict) and s["providers"]
    for pid, info in s["providers"].items():
        assert set(info) >= {"executor", "locality", "delegation_authorized", "isolation"}, pid
    assert s["delegatable_providers"] == sorted(
        k for k, v in s["providers"].items() if v["delegation_authorized"])
    assert "contribution summary" in s["contribution_hint"]


def test_system_checks_include_a_providers_line(atlas_env):
    checks = {c["check"]: c for c in api.system_checks()}
    assert "providers" in checks
    assert checks["providers"]["state"] in ("ok", "info", "problem")
    assert checks["providers"]["detail"]


def test_status_cli_prints_provider_readiness(atlas_env, capsys):
    assert cli.main(["status"]) == 0
    text = capsys.readouterr().out
    assert "Providers:" in text
    assert "delegation_authorized" in text or "delegatable" in text
    assert "atlas contribution summary" in text