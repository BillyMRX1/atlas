"""Project registration: approval, audit trail, detection of direct edits."""
import pytest
import yaml

from atlas_core import api, policy, projects
from atlas_core.fsutil import dump_yaml

LOCAL = {"mode": "fixed_worker", "provider": "pi-local", "model": "example-local", "on_unavailable": "refuse"}


@pytest.fixture
def env(atlas_env, tmp_path):
    for d in ("a/deploy", "b", "c"):
        (tmp_path / d).mkdir(parents=True)
    f = atlas_env.config / "projects.yaml"
    f.write_text(f"""# header comment
schema_version: 1
projects:
  # about a
  - id: a
    path: "{tmp_path}/a"
    access: write
    worker_policy: {{mode: local_only}}   # inline
  # deployment is off limits
  - id: a-deploy
    path: "{tmp_path}/a/deploy"
    access: never
  - id: b
    path: "{tmp_path}/b"
    access: read_only
# trailing comment
""")
    atlas_env_dirs = tmp_path
    return atlas_env, f, atlas_env_dirs


def ok(plan, channel="gui"):
    return api.apply_change(plan["id"], channel=channel, reviewed_id=plan["id"])


def test_change_needs_reason_and_owner(env):
    with pytest.raises(api.AtlasError) as e:
        api.stage_project("b", access="write", requested_by="t")
    assert e.value.code == "reason_required"
    plan = api.stage_project("b", access="write", reason="needs edits", requested_by="t")
    assert plan["approval_reasons"] == ["EXPANDS 'b': access read_only -> write"]
    for ch in ("mcp", "cli"):
        with pytest.raises(api.AtlasError) as e:
            ok(plan, ch)
        assert e.value.code == "approval_required"
    assert yaml.safe_load(env[1].read_text())["projects"][2]["access"] == "read_only"


def test_audit_record_and_untouched_comments(env):
    before = env[1].read_text()
    ok(api.stage_project("b", access="never", worker_policy=LOCAL, reason="lock it down", requested_by="codex via mcp"))
    after = env[1].read_text()
    for c in ("# header comment", "# about a", "# inline", "# deployment is off limits", "# trailing comment"):
        assert c in after
    assert after.split("- id: b")[0] == before.split("- id: b")[0]
    r = api.project_history("b")[0]
    assert (r["requested_by"], r["reason"], r["decision"], r["approved_via"]) == ("codex via mcp", "lock it down", "applied", "gui")
    assert r["previous"]["access"] == "read_only" and r["new"]["access"] == "never" and r["approved_at"] and r["requested_at"]


def test_refused_requests_stay_visible(env):
    plan = api.stage_project("b", access="write", reason="wanted", requested_by="t")
    api.discard_change(plan["id"])
    assert api.project_history("b")[0]["decision"] == "discarded"


def test_register_and_remove(env):
    _, f, t = env
    plan = api.stage_project("c", path=str(t / "c"), access="write", reason="new project", requested_by="t")
    assert any("any authorized provider" in r for r in plan["approval_reasons"])
    ok(plan)
    assert policy.authorize_workspace(env[0], t / "c", need_write=True)[0]["id"] == "c"
    plan = api.stage_project_remove("a-deploy", reason="cleanup", requested_by="t")
    assert any("remove the 'never' rule" in r for r in plan["approval_reasons"])       # would expose it to project a


def test_baseline_refuses_direct_widening_but_allows_narrowing(env):
    paths, f, t = env
    auth = lambda d: policy.authorize_workspace(paths, t / d, need_write=False)     # noqa: E731
    ok(api.stage_project_baseline())
    assert auth("a")[0] and auth("b")[0]
    text = f.read_text()
    f.write_text(text.replace("access: read_only", "access: write"))
    assert auth("b")[0] is None and "outside the approval process" in auth("b")[1]
    f.write_text(text.replace("{mode: local_only}", "{mode: inherit}"))
    assert auth("a")[0] is None
    f.write_text(text.replace("access: write", "access: read_only"))
    assert auth("a")[0]["access"] == "read_only"
    d = yaml.safe_load(text)
    d["projects"] = [e for e in d["projects"] if e["id"] != "a-deploy"]
    f.write_text(dump_yaml(d))
    assert auth("a/deploy")[0] is None and "removed or moved outside" in auth("a/deploy")[1]
    assert auth("a")[0] is None, "a run in the outer folder would now reach the folder that was closed"
    f.write_text(dump_yaml({"schema_version": 1, "projects": d["projects"] + [{"id": "new", "path": str(t / "c"), "access": "write"}]}))
    assert auth("c")[0] is None


def test_approved_change_updates_the_baseline(env):
    paths, _, t = env
    ok(api.stage_project_baseline())
    ok(api.stage_project("b", access="write", reason="now approved", requested_by="t"))
    assert policy.authorize_workspace(paths, t / "b", need_write=True)[0]
    assert {p["approval"] for p in api.list_projects()["projects"]} == {"approved"}


@pytest.mark.parametrize("old,new,grows", [
    (None, LOCAL, False), (LOCAL, {"mode": "local_only"}, False), (LOCAL, {"mode": "inherit"}, True),
    ({"mode": "local_only"}, LOCAL, False), ({"mode": "direct_only"}, LOCAL, True), (LOCAL, {"mode": "direct_only"}, False),
    (LOCAL, {**LOCAL, "on_unavailable": "direct_leader"}, True),
    (LOCAL, {"mode": "approved_pool", "allowed_workers": ["pi-local:example-local", "codex:example-cloud"]}, True)])
def test_worker_policy_widening_is_recognised(atlas_env, tmp_path, old, new, grows):
    e = lambda wp: {"path": str(tmp_path), "access": "write", **({"worker_policy": wp} if wp else {})}     # noqa: E731
    assert bool(projects.expansions(atlas_env, e(old), e(new))) == grows


def test_delegated_worker_cannot_request(env, monkeypatch):
    monkeypatch.setenv("ATLAS_DELEGATION_DEPTH", "1")
    with pytest.raises(api.AtlasError) as e:
        api.stage_project("b", access="write", reason="let me in", requested_by="worker")
    assert e.value.code == "forbidden"


def test_protected_path_cannot_be_registered(env):
    paths, _, _ = env
    d = yaml.safe_load((paths.config / "policy.yaml").read_text())
    secret = paths.home / "guarded"
    secret.mkdir()
    d["protected_paths"] = [*d["protected_paths"], str(secret)]
    (paths.config / "policy.yaml").write_text(dump_yaml(d))
    with pytest.raises(api.AtlasError) as e:
        api.stage_project("x", path=str(secret), access="read_only", reason="please", requested_by="t")
    assert e.value.code == "forbidden"
