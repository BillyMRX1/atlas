"""Tests for atlas_core.sched.store, written against its specification."""
import json
import os
import stat
from pathlib import Path

import pytest

from atlas_core.sched.store import ALLOWED, TERMINAL, Store, StoreError

SCHEMA = Path(__file__).resolve().parents[1] / "schemas" / "scheduler-store.sql"

@pytest.fixture
def st(tmp_path):
    now = [1000]
    store = Store(tmp_path / "sub" / "db.sqlite", SCHEMA, clock=lambda: now[0])
    yield store, now
    store.close()

def fire(s, key="k1", **kw):
    base = {"digest": "d1", "definition": {"b": 1, "a": 2}, "scheduled_for": 900}
    return s.fire("job", key, **{**base, **kw})

def delay(s, xid, until):
    """Put an execution back in the queue with a start time, as a retry does."""
    s.transition(xid, "waiting_resources", expect="queued", actor="t")
    s.transition(xid, "queued", expect="waiting_resources", actor="t", not_before=until)

def end(s, key, state):
    xid = fire(s, key=key)
    fence = s.claim(xid, "h", 60, 1, "s")
    assert s.transition(xid, state, expect="running", actor="t", fence=fence)

def raises_code(fn, code):
    with pytest.raises(StoreError) as e:
        fn()
    assert e.value.code == code

def test_init_creates_private_file_and_dir(tmp_path):
    s = Store(tmp_path / "sub" / "db", SCHEMA, clock=lambda: 5)
    assert stat.S_IMODE(os.stat(tmp_path / "sub").st_mode) == 0o700
    assert stat.S_IMODE(os.stat(tmp_path / "sub" / "db").st_mode) == 0o600
    assert s._db is not None
    s.close()

def test_symlink_is_refused(tmp_path):
    real = tmp_path / "real.db"
    real.write_text("")
    link = tmp_path / "link.db"
    link.symlink_to(real)
    raises_code(lambda: Store(link, SCHEMA), "unsafe")

def test_wrong_schema_version_refused(tmp_path):
    s = Store(tmp_path / "db", SCHEMA, clock=lambda: 1)
    s._db.execute("UPDATE meta SET value = '2' WHERE key = 'schema_version'")
    s.close()
    raises_code(lambda: Store(tmp_path / "db", SCHEMA), "schema")

def test_context_manager(tmp_path):
    with Store(tmp_path / "db", SCHEMA, clock=lambda: 1) as s:
        assert s.schedules() == []

@pytest.mark.parametrize("src,dst", [
    ("queued", "running"), ("queued", "waiting_resources"), ("queued", "waiting_quota"),
    ("queued", "waiting_approval"), ("queued", "cancelled"), ("queued", "skipped"),
    ("queued", "failed"), ("waiting_quota", "queued"), ("waiting_quota", "waiting_approval"),
    ("waiting_quota", "cancelled"), ("running", "verifying"), ("running", "queued"),
    ("running", "completed_unverified"), ("running", "succeeded"), ("running", "failed"),
    ("running", "interrupted"), ("verifying", "succeeded"),
    ("verifying", "completed_unverified"), ("verifying", "timed_out"),
])
def test_allowed_pairs(src, dst):
    assert dst in ALLOWED[src]

@pytest.mark.parametrize("src,dst", [
    ("queued", "succeeded"), ("queued", "verifying"), ("queued", "completed_unverified"),
    ("queued", "timed_out"), ("running", "skipped"), ("verifying", "skipped"),
    ("running", "running"), ("waiting_approval", "succeeded"),
    ("succeeded", "queued"), ("failed", "running"),
])
def test_disallowed_pairs(src, dst):
    assert dst not in ALLOWED[src]

@pytest.mark.parametrize("state", TERMINAL)
def test_terminal_states_allow_nothing(state):
    assert ALLOWED[state] == frozenset()

def test_set_schedule_upsert_and_digest_reset(st):
    s, _ = st
    s.set_schedule("job", "d1", 100)
    s._db.execute("UPDATE schedule_state SET consecutive_failures = 3")
    s.set_schedule("job", "d2", 200)
    row = s.schedule("job")
    assert (row["digest"], row["next_fire_at"], row["consecutive_failures"]) == ("d2", 200, 0)
    s.set_schedule("job", "d2", None)
    assert s.schedule("job")["next_fire_at"] is None

