"""Source, home and runtime are separate places."""
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from atlas_core import api, config, home
from atlas_core.fsutil import dump_yaml
from atlas_core.paths import REPO_ROOT, AtlasPaths, PathError


def cli(env, *args):
    return subprocess.run([sys.executable, "-m", "atlas_core.cli", "--json", *args], capture_output=True, text=True, timeout=60,
                          env={"PATH": "/usr/bin:/bin", "PYTHONPATH": str(REPO_ROOT / "core"), "PYTHONDONTWRITEBYTECODE": "1", **env})


def test_default_home_is_dot_atlas_never_the_code(tmp_path):
    h = tmp_path / "user"
    h.mkdir()
    r = cli({"HOME": str(h)}, "status")
    assert r.returncode == 2 and "not_initialized" in r.stderr and str(h / ".atlas") in r.stderr
    assert not (h / ".atlas").exists()
    assert cli({"HOME": str(h)}, "init").returncode == 0
    for args in (["status"], ["models"], ["agents", "list"], ["skills", "list"], ["mcp", "list"], ["projects", "list"], ["jobs"], ["backups"],
                 ["policy", "show"], ["tools"]):
        r = cli({"HOME": str(h)}, *args)
        assert r.returncode == 0, (args, r.stderr)
    assert cli({"HOME": str(h)}, "agents", "create", "x-one", "--name", "X", "--description", "d").returncode == 0


@pytest.mark.parametrize("where", [REPO_ROOT, REPO_ROOT / "inside", REPO_ROOT.parent])
def test_home_and_code_may_not_overlap(monkeypatch, where):
    monkeypatch.setenv("ATLAS_HOME", str(where))
    with pytest.raises(PathError):
        AtlasPaths.from_env()


def test_init_refuses_existing_content(tmp_path, monkeypatch):
    d = tmp_path / "h"
    d.mkdir()
    (d / "mine.txt").write_text("keep")
    monkeypatch.setenv("ATLAS_HOME", str(d))
    with pytest.raises(api.AtlasError) as e:
        api.init_home()
    assert e.value.code == "not_empty" and [p.name for p in d.iterdir()] == ["mine.txt"]


@pytest.mark.parametrize("value,code", [(99, "home_too_new"), (0, "home_outdated"), ("1", "home_too_new")])
def test_unknown_home_formats_are_refused(atlas_env, value, code):
    from atlas_core.fsutil import write_json
    write_json(atlas_env.root / home.MARKER, {"home_schema": value})
    with pytest.raises(api.AtlasError) as e:
        api.status()
    assert e.value.code == code


def test_new_home_is_private_and_enables_nothing(atlas_env, tmp_path, monkeypatch):
    monkeypatch.setenv("ATLAS_HOME", str(tmp_path / "fresh"))
    api.init_home()
    p = AtlasPaths.from_env()
    assert oct(p.root.stat().st_mode & 0o777) == "0o700"
    assert config.projects(p) == [] and config.mcp_registry(p) == {} and api.list_agents() == []
    assert not any(v["delegation_authorized"] for v in config.providers(p).values())


def test_home_policy_may_tighten_but_not_silently_loosen(atlas_env):
    f = atlas_env.config / "policy.yaml"
    f.write_text(dump_yaml({"schema_version": 1, "max_timeout_seconds": 60, "max_concurrency": 8, "allow_unsandboxed_cloud_runs": True,
                            "code_mode": {"max_parallel": 1, "timeout_seconds": 300}, "protected_paths": ["~/extra"]}))
    p = config.policy(atlas_env)
    assert p["max_timeout_seconds"] == 60 and p["code_mode"]["max_parallel"] == 1
    assert p["max_concurrency"] == 2 and p["allow_unsandboxed_cloud_runs"] is False and p["code_mode"]["timeout_seconds"] == 60
    assert sorted(p["ignored"]) == ["allow_unsandboxed_cloud_runs", "code_mode.timeout_seconds", "max_concurrency"]
    assert "~/extra" in p["protected_paths"] and "~/.ssh" in p["protected_paths"]
    plan = api.stage_policy_approval()
    api.apply_change(plan["id"], channel="gui", reviewed_id=plan["id"])
    assert config.policy(atlas_env)["max_concurrency"] == 8
    f.write_text(f.read_text().replace("max_concurrency: 8", "max_concurrency: 7"))      # any edit voids the approval
    assert config.policy(atlas_env)["max_concurrency"] == 2


