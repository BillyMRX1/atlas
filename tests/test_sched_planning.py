"""Tests for core.atlas_core.sched.planning, written from its specification."""
from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone

import pytest

from atlas_core.sched.planning import (
    NEVER_RETRY, NOT_STARTED, ON_TIME, Planned, after_failure, final_state,
    give_up, merged_retry, overlap, plan_due, step_order,
)
from atlas_core.sched.triggers import Due

EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def due(key, epoch):
    """A Due whose unix time is `epoch` seconds after 1970."""
    return Due(key, EPOCH + timedelta(seconds=epoch))


def test_on_time_constant():
    assert ON_TIME == 120

def test_planned_is_frozen():
    p = Planned(due("a", 0), "queued", None)
    assert (p.due.key, p.state, p.reason) == ("a", "queued", None)
    with pytest.raises(FrozenInstanceError):
        p.state = "skipped"

def test_plan_due_empty():
    assert plan_due([], 1000, None) == []

def test_plan_due_on_time_all_queued_in_order():
    old, new = due("a", 900), due("b", 1000)
    assert plan_due([old, new], 1000, None) == [
        Planned(old, "queued", None), Planned(new, "queued", None)]

@pytest.mark.parametrize("age,expected", [(ON_TIME, "queued"), (ON_TIME + 1, "skipped")])
def test_plan_due_on_time_boundary(age, expected):
    d = due("a", 1000 - age)
    out = plan_due([d], 1000, {"policy": "skip"})
    reason = None if expected == "queued" else "1 missed run(s) skipped"
    assert out == [Planned(d, expected, reason)]

def test_plan_due_skip_policy_one_planned_for_all_skipped():
    old, mid, new = due("a", 100), due("b", 500), due("c", 990)
    assert plan_due([old, mid, new], 1000, {"policy": "skip"}) == [
        Planned(mid, "skipped", "2 missed run(s) skipped"), Planned(new, "queued", None)]

def test_plan_due_coalesce_is_default_policy():
    d1, d2, d3 = due("a", 100), due("b", 200), due("c", 300)
    assert plan_due([d1, d2, d3], 1000, None) == [
        Planned(d2, "skipped", "2 missed run(s) skipped"),
        Planned(d3, "queued", "catching up after 3 missed run(s)")]

def test_plan_due_coalesce_no_catchup_when_on_time_exists():
    missed, fresh = due("a", 100), due("b", 950)
    assert plan_due([missed, fresh], 1000, {"policy": "coalesce"}) == [
        Planned(missed, "skipped", "1 missed run(s) skipped"), Planned(fresh, "queued", None)]

@pytest.mark.parametrize("age,queued", [(600, True), (601, False)])
def test_plan_due_coalesce_window(age, queued):
    d = due("a", 1000 - age)
    out = plan_due([d], 1000, {"policy": "coalesce", "catchup_window_seconds": 600})
    if queued:
        assert out == [Planned(d, "queued", "catching up after 1 missed run(s)")]
    else:
        assert out == [Planned(d, "skipped", "1 missed run(s) skipped")]

def test_plan_due_run_all_defaults():
    dues = [due(f"d{i}", 800 + 10 * i) for i in range(5)]
    assert plan_due(dues, 1000, {"policy": "run_all"}) == [
        Planned(dues[1], "skipped", "2 missed run(s) skipped"),
        Planned(dues[2], "queued", "late run"),
        Planned(dues[3], "queued", "late run"),
        Planned(dues[4], "queued", "late run")]

def test_plan_due_run_all_respects_window_and_max():
    old, d1, d2 = due("a", 0), due("b", 810), due("c", 860)
    missed = {"policy": "run_all", "catchup_window_seconds": 200, "max_catchup_runs": 1}
    assert plan_due([old, d1, d2], 1000, missed) == [
        Planned(d1, "skipped", "2 missed run(s) skipped"), Planned(d2, "queued", "late run")]

@pytest.mark.parametrize("policy,active,pending,action,reason", [
    ("allow", 0, 0, "queue", None),
    ("allow", 3, 3, "queue", None),
    ("skip", 0, 0, "queue", None),
    ("skip", 1, 0, "skip", "the previous run has not finished"),
    ("skip", 0, 1, "skip", "the previous run has not finished"),
    ("queue_one", 0, 0, "queue", None),
    ("queue_one", 1, 0, "queue", None),
    ("queue_one", 0, 1, "skip", "one run is already waiting"),
    ("cancel_previous", 0, 0, "queue", None),
    ("cancel_previous", 1, 0, "cancel_and_queue", None),
])
def test_overlap(policy, active, pending, action, reason):
    assert overlap(policy, active=active, pending=pending) == (action, reason)

def test_overlap_unknown_policy_raises():
    with pytest.raises(ValueError):
        overlap("somehow", active=0, pending=0)

def test_never_retry_membership():
    expected = {"auth", "model_unavailable", "model_mismatch", "configuration_changed",
                "workspace_unauthorized", "agent_scope_denied", "not_invokable",
                "worker_policy_denied", "delegation_unauthorized", "isolation_unavailable",
                "depth_exceeded", "approval_required", "invalid", "check_failed_setup", "cancelled",
                "input_refused"}
    assert isinstance(NEVER_RETRY, frozenset)
    assert set(NEVER_RETRY) == expected
    assert "timeout" not in NEVER_RETRY

def test_not_started_maps_to_waiting():
    assert set(NOT_STARTED) == {"concurrency_limit", "resource_held", "resource_busy",
                                "project_busy", "provider_unavailable",
                                "coordination_unavailable"}
    assert set(NOT_STARTED.values()) == {"waiting_resources"}

