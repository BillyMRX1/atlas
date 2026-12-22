"""Tests for atlas_core.sched.records, written against its specification."""
import hashlib
from pathlib import Path

import pytest

from atlas_core.sched.records import (RecordError, add_artifact, artifacts, check_artifact,
                                      use_approval, save_readings, readings, notify, inbox,
                                      mark_read, prune)
from atlas_core.sched.store import Store

SCHEMA = Path(__file__).resolve().parents[1] / "schemas" / "scheduler-store.sql"
TERMINAL = ["succeeded", "completed_unverified", "failed", "cancelled", "interrupted", "skipped", "timed_out"]

@pytest.fixture
def db(tmp_path):
    store = Store(tmp_path / "db.sqlite", SCHEMA, clock=lambda: 0)
    yield store._db
    store.close()

@pytest.fixture
def root(tmp_path, db):
    r = tmp_path / "root"
    r.mkdir()
    add_execution(db, "base", "running")          # artifacts belong to an attempt of an execution
    for aid in ("a1", "a2"):
        db.execute("INSERT INTO attempts(id, execution_id, step_id, n, phase) VALUES (?,'base',?,1,'done')", (aid, aid))
    return r

def put(root, rel, data=b"hello"):
    p = root / rel; p.parent.mkdir(parents=True, exist_ok=True); p.write_bytes(data)
    return p

def raises_code(fn, code):
    with pytest.raises(RecordError) as e: fn()
    assert e.value.code == code

def add_execution(db, eid, state, ended_at=None):
    db.execute("INSERT INTO executions(id, schedule_id, fire_key, digest, definition_json, scheduled_for,"
               " created_at, state, ended_at) VALUES (?,?,?,'d','{}',0,0,?,?)", (eid, "s1", eid, state, ended_at))

def add_attempt(db, aid, eid):
    db.execute("INSERT INTO attempts(id, execution_id, step_id, n, phase) VALUES (?,?,'step',1,'done')", (aid, eid))

def mk_reading(**kw):
    base = {"account_ref": "acct", "pool": "pool", "remaining": 1.5, "resets_at": 10, "fetched_at": 20,
            "expires_at": 30, "status": "ok"}
    base.update(kw)
    return base

def add_note(db, key, created_at, read=0):
    db.execute("INSERT INTO notifications(dedupe_key, execution_id, kind, title, created_at, last_sent_at,"
               " count, read) VALUES (?,NULL,'quota','t',?,?,1,?)", (key, created_at, created_at, read))

def notify_call(db, now, execution_id="e1", window=3600):
    return notify(db, schedule_id="s1", kind="quota", execution_id=execution_id, title="t", now=now, window=window)

def test_record_error_is_value_error_with_code():
    assert isinstance(RecordError("boom"), ValueError) and RecordError("boom").code == "record"
    assert RecordError("x", "path").code == "path"

def test_add_artifact_returns_hash_bytes_and_relative_path(db, root):
    got = add_artifact(db, "a1", "out.txt", put(root, "sub/out.txt"), root)
    assert got == {"name": "out.txt", "path": "sub/out.txt",
                   "sha256": hashlib.sha256(b"hello").hexdigest(), "bytes": 5}

def test_add_artifact_hashes_file_larger_than_a_chunk(db, root):
    data = bytes(range(256)) * 2000
    got = add_artifact(db, "a1", "big.bin", put(root, "big.bin", data), root)
    assert got["sha256"] == hashlib.sha256(data).hexdigest() and got["bytes"] == len(data)

@pytest.mark.parametrize("name", ["", "_a", ".a", "-a", "a b?", "a/b", "a\tb", "a" * 121, "e\u0301"])
def test_add_artifact_rejects_bad_name(db, root, name):
    raises_code(lambda: add_artifact(db, "a1", name, put(root, "f.txt"), root), "name")

def test_add_artifact_accepts_name_at_max_length(db, root):
    name = "a" + "b" * 119
    assert add_artifact(db, "a1", name, put(root, "f.txt"), root)["name"] == name

