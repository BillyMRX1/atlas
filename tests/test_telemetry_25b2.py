"""telemetry regressions: ordinary execution records observable outcomes
automatically (refused launches, unsupervised cancellations, supervision failures), and the
ledger dedupes so a late duplicate can never double-count.
"""
import json
from types import SimpleNamespace

import pytest

from atlas_core import api, contribution as c
from atlas_core import api, runner

PROJECT = "telemetry-project"
JOB_ID = "j_" + "a" * 16


def _paths(tmp_path):
    return SimpleNamespace(logs=tmp_path / "logs", state=tmp_path / "state", jobs=tmp_path / "jobs")


def test_refused_launch_of_registered_task_is_recorded_as_blocked(atlas_env):
    paths = atlas_env
    with pytest.raises(api.AtlasError) as ei:
        runner._refuse(
            paths, "provider_unavailable", "no executor",
            provider="pi-local",
            _contribution_project=PROJECT,
            _contribution_assignment="task-1",
            _contribution_attribution={"task_id": "task-1", "revision": "r1"},
        )
    assert ei.value.code == "provider_unavailable"
    events = c.load_events(paths.state, PROJECT)
    assert len(events) == 1
    ev = events[0]
    assert ev["event_type"] == "attempt_recorded"
    assert ev["task_id"] == "task-1"
    assert ev["process_status"] == "blocked"
    assert ev["failure_category"] == "provider_unavailable"
    assert ev["local"] is True
    s = c.summarize(events)
    assert s["execution"]["launches_blocked"] == 1
    assert s["execution"]["processes_succeeded"] == 0


def test_refusal_without_task_binding_stays_out_of_the_ledger(tmp_path):
    paths = _paths(tmp_path)
    with pytest.raises(Exception):
        runner._refuse(paths, "workspace_unauthorized", "unauthorized", provider="codex")
    # no project/assignment context: honest refusal logging only, no phantom tasks
    assert not (tmp_path / "state" / "contribution").exists() or \
        c.load_events(tmp_path / "state", PROJECT) == []


def test_refusal_contribution_keys_never_leak_into_error_details(tmp_path):
    paths = _paths(tmp_path)
    with pytest.raises(Exception) as ei:
        runner._refuse(
            paths, "provider_unavailable", "no executor",
            _contribution_project=PROJECT, _contribution_assignment="task-1",
        )
    dumped = json.dumps(getattr(ei.value, "details", None) or {})
    assert "_contribution" not in dumped


def _write_job(paths, rec):
    paths.jobs.mkdir(parents=True, exist_ok=True)
    (paths.jobs / f"{rec['job_id']}.json").write_text(json.dumps(rec))


def test_unsupervised_cancellation_is_recorded(tmp_path):
    paths = _paths(tmp_path)
    _write_job(paths, {"job_id": JOB_ID, "status": "running", "project": PROJECT,
                       "provider": "pi-local", "contribution_parent": "loop-1"})
    rec = runner._close_job(paths, JOB_ID, "cancelled", "cancelled", "nobody was left to record a result")
    assert rec["status"] == "cancelled"
    events = c.load_events(tmp_path / "state", PROJECT)
    assert len(events) == 1
    assert events[0]["process_status"] == "cancelled"
    assert events[0]["task_id"] == "loop-1"  # bound to the contribution parent when present
    s = c.summarize(events)
    assert s["execution"]["processes_cancelled"] == 1


def test_close_job_twice_records_once_and_late_duplicate_does_not_double_count(tmp_path):
    paths = _paths(tmp_path)
    _write_job(paths, {"job_id": JOB_ID, "status": "running", "project": PROJECT, "provider": "pi-local"})
    runner._close_job(paths, JOB_ID, "failed", "supervisor_error", "supervision failed")
    # a supervisor result recorded moments later must never double-count the same job
    c.observe(tmp_path / "state", {"project": PROJECT, "job_id": JOB_ID, "provider": "pi-local",
                                   "status": "failed", "contribution_parent": None})
    events = c.load_events(tmp_path / "state", PROJECT)
    assert len(events) == 2  # both lines exist (append-only honesty)...
    s = c.summarize(events)
    assert s["execution"]["jobs_submitted"] == 1  # ...but the ledger counts the job once
    assert s["execution"]["total_retries"] == 0


def test_close_job_of_finished_job_records_nothing(tmp_path):
    paths = _paths(tmp_path)
    _write_job(paths, {"job_id": JOB_ID, "status": "succeeded", "project": PROJECT, "provider": "pi-local"})
    runner._close_job(paths, JOB_ID, "cancelled", "cancelled", "too late")
    assert c.load_events(tmp_path / "state", PROJECT) == []


def test_cli_contribution_record_and_summary_formats(atlas_env, tmp_path, capsys):
    """End-to-end CLI: record an event, then read it back as markdown, concise CLI report, or JSON."""
    from atlas_core import cli
    ev = tmp_path / "ev.json"
    ev.write_text(json.dumps({"event_type": "task_registered", "task_id": "t1",
                              "estimated_effort_weight": 2.0, "eligibility": "eligible"}))
    assert cli.main(["contribution", "record", "demo", str(ev)]) == 0
    capsys.readouterr()

    assert cli.main(["contribution", "summary", "demo", "--format", "cli"]) == 0
    text = capsys.readouterr().out
    assert "Contribution report" in text
    assert "%" not in text and "$" not in text

    assert cli.main(["contribution", "summary", "demo", "--format", "json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["execution"]["jobs_submitted"] == 0
    assert payload["coverage"]["unknown_external_work"] is True
    assert payload["E_whole_project_contribution"]["measurable"] is False

    assert cli.main(["contribution", "summary", "demo"]) == 0
    assert "Contribution summary" in capsys.readouterr().out