def test_set_schedule_never_unpauses(st):
    s, _ = st
    s.set_schedule("job", "d1", None)
    s.pause("job", "busy")
    s.set_schedule("job", "d2", None)
    row = s.schedule("job")
    assert row["paused"] == 1 and row["pause_reason"] == "busy" and row["digest"] == "d2"

def test_pause_resume(st):
    s, _ = st
    s.set_schedule("job", "d1", None)
    s.pause("job", "busy")
    s._db.execute("UPDATE schedule_state SET consecutive_failures = 4")
    s.resume("job")
    row = s.schedule("job")
    assert row["paused"] == 0 and row["pause_reason"] is None and row["consecutive_failures"] == 0

def test_remove_schedule_keeps_executions(st):
    s, _ = st
    xid = fire(s)
    s.remove_schedule("job")
    assert s.schedule("job") is None and s.execution(xid) is not None

def test_fire_inserts_and_advances(st):
    s, now = st
    s.set_schedule("job", "d1", 500)
    xid = fire(s, key="k1", next_fire_at=777)
    assert xid.startswith("x_") and len(xid) == 18
    raw = s._db.execute("SELECT definition_json FROM executions WHERE id = ?", (xid,)).fetchone()[0]
    assert json.loads(raw) == {"a": 2, "b": 1}
    e = s.execution(xid)
    assert e["definition"] == {"a": 2, "b": 1} and "definition_json" not in e
    assert e["state"] == "queued" and e["created_at"] == now[0]
    row = s.schedule("job")
    assert row["next_fire_at"] == 777 and row["last_fire_key"] == "k1"
    t = s.transitions(xid)
    assert [(t[0]["from_state"], t[0]["to_state"], t[0]["actor"])] == [(None, "queued", "scheduler")]

def test_fire_duplicate_returns_none_but_advances(st):
    s, _ = st
    s.set_schedule("job", "d1", 100)
    assert fire(s, key="k1") is not None
    assert fire(s, key="k1") is None
    row = s.schedule("job")
    assert row["last_fire_key"] == "k1" and row["next_fire_at"] is None

def test_fire_skipped_sets_ended_at(st):
    s, now = st
    e = s.execution(fire(s, key="k2", state="skipped"))
    assert e["state"] == "skipped" and e["ended_at"] == now[0]

def test_executions_newest_first_and_filtered(st):
    s, now = st
    a = fire(s, key="a")
    now[0] += 10
    b = fire(s, key="b")
    assert [e["id"] for e in s.executions()] == [b, a]
    assert [e["id"] for e in s.executions(states=["queued"])] == [b, a]
    assert s.executions(sid="other") == []

def test_claim(st):
    s, now = st
    xid = fire(s)
    assert s.claim(xid, "h1", 60, 111, "s1") == 1
    e = s.execution(xid)
    assert e["state"] == "running" and e["fence"] == 1 and e["lease_owner"] == "h1"
    assert e["lease_expires"] == 1060 and e["host_pid"] == 111 and e["host_start_time"] == "s1"
    assert e["started_at"] == now[0]
    assert s.claim(xid, "h2", 60, 1, "s") is None

def test_claim_respects_not_before(st):
    s, now = st
    xid = fire(s)
    delay(s, xid, 2000)
    assert s.claim(xid, "h", 60, 1, "s") is None
    now[0] = 2000
    assert s.claim(xid, "h", 60, 1, "s") == 1

def test_take_over(st):
    s, now = st
    xid = fire(s)
    s.claim(xid, "h1", 60, 111, "s1")
    assert s.take_over(xid, 0, "h2", 30, 222, "s2") is None
    assert s.take_over(xid, 1, "h2", 30, 222, "s2") == 2
    e = s.execution(xid)
    assert e["state"] == "running" and e["lease_owner"] == "h2" and e["lease_expires"] == now[0] + 30
    t = s.transitions(xid)[-1]
    assert (t["from_state"], t["to_state"], t["reason"]) == ("running", "running", "taken over")

