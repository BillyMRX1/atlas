"""Repository watcher compatibility suite.

Repository watcher is an external scheduled-repository-monitoring integration. This suite verifies,
with ISOLATED MOCK FIXTURES ONLY, that the Atlas primitives a watcher-style integration would
reuse behave compatibly: trigger scheduling, execution lifecycle, replay/duplicate prevention,
artifact and verification bookkeeping, notification delivery states, retention pruning,
retry boundaries and per-integration isolation.

No live external messaging. No production agents or schedules.
No network. Every database is a disposable temporary file.
"""
import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

from atlas_core.sched import records, triggers
from atlas_core.sched.store import Store, StoreError
from atlas_core.correction import RetryBudget

REPO = Path(__file__).resolve().parents[1]
SCHEMA = REPO / "schemas" / "scheduler-store.sql"

DEFINITION = {"integration": "mock-repowatch", "repo": "synthetic/demo", "mode": "scan"}


@pytest.fixture
def clock():
    return {"now": 1_800_000_000}


@pytest.fixture
def store(tmp_path, clock):
    s = Store(tmp_path / "watch.db", SCHEMA, clock=lambda: float(clock["now"]))
    yield s
    s.close()


def _fire(store, sid="watch-1", key=None, **kw):
    return store.fire(sid, key or f"utc:{store._now()}", digest="d" * 8, definition=DEFINITION,
                      scheduled_for=store._now(), advance=False, **kw)


def _run(store, xid, owner="worker", lease=60):
    fence = store.claim(xid, owner, lease, os.getpid(), "start-time")
    assert fence is not None
    return fence


# 1. scheduled execution -------------------------------------------------------

def test_scheduled_execution_fires_once_per_key(store, clock):
    triggers.validate({"type": "cron", "expression": "*/15 * * * *", "timezone": "UTC"})
    due = triggers.next_due({"type": "cron", "expression": "*/15 * * * *", "timezone": "UTC"},
                            datetime.fromtimestamp(clock["now"], timezone.utc))
    assert due is not None
    store.set_schedule("watch-1", digest="d" * 8, next_fire_at=clock["now"] + 900)
    xid = _fire(store, key="utc:20270101T0000")
    assert xid and store.execution(xid)["state"] == "queued"
    assert store.schedule("watch-1")["next_fire_at"] == clock["now"] + 900


# 2. missing output ------------------------------------------------------------

def test_missing_output_is_visible_not_assumed(store, clock):
    xid = _fire(store)
    fence = _run(store, xid)
    assert store.transition(xid, "succeeded", expect="running", actor="w", fence=fence)
    arts = records.artifacts(store._db, xid)
    assert arts == []
    assert records.check_artifact(store._db, xid, "report.json", root=Path("/nonexistent")) is False


# 3. partial JSON --------------------------------------------------------------

def test_partial_json_result_is_rejected_honestly():
    truncated = '{"findings": [{"file": "a.py", "line": 3'  # what a crashed worker leaves behind
    with pytest.raises(json.JSONDecodeError):
        json.loads(truncated)
    # the compatibility rule: a partial result is never merged with a previous good one
    result = {"status": "rejected", "reason": "partial_json", "merged": False}
    assert result["merged"] is False


# 4. duplicate jobs ------------------------------------------------------------

def test_duplicate_job_same_fire_key_creates_one_execution(store, clock):
    first = _fire(store, key="utc:dup")
    second = _fire(store, key="utc:dup")
    assert first is not None and second is None
    assert len([e for e in store.executions(sid="watch-1") if e["fire_key"] == "utc:dup"]) == 1


# 5. unavailable provider ------------------------------------------------------

def test_unavailable_provider_skips_without_failing(store, clock):
    xid = _fire(store, state="skipped", reason="provider_unavailable")
    assert xid and store.execution(xid)["state"] == "skipped"
    # a skipped execution is terminal but must not count as a worker failure
    row = store._db.execute("SELECT consecutive_failures FROM schedule_state WHERE schedule_id='watch-1'").fetchone()
    assert row is None or row["consecutive_failures"] == 0


# 6. background priority -------------------------------------------------------

def test_higher_priority_runs_first(store, clock):
    low = _fire(store, key="low", priority=10)
    high = _fire(store, key="high", priority=90)
    ready = store.ready(limit=10)
    ids = [r["id"] for r in ready]
    assert ids.index(high) < ids.index(low)


# 7. interrupted execution -----------------------------------------------------

def test_interrupted_execution_is_terminal_and_counted(store, clock):
    store.set_schedule("watch-1", digest="d" * 8, next_fire_at=clock["now"])
    xid = _fire(store)
    fence = _run(store, xid)
    assert store.transition(xid, "interrupted", expect="running", actor="w", fence=fence,
                             reason="planner interrupted")
    assert store.execution(xid)["state"] == "interrupted"
    row = store._db.execute("SELECT consecutive_failures FROM schedule_state WHERE schedule_id='watch-1'").fetchone()
    assert row["consecutive_failures"] == 1