@pytest.mark.parametrize("entry", [
    {"claude": {"isolation": "native_sandbox"}}, {"claude": {"locality": "local"}}, {"codex": {"executor": "pi"}},
    {"cloudish": {"harness": "x", "executor": "claude", "isolation": "kernel_sandbox", "locality": "local"}},
    {"fake-local": {"harness": "x", "executor": "codex", "isolation": "kernel_sandbox", "locality": "cloud"}}, {"far": {"harness": "x", "executor": "pi", "isolation": "kernel_sandbox", "locality": "cloud"}}, {"bare": {"models": []}}])
def test_home_cannot_redefine_what_an_integration_is(atlas_env, entry):
    (atlas_env.config / "providers.yaml").write_text(dump_yaml({"schema_version": 1, "providers": entry}))
    with pytest.raises(config.ConfigError, match="fixed by Atlas|isolation for executor|only reaches models|must be set"):
        config.providers(atlas_env)


def test_two_homes_share_code_but_nothing_else(atlas_env, tmp_path, monkeypatch):
    api.create_draft("only-here", name="Only", description="Synthetic.")
    api.apply_change(api.stage_agent("only-here")["id"], channel="gui")
    monkeypatch.setenv("ATLAS_HOME", str(tmp_path / "second"))
    api.init_home()
    assert api.list_agents() == [] and api.list_changes() == [] and api.status()["atlas_source"] == str(REPO_ROOT)
    assert home.info(AtlasPaths.from_env())["home_id"] != home.info(atlas_env)["home_id"]


def test_schemas_come_from_the_code_even_if_a_home_has_its_own(atlas_env):
    (atlas_env.root / "schemas").mkdir()
    (atlas_env.root / "schemas" / "projects.schema.json").write_text("{}")
    (atlas_env.config / "projects.yaml").write_text("schema_version: 1\nprojects: [{id: BAD}]\n")
    with pytest.raises(config.ConfigError):
        config.projects(atlas_env)


def test_only_an_installed_release_can_be_connected_to_harnesses(atlas_env, monkeypatch, tmp_path):
    monkeypatch.setenv("ATLAS_RUNTIME_DIR", str(tmp_path / "empty-runtime"))
    for call in (api.stage_install, api.stage_sync):
        with pytest.raises(api.AtlasError) as e:
            call()
        assert e.value.code == "not_a_release"


def test_shipped_defaults_are_valid_and_neutral():
    for f in sorted((REPO_ROOT / "defaults").glob("*.yaml")):
        assert yaml.safe_load(f.read_text())["schema_version"] == 1
        assert os.path.expanduser("~") not in f.read_text()
    assert Path(REPO_ROOT / "sandbox" / "local-worker.sb").is_file()


@pytest.mark.parametrize("url,ok", [("http://127.0.0.1:8080/v1", True), ("http://localhost:9/v1", True), ("http://[::1]:9", True),
                                    ("https://api.example.com/v1", False), ("http://127.0.0.1.example.com:80", False), ("127.0.0.1:8080", False),
                                    ("http://127.0.0.1@example.com", False), ("http://192.168.0.5:8080", False), ("", False), ("http://localhost:bad", False)])
@pytest.mark.parametrize("pid", ["pi-local", "another"])
def test_local_means_this_machine(atlas_env, url, ok, pid):
    entry = {"endpoint": url, **({} if pid == "pi-local" else {"harness": "pi", "executor": "pi", "isolation": "kernel_sandbox", "locality": "local"})}
    (atlas_env.config / "providers.yaml").write_text(dump_yaml({"schema_version": 1, "providers": {pid: entry}}))
    if ok:
        assert config.providers(atlas_env)[pid]["locality"] == "local"
    else:
        with pytest.raises(config.ConfigError, match="this machine"):
            config.providers(atlas_env)


def test_overlap_check_ignores_letter_case(tmp_path, monkeypatch):
    if not (REPO_ROOT.parent / REPO_ROOT.name.upper()).exists():
        pytest.skip("case-sensitive volume")
    monkeypatch.setenv("ATLAS_HOME", str(REPO_ROOT.parent / REPO_ROOT.name.upper()))
    with pytest.raises(PathError):
        AtlasPaths.from_env()


def test_longer_retention_needs_approval(atlas_env):
    (atlas_env.config / "policy.yaml").write_text(dump_yaml({"schema_version": 1, "results": {"retention_hours": 9999, "compact_bytes": 100}, "logs": {"retention_days": 1}}))
    p = config.policy(atlas_env)
    assert p["results"] == {"retention_hours": 72, "compact_bytes": 100} and p["logs"]["retention_days"] == 1
    assert p["ignored"] == ["results.retention_hours"]