def test_renew(st):
    s, _ = st
    xid = fire(s)
    s.claim(xid, "h1", 60, 111, "s1")
    assert s.renew(xid, 0, 30) is None
    assert s.renew(xid, 1, 30) is False
    s.request_cancel(xid, "op")
    assert s.renew(xid, 1, 30) is True
    s.transition(xid, "cancelled", expect="running", actor="op", fence=1)
    assert s.renew(xid, 1, 30) is None

@pytest.mark.parametrize("to,expect", [("succeeded", "queued"), ("running", "queued"),
                                       ("running", "running"), ("queued", "succeeded")])
def test_transition_illegal(st, to, expect):
    s, _ = st
    xid = fire(s)
    raises_code(lambda: s.transition(xid, to, expect=expect, actor="t"), "illegal")

def test_transition_fence_required_and_matched(st):
    s, _ = st
    xid = fire(s)
    s.claim(xid, "h", 60, 1, "s")
    raises_code(lambda: s.transition(xid, "verifying", expect="running", actor="t"), "fence")
    assert s.transition(xid, "verifying", expect="running", actor="t", fence=99) is False

def test_transition_compare_and_set(st):
    s, _ = st
    xid = fire(s)
    assert s.transition(xid, "cancelled", expect="queued", actor="t", reason="nope") is True
    assert s.transition(xid, "cancelled", expect="queued", actor="t") is False
    assert s.execution(xid)["reason"] == "nope"

def test_transition_leaving_active_clears_lease_and_not_before(st):
    s, now = st
    s.set_schedule("job", "d1", None)
    xid = fire(s)
    delay(s, xid, 900)
    s.claim(xid, "h1", 60, 111, "s1")
    assert s.transition(xid, "failed", expect="running", actor="t", fence=1,
                        wait_deadline=5000) is True
    e = s.execution(xid)
    assert e["lease_owner"] is None and e["lease_expires"] is None
    assert e["host_pid"] is None and e["host_start_time"] is None
    assert e["not_before"] is None and e["wait_deadline"] == 5000
    assert e["ended_at"] == now[0] and e["reason"] is None

def test_terminal_failures_counter(st):
    s, _ = st
    s.set_schedule("job", "d1", None)
    for n, (state, count) in enumerate([("failed", 1), ("timed_out", 2), ("interrupted", 3), ("cancelled", 3),
                                        ("succeeded", 0), ("failed", 1), ("completed_unverified", 0)]):
        end(s, f"k{n}", state)
        assert s.schedule("job")["consecutive_failures"] == count, state

def test_request_cancel(st):
    s, _ = st
    q = fire(s, key="q")
    assert s.request_cancel(q, "op") == "cancelled" and s.execution(q)["state"] == "cancelled"
    w = fire(s, key="w")
    s.transition(w, "waiting_quota", expect="queued", actor="t")
    assert s.request_cancel(w, "op") == "cancelled" and s.execution(w)["state"] == "cancelled"
    a = fire(s, key="a")
    s.claim(a, "h", 60, 1, "s")
    assert s.request_cancel(a, "op") == "requested"
    assert s.execution(a)["cancel_requested"] == 1 and s.execution(a)["state"] == "running"
    t = fire(s, key="t")
    s.transition(t, "failed", expect="queued", actor="t")
    assert s.request_cancel(t, "op") == "finished"
    raises_code(lambda: s.request_cancel("x_missing", "op"), "not_found")

def test_ready_ordering(st):
    s, now = st
    old = fire(s, key="old")
    now[0] = 2200  # old now scores 50 + 1200//600 = 52
    fresh = fire(s, key="fresh", priority=51)
    late = fire(s, key="late", priority=51, scheduled_for=800)
    delay(s, fire(s, key="blocked"), 99999)
    s.request_cancel(fire(s, key="gone"), "op")
    assert [e["id"] for e in s.ready()] == [old, late, fresh]

def test_active_waiting_count(st):
    s, _ = st
    a = fire(s, key="a")
    fire(s, key="b")
    s.claim(a, "h", 60, 1, "s")
    c = fire(s, key="c")
    s.transition(c, "waiting_approval", expect="queued", actor="t")
    assert [e["id"] for e in s.active()] == [a]
    assert [e["id"] for e in s.waiting()] == [c]
    assert s.count(("running", "verifying")) == 1
    assert s.count(["queued"]) == 1 and s.count(["queued"], sid="other") == 0

