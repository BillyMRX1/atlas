"""Focused regression tests for configurable worker execution policies."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from atlas_core import api, gateway, resolver, runner, worker_policy
from atlas_core.api import AtlasError
from atlas_core.fsutil import dump_yaml


def _init_project(atlas_env, name="demo", access="write", wp=None):
    proj = atlas_env.root.parent / name
    proj.mkdir(exist_ok=True)
    entry = {"id": name, "path": str(proj), "access": access}
    if wp is not None:
        entry["worker_policy"] = wp
    (atlas_env.config / "projects.yaml").write_text(
        dump_yaml({"schema_version": 1, "projects": [entry]})
    )
    return proj


def test_default_inherits_caller(atlas_env):
    res = resolver.resolve(atlas_env, caller="antigravity", mode="run")
    assert res["ok"] is True
    assert res["provider"] == "antigravity"
    assert res["model"] == "inherit"
    assert res["worker_policy"]["mode"] == "inherit"
    assert res["worker_policy"]["scope"] == "default"


def test_session_fixed_worker_enforced_and_blocks_other_providers(atlas_env):
    out = api.set_worker_policy(
        {"mode": "fixed_worker", "provider": "pi-local", "model": "example-local", "on_unavailable": "ask_leader"},
        caller="antigravity",
    )
    assert out["policy"]["mode"] == "fixed_worker"
    assert out["policy"]["provider"] == "pi-local"
    assert out["policy"]["model"] == "example-local"

    # Omitting provider/model automatically selects the fixed worker
    res = api.resolve(caller="antigravity", mode="run")
    assert res["ok"] is True
    assert res["provider"] == "pi-local"
    assert res["model"] == "example-local"
    assert res["provider_source"] == "worker_policy:session:antigravity"
    assert res["fallback_action"] == "ask_leader"

    # Attempting to route to a different provider is refused (no silent switch)
    bad = api.resolve(caller="antigravity", provider="codex", mode="run")
    assert bad["ok"] is False
    assert bad["errors"][0]["code"] == "worker_policy_denied"

    # Load mode still uses the leader session cleanly
    load_res = api.resolve(caller="antigravity", mode="load")
    assert load_res["ok"] is True

    # Clearing restores normal inheritance
    api.clear_worker_policy(caller="antigravity")
    after = api.resolve(caller="antigravity", mode="run")
    assert after["provider"] == "antigravity"
    assert after["worker_policy"]["mode"] == "inherit"


def test_local_only_and_approved_pool_and_direct_only(atlas_env):
    # local_only
    api.set_worker_policy({"mode": "local_only", "on_unavailable": "direct_leader"}, caller="antigravity")
    res = api.resolve(caller="antigravity", mode="run")
    assert res["ok"] is True
    assert res["provider"] == "pi-local"
    assert res["model"] == "example-local"
    assert res["fallback_action"] == "direct_leader"
    cloud = api.resolve(caller="antigravity", provider="codex", mode="run")
    assert cloud["ok"] is False
    assert cloud["errors"][0]["code"] == "worker_policy_denied"

    # approved_pool
    api.set_worker_policy(
        {"mode": "approved_pool", "allowed_workers": ["pi-local:example-local"]},
        caller="antigravity",
    )
    ok_pool = api.resolve(caller="antigravity", mode="run")
    assert ok_pool["ok"] is True
    assert ok_pool["provider"] == "pi-local"
    assert ok_pool["model"] == "example-local"
    bad_pool = api.resolve(caller="antigravity", provider="codex", mode="run")
    assert bad_pool["ok"] is False
    assert bad_pool["errors"][0]["code"] == "worker_policy_denied"

    # direct_only refuses run, allows load
    api.set_worker_policy({"mode": "direct_only"}, caller="antigravity")
    d_run = api.resolve(caller="antigravity", mode="run")
    assert d_run["ok"] is False
    assert d_run["errors"][0]["code"] == "worker_policy_denied"
    d_load = api.resolve(caller="antigravity", mode="load")
    assert d_load["ok"] is True


def test_scope_precedence_task_over_session_over_project(atlas_env):
    proj = _init_project(
        atlas_env,
        "game",
        access="write",
        wp={"mode": "fixed_worker", "provider": "pi-local", "model": "example-local", "on_unavailable": "refuse"},
    )
    # Project policy applies when no session policy is set
    r_proj = api.resolve(caller="antigravity", cwd=str(proj), mode="run")
    assert r_proj["ok"] is True
    assert r_proj["provider"] == "pi-local"
    assert r_proj["worker_policy"]["scope"] == "project"
    assert r_proj["worker_policy"]["source"] == "project:game"

    # Session policy overrides project policy
    api.set_worker_policy({"mode": "direct_only"}, caller="antigravity")
    r_sess = api.resolve(caller="antigravity", cwd=str(proj), mode="run")
    assert r_sess["ok"] is False
    assert r_sess["worker_policy"]["scope"] == "session"

    # Task policy overrides session policy
    r_task = api.resolve(
        caller="antigravity",
        cwd=str(proj),
        mode="run",
        worker_policy={"mode": "fixed_worker", "provider": "pi-local", "model": "example-local"},
    )
    assert r_task["ok"] is True
    assert r_task["worker_policy"]["scope"] == "task"
    assert r_task["provider"] == "pi-local"


def test_workers_cannot_modify_worker_policy(atlas_env, monkeypatch):
    monkeypatch.setenv("ATLAS_DELEGATION_DEPTH", "1")
    with pytest.raises(AtlasError) as exc:
        api.set_worker_policy({"mode": "local_only"}, caller="antigravity")
    assert exc.value.code == "forbidden"

    with pytest.raises(AtlasError) as exc2:
        api.clear_worker_policy(caller="antigravity")
    assert exc2.value.code == "forbidden"

    # Gateway classification ensures --agent workers cannot call atlas_set_worker_policy
    assert gateway.ATLAS_TOOL_EFFECTS["atlas_set_worker_policy"] == "write"
    assert gateway.ATLAS_TOOL_EFFECTS["atlas_worker_policy"] == "read"


def test_dynamic_provider_validation_and_project_auth_preserved(atlas_env):
    with pytest.raises(AtlasError) as exc:
        api.set_worker_policy({"mode": "fixed_worker", "provider": "nonexistent"}, caller="antigravity")
    assert exc.value.code == "unknown_provider"

    with pytest.raises(AtlasError) as exc2:
        api.set_worker_policy({"mode": "fixed_worker", "provider": "pi-local", "model": "not-a-model"}, caller="antigravity")
    assert exc2.value.code == "unknown_model"

    # Setting a session policy never bypasses project authorization
    api.set_worker_policy({"mode": "fixed_worker", "provider": "pi-local", "model": "example-local"}, caller="antigravity")
    unauth = atlas_env.root.parent / "unauth_dir"
    unauth.mkdir(exist_ok=True)
    with pytest.raises(AtlasError) as exc3:
        runner.start(atlas_env, agent=None, task="hello", cwd=str(unauth), caller="antigravity")
    assert exc3.value.code == "workspace_unauthorized"


def test_status_and_cli_expose_worker_policy(atlas_env):
    api.set_worker_policy(
        {"mode": "fixed_worker", "provider": "pi-local", "model": "example-local", "on_unavailable": "ask_leader"},
        caller="antigravity",
    )
    st = api.status()
    assert "worker_policy" in st
    assert "antigravity" in st["worker_policy"]["sessions"]
    assert st["worker_policy"]["sessions"]["antigravity"]["model"] == "example-local"
