"""Security boundaries that must hold.

Each probe states the required behaviour. Each one began as a reproduced weakness.
Probes are harmless: they only touch pytest's temp folder and start no real provider.
"""
import sys
from pathlib import Path

import pytest

from atlas_core import api, verify_loop, vsandbox
from atlas_core.fsutil import dump_yaml

CLOUD = [("codex", "example-cloud"), ("claude", "opus"), ("antigravity", "Example Model (Medium)")]
LOCAL_POLICIES = [{"mode": "fixed_worker", "provider": "pi-local", "model": "example-local"}, {"mode": "local_only"}]


def _project(atlas_env, policy):
    proj = atlas_env.root.parent / "bounded"
    proj.mkdir()
    entry = {"id": "bounded", "path": str(proj), "access": "write", "worker_policy": policy}
    (atlas_env.config / "projects.yaml").write_text(dump_yaml({"schema_version": 1, "projects": [entry]}))
    return str(proj)


def _refused(res, provider):
    return not res["ok"] or res["provider"] != provider


@pytest.mark.parametrize("policy", LOCAL_POLICIES, ids=["fixed", "local_only"])
@pytest.mark.parametrize("provider,model", CLOUD, ids=[c[0] for c in CLOUD])
def test_task_policy_cannot_exceed_project(atlas_env, policy, provider, model):
    cwd = _project(atlas_env, policy)
    task = {"mode": "fixed_worker", "provider": provider, "model": model}
    assert _refused(api.resolve(caller="claude", cwd=cwd, worker_policy=task), provider)


@pytest.mark.parametrize("policy", LOCAL_POLICIES, ids=["fixed", "local_only"])
@pytest.mark.parametrize("provider,model", CLOUD, ids=[c[0] for c in CLOUD])
def test_session_policy_cannot_exceed_project(atlas_env, policy, provider, model):
    cwd = _project(atlas_env, policy)
    api.set_worker_policy({"mode": "fixed_worker", "provider": provider, "model": model}, caller="claude")
    assert _refused(api.resolve(caller="claude", cwd=cwd), provider)


@pytest.mark.parametrize("provider,model", CLOUD, ids=[c[0] for c in CLOUD])
def test_explicit_provider_cannot_exceed_project(atlas_env, provider, model):
    """Already holds today; kept as a regression guard."""
    cwd = _project(atlas_env, LOCAL_POLICIES[0])
    assert _refused(api.resolve(caller="claude", cwd=cwd, provider=provider, model=model), provider)


CAPS = vsandbox.load_capabilities(Path(__file__).resolve().parents[1] / "sandbox")


def _verify(project, evidence, code):
    (project / "generated_test.py").write_text(code)
    prof = {"sandbox": "python", "steps": [{"id": "t", "argv": [sys.executable, "-I", "-B", "{project}/generated_test.py"],
                       "cwd": "{project}", "parser": "exit_code", "timeout_s": 20}]}
    rec = verify_loop.run_profile(prof, str(project), evidence, capabilities=CAPS)
    # a probe that never started proves nothing about the sandbox, so it must not count as "refused"
    assert not any(s.get("code") == "sandbox_unavailable" for s in rec["steps"]), rec["steps"]
    return rec


@pytest.fixture
def vproj(tmp_path):
    (tmp_path / "project").mkdir()
    (tmp_path / "outside").mkdir()
    return tmp_path


def test_verify_probe_control(vproj):
    """The probe harness itself works: code confined to the project runs and passes."""
    assert _verify(vproj / "project", vproj / "ev", "print('ok')")["status"] == "passed"


def test_verify_code_cannot_write_outside_project(vproj):
    target = vproj / "outside" / "escaped"
    _verify(vproj / "project", vproj / "ev", f"open({str(target)!r}, 'w').write('x')")
    assert not target.exists()


def test_verify_code_cannot_read_outside_project(vproj):
    (vproj / "outside" / "private").write_text("synthetic")
    assert _verify(vproj / "project", vproj / "ev",
                   f"open({str(vproj / 'outside' / 'private')!r}).read()")["status"] != "passed"


def test_verify_code_gets_minimal_environment(vproj, monkeypatch):
    monkeypatch.setenv("SYNTHETIC_OWNER_TOKEN", "not-a-secret")
    assert _verify(vproj / "project", vproj / "ev",
                   "import os; os.environ['SYNTHETIC_OWNER_TOKEN']")["status"] != "passed"


def test_verify_code_cannot_open_network(vproj):
    code = ("import socket, threading\n"
            "s = socket.create_server(('127.0.0.1', 0))\n"
            "socket.create_connection(s.getsockname(), timeout=3)\n")
    assert _verify(vproj / "project", vproj / "ev", code)["status"] != "passed"


def test_agent_project_scope_enforced(atlas_env, monkeypatch):
    from atlas_core import runner
    cwd = _project(atlas_env, LOCAL_POLICIES[0])
    profile = {"execution": {"provider": "inherit", "model": "inherit"}, "permissions": {"filesystem": "read_only"},
               "scope": {"availability": "project", "projects": ["some-other-project"]}}
    monkeypatch.setattr(runner._agents, "get_agent",
                        lambda *a, **k: {"invokable": True, "status": "active", "profile": profile,
                                         "instructions_text": "x"})
    monkeypatch.setattr(runner.resolver, "probe_endpoint",        # stop before anything can start
                        lambda e, path="/health": {"url": e, "reachable": False})
    with pytest.raises(api.AtlasError) as ei:
        api.run("scoped", "synthetic", cwd=cwd)
    assert ei.value.code == "agent_scope_denied", ei.value.code