def test_transitions_recorded_in_order(st):
    s, _ = st
    xid = fire(s)
    s.claim(xid, "h", 60, 1, "s")
    s.transition(xid, "verifying", expect="running", actor="w", fence=1, reason="ok")
    rows = s.transitions(xid)
    assert [(r["from_state"], r["to_state"]) for r in rows] == [
        (None, "queued"), ("queued", "running"), ("running", "verifying")]
    assert [r["actor"] for r in rows] == ["scheduler", "h", "w"]

def test_begin_attempt_needs_active_matching_fence(st):
    s, _ = st
    xid = fire(s)
    raises_code(lambda: s.begin_attempt(xid, 0, "step", route={"m": 1}), "fence")
    s.claim(xid, "h", 60, 1, "s")
    a1 = s.begin_attempt(xid, 1, "step1", route={"m": "x"}, reasons=["r"])
    assert a1["n"] == 1 and a1["id"].startswith("a_")
    assert s.begin_attempt(xid, 1, "step1")["n"] == 2
    assert s.begin_attempt(xid, 1, "step2")["n"] == 1

def test_update_attempt_and_parsing(st):
    s, now = st
    xid = fire(s)
    s.claim(xid, "h", 60, 1, "s")
    a = s.begin_attempt(xid, 1, "s1", route={"model": "m"})
    raises_code(lambda: s.update_attempt(a["id"], 2, phase="done"), "fence")
    raises_code(lambda: s.update_attempt(a["id"], 1, bogus=1), "field")
    s.update_attempt(a["id"], 1, phase="done", exit_code=0, verification={"ok": True}, usage={"tok": 5})
    r = s.attempts(xid)[0]
    assert r["id"] == a["id"] and r["phase"] == "done" and r["ended_at"] == now[0]
    assert r["verification"] == {"ok": True} and r["usage"] == {"tok": 5}
    assert "verification_json" not in r and r["exit_code"] == 0 and r["route"] == {"model": "m"}

@pytest.mark.parametrize("to", ["queued", "waiting_resources"])
def test_cancel_request_wins_over_a_retry_or_wait(st, to):
    s, now = st
    xid = fire(s)
    s.claim(xid, "h", 60, 1, "s")
    s.request_cancel(xid, "op")
    assert s.transition(xid, to, expect="running", actor="h", fence=1, not_before=now[0] + 60)
    e = s.execution(xid)
    assert e["state"] == "cancelled" and e["ended_at"] == now[0] and s.ready() == [] and s.waiting() == []

def test_claim_alone_waits_for_the_other_run_of_the_same_schedule(st):
    s, _ = st
    a, b = fire(s, key="a"), fire(s, key="b")
    other = s.fire("other", "k", digest="d", definition={}, scheduled_for=1)
    assert s.claim(a, "h1", 60, 1, "s", alone=True) == 1
    assert s.claim(b, "h2", 60, 1, "s", alone=True) is None and s.claim(other, "h3", 60, 1, "s", alone=True) == 1
    s.transition(a, "succeeded", expect="running", actor="h1", fence=1)
    assert s.claim(b, "h2", 60, 1, "s", alone=True) == 1

def test_a_batch_is_all_or_nothing_and_bound_to_its_cursor(st):
    s, _ = st
    s.set_schedule("job", "d1", 100)
    rows = [{"fire_key": f"k{i}", "digest": "d1", "definition": {}, "scheduled_for": 100 + i, "state": state} for i, state in enumerate(["skipped", "queued"])]
    assert len(s.fire_batch("job", rows, planned_from=100, next_fire_at=200)) == 2
    assert s.fire_batch("job", [{**rows[0], "fire_key": "late"}], planned_from=100, next_fire_at=300) == []
    assert s.schedule("job")["next_fire_at"] == 200 and len(s.executions()) == 2
    with pytest.raises(StoreError):
        s.fire_batch("job", [{**rows[1], "fire_key": "a"}, {**rows[1], "fire_key": "b", "state": "running"}], planned_from=200, next_fire_at=300)
    assert s.schedule("job")["next_fire_at"] == 200 and len(s.executions()) == 2
