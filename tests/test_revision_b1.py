import json
from types import SimpleNamespace
import pytest
from atlas_core import verification as v, contribution as c, runner, verify_loop


def test_nested_types():
    assert not v.strict_equal({"x": [True]}, {"x": [1]})


@pytest.mark.parametrize("failed", [-1, False, 0.5])
def test_bad_counts(tmp_path, failed):
    (tmp_path / "r").write_text(json.dumps(dict(passed_count=4, failed=failed)))
    assert not v.check_tests(tmp_path, {"path": "r"})["ok"]


def test_account(tmp_path):
    event = c.observe(tmp_path, dict(project="p", provider="pi-local", duration_s=3, job_id="j1",
                                     task="private", contribution_parent="l1"))
    assert "private" not in json.dumps(event)
    assert c.ledger_path(tmp_path, "p").stat().st_mode & 0o777 == 0o600
    remote = dict(event, job_id="j2", local=False)
    report = c.summarize([event, event, remote])
    assert report["B_local_execution_time_s"] == 3
    assert report["A_jobs"]["local_attempts"] == 1
    assert report["A_jobs"]["total_retries"] == 1


@pytest.mark.parametrize("status,expiry,remain", [
    ("running", "2001-01-01T00:00:00Z", True),
    ("failed", "invalid", True),
    ("succeeded", "2001-01-01T00:00:00Z", False)])
def test_expiry(tmp_path, status, expiry, remain):
    job = "j_" + "a"*16
    ctx = tmp_path / job / "context"
    ctx.mkdir(parents=True)
    rec = tmp_path / (job+".json")
    rec.write_text(json.dumps(dict(job_id=job, status=status, ended_at="done", expires_at=expiry)))
    runner.prune_results(SimpleNamespace(jobs=tmp_path, results=tmp_path/"results"))
    assert ctx.exists() == remain and rec.exists()


@pytest.mark.parametrize("status", ["timeout", "failed", "cancelled"])
def test_failed_worker_no_replay(tmp_path, status):
    result = verify_loop.run_loop(tmp_path, agent="a", task="t", cwd=".", project_id="p",
        project_root=".", profile_id="p", profile={}, max_repairs=2,
        run_fn=lambda *a, **k: dict(status=status, job_id="j"), verify_fn=lambda *a: pytest.fail())
    assert result["stop_reason"] == "worker_failed" and len(result["attempts"]) == 1


def test_registration(tmp_path):
    with pytest.raises(c.ContributionError):
        c.registration(tmp_path, "p", "a")
    c.append_event(tmp_path, "p", dict(task_id="a", event_type="task_registered",
        revision="r", eligibility="eligible", estimated_effort_weight=3))
    attrs = c.registration(tmp_path, "p", "a")
    c.observe(tmp_path, dict(project="p", job_id="j1", attribution=attrs, provider="pi-local"))
    events = c.load_events(tmp_path, "p", revision="r")
    assert len(events) == 2 and events[1]["task_id"] == "a"


def test_fabricated_counts_alone(tmp_path):
    (tmp_path/"r").write_text('{"passed_count":1000,"failed":0}')
    result = v.verify_task_obj(tmp_path, dict(required_tests={"path":"r"}, process_exit=0))
    assert not result["ok"] and not result["independent_execution_verified"]


def test_no_checks_no_success(tmp_path):
    record = verify_loop.run_loop(tmp_path, agent="a", task="t", cwd=".", project_id="p",
        project_root=".", profile_id="p", profile={}, max_repairs=2,
        run_fn=lambda *a, **k: dict(status="succeeded", job_id="j"),
        verify_fn=lambda *a: dict(status="passed", steps=[]))
    assert record["stop_reason"] == "verification_unavailable"


def test_replay_guard(tmp_path):
    result = verify_loop.run_loop(tmp_path, agent="a", task="t", cwd=".", project_id="p",
        project_root=".", profile_id="p", profile={"external_action_uncertain":True}, max_repairs=2,
        run_fn=lambda *a, **k: dict(status="succeeded", job_id="j"),
        verify_fn=lambda *a: dict(status="failed", steps=[]))
    assert len(result["attempts"]) == 1 and not result["verdict"]["profile_passed"]


def test_interrupted_correction(tmp_path):
    def run(*args, **kw):
        if "Repair attempt" in args[1]:
            raise KeyboardInterrupt
        return dict(job_id="j", status="succeeded")
    with pytest.raises(KeyboardInterrupt):
        verify_loop.run_loop(tmp_path, agent="a", task="t", cwd=".", project_id="p",
            project_root=".", profile_id="p", profile={}, max_repairs=2, run_fn=run,
            verify_fn=lambda *a: dict(status="failed", steps=[]))
    record = json.loads(next((tmp_path/"loops").glob("*.json")).read_text())
    assert record["budget"]["external_action_uncertain"]
    assert record["pending_attempt"] == 1


def test_advisory_uses_live_provider(atlas_env, monkeypatch):
    from atlas_core import api, resolver
    monkeypatch.setattr(api._config, "providers", lambda p: {
        "pi-local": {"locality": "local", "delegation_authorized": True}})
    monkeypatch.setattr(resolver, "provider_live", lambda *args: {"state": "ready"})
    report = api.plan_delegation({"policy_mode": "local_preferred", "tasks": [{
        "task_id": "rules", "objective": "Test rules", "deliverable": "Rules.cs",
        "acceptance_criteria": ["compile"], "estimated_effort": 3, "local_eligibility": "eligible",
        "risk": "low", "execution_preference": "local_preferred"}]})
    assert not any(r["code"] == "local_unavailable" for r in report["recommendations"])
