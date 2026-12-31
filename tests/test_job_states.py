"""One list of the ways a worker job can end, and the three records that speak of it agree."""
import re
from pathlib import Path

import pytest

from atlas_core import job_states, redact, contribution, runner
from atlas_core.sched import store

CORE = Path(job_states.__file__).parent


def test_every_ending_has_a_word_in_every_record():
    for state in job_states.FAILED:
        assert job_states.failed(state) and job_states.schedule_outcome(state) in store.TERMINAL
        assert job_states.ledger_status(state) != "succeeded"
    assert not job_states.failed("succeeded") and not any(job_states.failed(s) for s in job_states.ACTIVE)
    assert not set(job_states.ACTIVE) & set(job_states.ENDED)


@pytest.mark.parametrize("old,now", [("timed_out", "timeout"), ("TimedOut", "timeout"), ("canceled", "cancelled"), (None, ""), ("new thing", "new thing")])
def test_older_words_are_understood(old, now):
    assert job_states.canonical(old) == now


def test_a_time_limit_keeps_its_name_in_each_record():
    assert [job_states.canonical("timed_out"), job_states.schedule_outcome("timeout"), job_states.ledger_status("timeout")] == ["timeout", "timed_out", "timed_out"]
    assert job_states.ledger_status("lost") == "unknown"            # nobody saw how it ended: counted, not judged


def test_the_runner_writes_only_known_endings():
    source = (CORE / "runner.py").read_text(encoding="utf-8")
    line = re.search(r'^    status = (".*)$', source, re.M)[1]
    written = set(re.findall(r'"(\w+)"', line)) | set(re.findall(r'_close_job\(paths, [^,\n]+, "(\w+)"', source))
    assert written and written <= set(job_states.ENDED)


@pytest.mark.parametrize("ended,left", [("2020-01-01T00:00:00+00:00", False), ("2999-01-01T00:00:00+00:00", True), ("unreadable", True)])
def test_the_context_of_a_job_closed_for_a_dead_supervisor_is_freed_after_the_retention(atlas_env, ended, left):
    """Such a job has no result and no end of retention, and its context stayed for ever."""
    job = "j_" + "0" * 16
    (atlas_env.jobs / job / "context").mkdir(parents=True)
    runner.write_json(atlas_env.jobs / f"{job}.json", {"job_id": job, "status": "lost", "ended_at": ended})
    runner.prune_results(atlas_env)
    assert (atlas_env.jobs / job / "context").exists() is left


@pytest.mark.parametrize("value", ["AKIA" + "A" * 16, "gho_" + "a" * 24, "glpat-" + "a" * 24, "sk-" + "a" * 20, "Bearer " + "a" * 20,
                                   "-----BEGIN PRIVATE KEY-----\nabc"])
def test_the_ledger_refuses_every_credential_that_redaction_knows(tmp_path, value):
    """The ledger had a shorter list of its own: an AWS or GitLab key was stored."""
    with pytest.raises(contribution.ContributionError) as e:
        contribution.append_event(tmp_path, "p", {"event_type": "task_registered", "task_id": "t", "category": value})
    assert e.value.code == "sensitive_field"


def test_ordinary_prose_is_no_credential():
    assert not redact.holds_credential("basic functionality, bearer of bad news, the password: something")


def test_every_attempt_is_counted_under_exactly_one_ending():
    """An ending that nobody saw used to vanish from the report: submitted 3, ended 2."""
    from atlas_core import contribution
    words = ["succeeded", "failed", "error", "cancelled", "timeout", "blocked", "deferred", "interrupted", "lost", "a word of the future"]
    events = [{"event_type": "attempt_recorded", "task_id": "t", "attempt_id": f"a{i}", "process_status": w} for i, w in enumerate(words)]
    summary = contribution.summarize(events)
    ran = summary["execution"]
    ended = sum(n for k, n in ran.items() if k.startswith("processes_") or k in ("launches_blocked", "jobs_deferred"))
    assert ran["jobs_submitted"] == len(words) == ended
    assert ran["processes_unknown"] >= 1 and "unknown ending" in contribution.render_cli(summary)