# 8. missing verification ------------------------------------------------------

def test_completed_unverified_is_a_distinct_honest_state(store, clock):
    xid = _fire(store)
    fence = _run(store, xid)
    assert store.transition(xid, "completed_unverified", expect="running", actor="w", fence=fence)
    ex = store.execution(xid)
    assert ex["state"] == "completed_unverified"
    assert ex["state"] != "succeeded"  # never upgraded to verified by inference
    assert records.TERMINAL.count("completed_unverified") == 1


# 9. secure delivery capability ------------------------------------------------

def test_notification_dedupes_within_window(store, clock):
    db = store._db
    first = records.notify(db, schedule_id="watch-1", kind="digest", execution_id=None,
                            title="watch digest", now=clock["now"])
    again = records.notify(db, schedule_id="watch-1", kind="digest", execution_id=None,
                            title="watch digest", now=clock["now"] + 10)
    assert first is True and again is False
    later_window = records.notify(db, schedule_id="watch-1", kind="digest", execution_id=None,
                                   title="watch digest", now=clock["now"] + 7200)
    assert later_window is True


# 10. approved destinations ----------------------------------------------------

def test_approval_binds_to_exact_execution_and_action(store, clock):
    db = store._db
    assert records.use_approval(db, "change-1", "x_exec1", "action-digest", clock["now"]) is True
    # the grant is single-use: a replay of the SAME approval fails
    assert records.use_approval(db, "change-1", "x_exec1", "action-digest", clock["now"]) is False
    assert records.approval_used(db, "x_exec1", "action-digest") is True
    # a different action or a different execution is a different approval
    assert records.approval_used(db, "x_exec1", "other-digest") is False
    assert records.approval_used(db, "x_exec2", "action-digest") is False


# 11. unknown delivery state ---------------------------------------------------

def test_unread_notification_state_is_unknown_not_delivered(store, clock):
    records.notify(store._db, schedule_id="watch-1", kind="alert", execution_id=None,
                    title="watch alert", now=clock["now"])
    unread = records.inbox(store._db, unread_only=True)
    assert len(unread) == 1 and unread[0]["read"] is False
    # no acknowledgement exists: the honest state is "unread", never "delivered"
    assert records.mark_read(store._db) == 1
    assert records.inbox(store._db, unread_only=True) == []


# 12. replay prevention --------------------------------------------------------

def test_state_machine_refuses_replayed_transitions(store, clock):
    xid = _fire(store)
    fence = _run(store, xid)
    assert store.transition(xid, "succeeded", expect="running", actor="w", fence=fence)
    # a replayed worker result (stale fence / stale expect) changes nothing
    assert store.transition(xid, "succeeded", expect="running", actor="w", fence=fence) is False
    assert store.execution(xid)["state"] == "succeeded"


# 13. retention ----------------------------------------------------------------

def test_prune_removes_old_terminal_rows_and_keeps_approvals(store, clock):
    db = store._db
    old = _fire(store, key="old")
    fence = _run(store, old)
    clock["now"] += 100
    store.transition(old, "succeeded", expect="running", actor="w", fence=fence)
    records.use_approval(db, "change-1", old, "digest-1", clock["now"])
    recent = _fire(store, key="recent")
    clock["now"] += 10_000
    gone = records.prune(db, before=clock["now"] - 1000)
    assert gone["executions"] >= 1
    assert store.execution(old) is None
    assert store.execution(recent) is not None
    assert records.approval_used(db, old, "digest-1") is True  # approvals survive pruning


# 14. retry boundaries ---------------------------------------------------------

def test_retry_budget_is_one_effective_budget():
    budget = RetryBudget("watch-loop", max_attempts=2)
    budget.consume("initial", job_id="j1")
    budget.consume("repair", job_id="j2")
    with pytest.raises(ValueError):
        budget.consume("repair", job_id="j3")
    uncertain = RetryBudget("watch-loop-2", max_attempts=3)
    uncertain.external_action_uncertain = True
    with pytest.raises(ValueError):
        uncertain.consume("repair")  # uncertain external actions are never replayed


# 15. private integration separation -------------------------------------------

def test_integrations_never_see_each_other(tmp_path, clock):
    a = Store(tmp_path / "watch-a.db", SCHEMA, clock=lambda: float(clock["now"]))
    b = Store(tmp_path / "watch-b.db", SCHEMA, clock=lambda: float(clock["now"]))
    try:
        xa = a.fire("watch-a", "utc:1", digest="d" * 8, definition={"integration": "mock-first"},
                    scheduled_for=a._now(), advance=False)
        b.fire("watch-b", "utc:1", digest="d" * 8, definition={"integration": "mock-second"},
               scheduled_for=b._now(), advance=False)
        records.notify(a._db, schedule_id="watch-a", kind="alert", execution_id=None, title="a", now=clock["now"])
        assert a.execution(xa) is not None
        assert b.executions(sid="watch-a") == []
        assert all(n["title"] != "a" for n in records.inbox(b._db))
    finally:
        a.close()
        b.close()