@pytest.mark.parametrize("case", ["missing", "dir", "symlink", "outside"])
def test_add_artifact_rejects_bad_path(db, root, case):
    if case == "missing": f = root / "nope"
    elif case == "dir": f = root
    elif case == "symlink": f = root / "link"; f.symlink_to(put(root, "real.txt"))
    else: f = root.parent / "outside.txt"; f.write_bytes(b"x")
    raises_code(lambda: add_artifact(db, "a1", "n", f, root), "path")

def test_add_artifact_replaces_same_attempt_and_name(db, root):
    add_artifact(db, "a1", "f.txt", put(root, "f.txt"), root)
    add_artifact(db, "a1", "f.txt", put(root, "f.txt", b"bye"), root)
    rows = artifacts(db, "a1")
    assert len(rows) == 1 and rows[0]["sha256"] == hashlib.sha256(b"bye").hexdigest()

def test_artifacts_sorted_by_name_and_scoped_to_attempt(db, root):
    f = put(root, "f.txt")
    add_artifact(db, "a2", "b.txt", f, root); add_artifact(db, "a2", "a.txt", f, root); add_artifact(db, "a1", "z.txt", f, root)
    assert [r["name"] for r in artifacts(db, "a2")] == ["a.txt", "b.txt"]

def test_check_artifact_true_when_file_unchanged(db, root):
    add_artifact(db, "a1", "f.txt", put(root, "f.txt"), root)
    assert check_artifact(db, "a1", "f.txt", root) is True

@pytest.mark.parametrize("break_it", [lambda f: f.write_bytes(b"x"), lambda f: f.unlink(),
                                      lambda f: (f.unlink(), f.symlink_to(put(f.parent, "real.txt")))])
def test_check_artifact_false_when_file_changed(db, root, break_it):
    f = put(root, "f.txt")
    add_artifact(db, "a1", "f.txt", f, root); break_it(f)
    assert check_artifact(db, "a1", "f.txt", root) is False

def test_use_approval_first_use_stores_row(db):
    assert use_approval(db, "c1", "e1", "digest", 100) is True
    row = db.execute("SELECT * FROM approvals_used WHERE change_id='c1'").fetchone()
    assert (row["execution_id"], row["action_digest"], row["used_at"]) == ("e1", "digest", 100)

def test_use_approval_replay_returns_false(db):
    use_approval(db, "c1", "e1", "digest", 1)
    assert use_approval(db, "c1", "e2", "other", 2) is False

def test_save_readings_inserts_with_read_at_now(db):
    save_readings(db, [mk_reading()], 500)
    row = readings(db)[0]
    assert row["read_at"] == 500 and row["remaining"] == 1.5

def test_save_readings_upserts_same_account_and_pool(db):
    save_readings(db, [mk_reading()], 1); save_readings(db, [mk_reading(remaining=9.0)], 2)
    rows = readings(db)
    assert len(rows) == 1 and rows[0]["remaining"] == 9.0 and rows[0]["read_at"] == 2

def test_save_readings_allows_none_fields(db):
    save_readings(db, [mk_reading(remaining=None, resets_at=None, fetched_at=None, expires_at=None)], 7)
    row = readings(db)[0]
    assert row["remaining"] is None and row["resets_at"] is None

@pytest.mark.parametrize("extra", [{"personal_email": "x"}, {"notes": "hi"}, {"foo": 1}])
def test_save_readings_rejects_unknown_field_and_writes_nothing(db, extra):
    raises_code(lambda: save_readings(db, [mk_reading(**extra)], 1), "field")
    assert readings(db) == []

def test_readings_ordered_by_account_then_pool(db):
    save_readings(db, [mk_reading(account_ref="b", pool="z"), mk_reading(account_ref="a", pool="z"),
                       mk_reading(account_ref="a", pool="a")], 1)
    assert [(r["account_ref"], r["pool"]) for r in readings(db)] == [("a", "a"), ("a", "z"), ("b", "z")]

def test_readings_filter_by_account_ref(db):
    save_readings(db, [mk_reading(account_ref="a"), mk_reading(account_ref="b")], 1)
    assert [r["account_ref"] for r in readings(db, account_ref="b")] == ["b"]

def test_notify_first_in_window_returns_true_and_inserts(db):
    assert notify_call(db, 1000) is True
    row = db.execute("SELECT * FROM notifications").fetchone()
    assert row["dedupe_key"] == "s1:quota:0"
    assert (row["last_sent_at"], row["count"], row["read"], row["execution_id"]) == (1000, 1, 0, "e1")

