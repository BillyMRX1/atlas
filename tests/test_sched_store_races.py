"""The scheduler database under real races: separate processes, one database file, no coordination but SQLite."""
import multiprocessing as mp
import os
import signal
import time
from pathlib import Path

import pytest

from atlas_core.sched.store import Store, StoreError

SCHEMA = Path(__file__).resolve().parents[1] / "schemas" / "scheduler-store.sql"
CTX = mp.get_context("spawn")


def _race(path, who, n, barrier, out):
    barrier.wait()
    with Store(Path(path), SCHEMA) as s:                       # all processes also create the database together
        s.set_schedule("s", "d", 0)
        inserted = 0
        for i in range(n):
            inserted += s.fire("s", f"utc:{i}", digest="d", definition={}, scheduled_for=i, next_fire_at=i + 1) is not None
            time.sleep(0.001)                                  # let the others in
        claimed = []
        while todo := s.ready(5):
            for e in todo:
                fence = s.claim(e["id"], f"h{who}", 60, os.getpid(), "t")
                if fence:
                    claimed.append(e["id"])
                    assert s.transition(e["id"], "succeeded", expect="running", actor=f"h{who}", fence=fence)
                time.sleep(0.001)
    out.put((inserted, claimed))


def test_four_schedulers_run_each_due_time_once(tmp_path):
    n, db, barrier, out = 200, tmp_path / "state" / "s.db", CTX.Barrier(4), CTX.Queue()
    ps = [CTX.Process(target=_race, args=(str(db), w, n, barrier, out)) for w in range(4)]
    for p in ps:
        p.start()
    got = [out.get(timeout=120) for _ in ps]
    for p in ps:
        p.join(30)
    assert sum(i for i, _ in got) == n
    claimed = [x for _, c in got for x in c]
    assert len(claimed) == len(set(claimed)) == n and sum(1 for _, c in got if c) > 1, "the race must be real"
    with Store(db, SCHEMA) as s:
        assert s.count(("succeeded",)) == n and max(e["fence"] for e in s.executions(limit=999)) == 1
        assert all([t["to_state"] for t in s.transitions(x)] == ["queued", "running", "succeeded"] for x in claimed)
    assert (db.stat().st_mode & 0o777, db.parent.stat().st_mode & 0o777) == (0o600, 0o700)


def _die_inside_a_transaction(path):
    s = Store(Path(path), SCHEMA)
    s._db.execute("BEGIN IMMEDIATE")
    s._db.execute("UPDATE executions SET state='succeeded'")
    os.kill(os.getpid(), signal.SIGKILL)


def test_a_killed_process_leaves_neither_a_lock_nor_half_a_change(tmp_path):
    db = tmp_path / "s.db"
    with Store(db, SCHEMA) as s:
        x = s.fire("s", "k", digest="d", definition={}, scheduled_for=1)
        p = CTX.Process(target=_die_inside_a_transaction, args=(str(db),))
        p.start(); p.join(30)
        assert p.exitcode == -signal.SIGKILL
        t = time.monotonic()
        assert s.execution(x)["state"] == "queued" and s.claim(x, "h", 60, 1, "t") == 1 and time.monotonic() - t < 5


def test_a_stale_host_can_change_nothing(tmp_path):
    with Store(tmp_path / "s.db", SCHEMA) as s:
        x = s.fire("s", "k", digest="d", definition={}, scheduled_for=1)
        old = s.claim(x, "h1", 60, 1, "t")
        a = s.begin_attempt(x, old, "step")
        new = s.take_over(x, old, "h2", 60, 2, "t")
        assert new == old + 1 and s.take_over(x, old, "h3", 60, 3, "t") is None
        assert s.renew(x, old, 60) is None and s.transition(x, "succeeded", expect="running", actor="h1", fence=old) is False
        for late in (lambda: s.begin_attempt(x, old, "step"), lambda: s.update_attempt(a["id"], old, outcome="succeeded")):
            with pytest.raises(StoreError) as ei:
                late()
            assert ei.value.code == "fence"
        assert s.execution(x)["state"] == "running" and s.execution(x)["lease_owner"] == "h2"
        assert s.transition(x, "verifying", expect="running", actor="h2", fence=new)
        assert s.execution(x)["host_pid"] == 2 and s.renew(x, new, 60) is False, "checking a result is still work under the lease"
