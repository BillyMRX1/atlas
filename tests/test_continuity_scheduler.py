"""Non-vacuous Scheduler + Continuity integration tests using real scheduler definitions & SQLite store."""
import time

from atlas_core import api
from sched_env import activate, command, due, env, sched  # noqa: F401
from test_runner import set_yaml


def _enable(s):
    set_yaml(s.paths.config / "policy.yaml", lambda d: d.update(continuity={"mode": "manual"}))


def test_scheduler_reconciles_active_interrupted_and_completed_unverified(sched):
    _enable(sched)
    # 1. Daily Repository Watch — active (running) + duplicate fire_key + alone=True guard
    sid_watch = activate(sched, command("daily-repo-watch", name="Daily Repository Watch"))
    x_watch = due(sched, sid_watch, key="watch-2026-12-26")
    assert x_watch is not None
    # Repeated trigger with same fire_key is idempotently rejected by Scheduler
    assert due(sched, sid_watch, key="watch-2026-12-26") is None
    fence = sched.store.claim(x_watch, "test-host", 60, 12345, "now", alone=True)
    assert fence is not None
    # A second execution of the same schedule cannot be claimed while alone=True
    x_watch_2 = due(sched, sid_watch, key="watch-2026-12-26-b")
    assert x_watch_2 is not None
    assert sched.store.claim(x_watch_2, "test-host", 60, 12346, "now", alone=True) is None

    # 2. Weekly research digest (inspired by weekly Islam Time research) — interrupted
    sid_digest = activate(sched, command("weekly-research-digest", name="Weekly Research Digest"))
    x_digest = due(sched, sid_digest, key="digest-2026-w52")
    fence_d = sched.store.claim(x_digest, "test-host", 60, 12347, "now")
    assert fence_d is not None
    assert sched.store.transition(x_digest, "interrupted", expect="running", actor="test", fence=fence_d, reason="simulated crash")

    # 3. Scheduled software review — completed_unverified
    sid_rev = activate(sched, command("scheduled-software-review", name="Scheduled Software Review"))
    x_rev = due(sched, sid_rev, key="rev-2026-12-26")
    fence_r = sched.store.claim(x_rev, "test-host", 60, 12348, "now")
    assert fence_r is not None
    assert sched.store.transition(x_rev, "completed_unverified", expect="running", actor="test", fence=fence_r, reason="no verifier")

    api.continuity_checkpoint(
        str(sched.proj), 0,
        {"objective": {"original": "Reconcile schedules", "current": "Reconcile schedules", "revision": 1}, "tasks": []},
        by="antigravity",
    )
    res = api.continuity_resume(str(sched.proj), caller="codex")
    sch = res["schedules"]
    assert sch["duplicate_schedule_risk"] is True
    assert sch["enforcement"] == "advisory_warning"
    active_ids = {r["execution_id"]: r for r in sch["active"]}
    assert x_watch in active_ids
    assert active_ids[x_watch]["schedule_id"] == "daily-repo-watch"
    assert active_ids[x_watch]["project"] == "proj"
    assert "command mark" in active_ids[x_watch]["task"]
    assert active_ids[x_watch]["would_duplicate"] is True
    assert any(r["execution_id"] == x_watch_2 and r["state"] == "queued" for r in sch["queued"])
    assert any(r["execution_id"] == x_digest and r["state"] == "interrupted" for r in sch["interrupted"])
    assert any(r["execution_id"] == x_rev and r["state"] == "completed_unverified" for r in sch["completed_unverified"])