def test_notify_repeat_in_same_window_returns_false(db):
    notify_call(db, 1000)
    assert notify_call(db, 2000, execution_id="e2") is False
    rows = db.execute("SELECT * FROM notifications").fetchall()
    assert len(rows) == 1
    assert (rows[0]["count"], rows[0]["last_sent_at"], rows[0]["execution_id"]) == (2, 1000, "e2")

def test_notify_repeat_resets_read(db):
    notify_call(db, 1000); assert mark_read(db, "s1:quota:0") == 1
    notify_call(db, 2000)
    assert db.execute("SELECT read FROM notifications").fetchone()["read"] == 0

def test_notify_new_window_sends_again(db):
    assert notify_call(db, 1000) is True   # bucket 0
    assert notify_call(db, 3600) is True   # bucket 1
    assert notify_call(db, 7199) is False  # still bucket 1
    assert notify_call(db, 7200) is True   # bucket 2
    assert notify_call(db, 1000, window=60) is True and notify_call(db, 1060, window=60) is True

def test_inbox_newest_first_by_created_at_then_rowid(db):
    add_note(db, "a", 10); add_note(db, "b", 10); add_note(db, "c", 20)
    assert [r["dedupe_key"] for r in inbox(db)] == ["c", "b", "a"]

def test_inbox_reports_read_as_bool(db):
    add_note(db, "a", 1, read=1); add_note(db, "b", 2)
    rows = inbox(db)
    assert rows[0]["read"] is False and rows[1]["read"] is True

def test_inbox_unread_only_and_limit(db):
    add_note(db, "a", 1, read=1); add_note(db, "b", 2); add_note(db, "c", 3)
    assert [r["dedupe_key"] for r in inbox(db, unread_only=True)] == ["c", "b"]
    assert [r["dedupe_key"] for r in inbox(db, limit=2)] == ["c", "b"]

def test_mark_read_single_key(db):
    add_note(db, "a", 1); add_note(db, "b", 2)
    assert mark_read(db, "a") == 1 and mark_read(db, "a") == 0
    assert db.execute("SELECT read FROM notifications WHERE dedupe_key='b'").fetchone()["read"] == 0
    assert mark_read(db, "nope") == 0

def test_mark_read_all_counts_only_unread_to_read(db):
    add_note(db, "a", 1); add_note(db, "b", 2, read=1)
    assert mark_read(db) == 1 and mark_read(db) == 0

@pytest.fixture
def pruned(db, root):
    db.execute("DELETE FROM attempts"); db.execute("DELETE FROM executions")
    add_execution(db, "e1", "succeeded", 100); add_execution(db, "e2", "failed", 900)
    add_execution(db, "e3", "running", None); add_execution(db, "e4", "cancelled", 100)
    add_attempt(db, "a1", "e1"); add_artifact(db, "a1", "f.txt", put(root, "f.txt"), root)
    db.execute("INSERT INTO transitions(execution_id, ts, to_state, actor) VALUES ('e1', 1, 'succeeded', 'x')")
    add_note(db, "n1", 100); add_note(db, "n2", 900); use_approval(db, "c1", "e1", "d", 1)
    return db

def test_prune_returns_counts(pruned):
    assert prune(pruned, 500) == {"executions": 2, "notifications": 1}

def test_prune_removes_old_terminal_tree(pruned):
    prune(pruned, 500)
    counts = [pruned.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("attempts", "artifacts", "transitions")]
    assert counts == [0, 0, 0]

def test_prune_keeps_recent_non_terminal_newer_notifications_and_approvals(pruned):
    prune(pruned, 500)
    assert sorted(r["id"] for r in pruned.execute("SELECT id FROM executions")) == ["e2", "e3"]
    assert [r["dedupe_key"] for r in pruned.execute("SELECT dedupe_key FROM notifications")] == ["n2"]
    assert pruned.execute("SELECT COUNT(*) FROM approvals_used").fetchone()[0] == 1

@pytest.mark.parametrize("state", TERMINAL)
def test_prune_deletes_every_terminal_state(db, state):
    add_execution(db, "e1", state, 10)
    assert prune(db, 500)["executions"] == 1
    assert db.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 0