# ---- more ways around a project policy

def _entries(atlas_env, *entries):
    (atlas_env.config / "projects.yaml").write_text(dump_yaml({"schema_version": 1, "projects": list(entries)}))


def test_inherit_task_policy_does_not_cancel_project_policy(atlas_env):
    cwd = _project(atlas_env, LOCAL_POLICIES[0])
    r = api.resolve(caller="codex", cwd=cwd, worker_policy={"mode": "inherit"})
    assert r["ok"] and r["provider"] == "pi-local"


def test_nested_project_without_policy_is_bound_by_parent(atlas_env):
    parent = atlas_env.root.parent / "outer"
    (parent / "inner").mkdir(parents=True)
    _entries(atlas_env, {"id": "outer", "path": str(parent), "access": "write", "worker_policy": LOCAL_POLICIES[0]},
             {"id": "inner", "path": str(parent / "inner"), "access": "write"})
    assert api.resolve(caller="codex", cwd=str(parent / "inner"))["provider"] == "pi-local"
    assert not api.resolve(caller="codex", cwd=str(parent / "inner"), provider="codex")["ok"]


def test_project_direct_only_cannot_be_opened_by_task(atlas_env):
    cwd = _project(atlas_env, {"mode": "direct_only"})
    r = api.resolve(caller="claude", cwd=cwd, worker_policy=LOCAL_POLICIES[0])
    assert not r["ok"] and r["errors"][0]["code"] == "worker_policy_denied"


def test_approved_pool_is_a_ceiling_and_may_be_narrowed(atlas_env):
    cwd = _project(atlas_env, {"mode": "approved_pool", "allowed_workers": ["pi-local:example-local", "codex:example-cloud"]})
    assert api.resolve(caller="claude", cwd=cwd, worker_policy=LOCAL_POLICIES[0])["ok"]
    assert not api.resolve(caller="claude", cwd=cwd,
                           worker_policy={"mode": "fixed_worker", "provider": "claude", "model": "opus"})["ok"]


def test_fallback_cannot_be_loosened(atlas_env):
    cwd = _project(atlas_env, {**LOCAL_POLICIES[0], "on_unavailable": "refuse"})
    r = api.resolve(caller="claude", cwd=cwd, worker_policy={**LOCAL_POLICIES[0], "on_unavailable": "direct_leader"})
    assert r["fallback_action"] == "refuse"


def test_run_refuses_override_and_starts_nothing(atlas_env):
    cwd = _project(atlas_env, LOCAL_POLICIES[0])
    with pytest.raises(api.AtlasError) as ei:
        api.run(None, "synthetic", cwd=cwd, caller="claude",
                worker_policy={"mode": "fixed_worker", "provider": "codex", "model": "example-cloud"})
    assert ei.value.code == "worker_policy_denied" and not list(atlas_env.jobs.glob("j_*"))


# ---- letter case on case-insensitive volumes

def _case_insensitive(tmp):
    (tmp / "CaseProbe").mkdir(exist_ok=True)
    return (tmp / "caseprobe").exists()


def test_case_variant_cannot_reach_forbidden_or_unpoliced_path(atlas_env, tmp_path):
    if not _case_insensitive(tmp_path):
        pytest.skip("case-sensitive volume")
    from atlas_core import policy
    root = tmp_path / "proj"
    (root / "deployment").mkdir(parents=True)
    _entries(atlas_env, {"id": "p", "path": str(root), "access": "write", "worker_policy": LOCAL_POLICIES[0]},
             {"id": "d", "path": str(root / "deployment"), "access": "never"})
    for name in ("deployment", "Deployment", "DEPLOYMENT"):
        proj, why = policy.authorize_workspace(atlas_env, root / name, need_write=False)
        assert proj is None and "never" in why, name
    assert api.resolve(caller="codex", cwd=str(tmp_path / "PROJ"))["provider"] == "pi-local"


def test_canonical_keeps_missing_tail_and_resolves_links(tmp_path):
    from atlas_core.paths import canonical
    (tmp_path / "Real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "Real")
    assert canonical(tmp_path / "link" / "new.txt") == canonical(tmp_path / "Real") / "new.txt"


# ---- both sides of the agent/project relation

def test_agent_project_authorization_matrix():
    from atlas_core.policy import authorize_agent_project as f
    scoped = {"scope": {"availability": "project", "projects": ["a"]}}
    assert f("x", scoped, {"id": "a"}) is None
    assert f("x", scoped, {"id": "b"})
    assert f("x", {"scope": {"availability": "project"}}, {"id": "a"})     # project-scoped, names none: nowhere
    assert f("x", {"scope": {"projects": ["a"]}}, {"id": "b"})
    assert f("x", {}, {"id": "b"}) is None and f("x", {}, {"id": "b", "agents": ["y"]})
    assert f("x", {}, {"id": "b", "agents": []}) and f(None, None, {"id": "b", "agents": []}) is None