def test_after_failure_not_started_waits():
    n = after_failure("concurrency_limit", attempt=2, retry=None, now=1000)
    assert (n.action, n.state, n.not_before) == ("wait", "waiting_resources", 1030)
    assert isinstance(n.reason, str) and n.reason

@pytest.mark.parametrize("category", ["auth", "cancelled", "invalid"])
def test_after_failure_never_retry_stops(category):
    n = after_failure(category, attempt=1,
                      retry={"max_attempts": 5, "idempotent": True}, now=1000)
    assert n.action == "stop"

def test_after_failure_retry_first_attempt():
    retry = {"max_attempts": 3, "backoff_seconds": 60, "backoff_factor": 2, "idempotent": True}
    n = after_failure("timeout", attempt=1, retry=retry, now=1000)
    assert (n.action, n.state, n.not_before) == ("retry", "queued", 1060)

def test_after_failure_backoff_grows_per_attempt():
    retry = {"max_attempts": 5, "backoff_seconds": 60, "backoff_factor": 2, "idempotent": True}
    assert after_failure("timeout", attempt=3, retry=retry, now=1000).not_before == 1240

def test_after_failure_attempts_exhausted_stops():
    n = after_failure("timeout", attempt=3,
                      retry={"max_attempts": 3, "idempotent": True}, now=1000)
    assert n.action == "stop"

def test_after_failure_default_max_attempts_is_one():
    assert after_failure("timeout", attempt=1, retry=None, now=1000).action == "stop"

def test_after_failure_not_idempotent_stops():
    n = after_failure("timeout", attempt=1,
                      retry={"max_attempts": 3, "idempotent": False}, now=1000)
    assert n.action == "stop"
    assert isinstance(n.reason, str) and n.reason

def test_after_failure_read_only_local_retries_without_idempotent():
    n = after_failure("timeout", attempt=1, retry={"max_attempts": 2, "idempotent": False},
                      now=1000, read_only_local=True)
    assert (n.action, n.state) == ("retry", "queued")

def test_after_failure_default_backoff_is_60_seconds():
    n = after_failure("timeout", attempt=1,
                      retry={"max_attempts": 2, "idempotent": True}, now=0)
    assert n.not_before == 60

def test_after_failure_never_more_than_six_hours_away():
    retry = {"max_attempts": 5, "backoff_seconds": 3600, "backoff_factor": 4,
             "idempotent": True}
    assert after_failure("timeout", attempt=4, retry=retry, now=0).not_before == 6 * 3600

def test_merged_retry_step_keys_win():
    definition = {"retry": {"max_attempts": 3, "backoff_seconds": 60, "backoff_factor": 2}}
    assert merged_retry(definition, {"retry": {"max_attempts": 5}}) == {
        "max_attempts": 5, "backoff_seconds": 60, "backoff_factor": 2}

def test_merged_retry_empty_is_empty():
    assert merged_retry({}, {}) == {}

@pytest.mark.parametrize("outcomes,expected", [
    (["succeeded", "succeeded"], "succeeded"),
    ([], "failed"),
    (["skipped", "skipped"], "failed"),
    (["cancelled", "failed", "timed_out"], "cancelled"),
    (["timed_out", "interrupted", "failed"], "timed_out"),
    (["interrupted", "failed"], "interrupted"),
    (["failed", "completed_unverified", "succeeded"], "failed"),
    (["completed_unverified", "succeeded"], "completed_unverified"),
])
def test_final_state_priority(outcomes, expected):
    assert final_state(outcomes) == expected

def test_step_order_first_step_runs():
    work = [{"id": "a"}, {"id": "b"}]
    assert step_order(work, {}) == (work[0], [])

def test_step_order_next_runs_after_previous_succeeded():
    work = [{"id": "a"}, {"id": "b"}]
    assert step_order(work, {"a": "succeeded"}) == (work[1], [])

def test_step_order_failure_skips_the_rest_of_the_chain():
    work = [{"id": "a"}, {"id": "b"}, {"id": "c"}]
    assert step_order(work, {"a": "failed"}) == (None, ["b", "c"])

@pytest.mark.parametrize("outcome", ["succeeded", "completed_unverified"])
def test_step_order_needs_good_outcome_runs(outcome):
    work = [{"id": "a"}, {"id": "b", "needs": ["a"]}]
    assert step_order(work, {"a": outcome}) == (work[1], [])

def test_step_order_needs_failed_skips():
    work = [{"id": "a"}, {"id": "b", "needs": ["a"]}]
    assert step_order(work, {"a": "failed"}) == (None, ["b"])

def test_step_order_needs_skipped_step_skips_it_too():
    work = [{"id": "a"}, {"id": "b"}, {"id": "c", "needs": ["b"]}]
    assert step_order(work, {"a": "failed"}) == (None, ["b", "c"])

def test_step_order_never_repeats_a_finished_step():
    work = [{"id": "a"}, {"id": "b", "needs": ["a"]}, {"id": "c", "needs": ["a"]}]
    assert step_order(work, {"a": "succeeded", "b": "failed"}) == (work[2], [])
    assert step_order(work, {"a": "succeeded", "b": "failed", "c": "succeeded"}) == (None, [])

@pytest.mark.parametrize("now,deadline,expected", [
    (100, 99, True), (50, 100, False), (100, None, False),
])
def test_give_up(now, deadline, expected):
    assert give_up(now, deadline) is expected
