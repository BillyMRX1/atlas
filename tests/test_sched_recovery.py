"""Crash safety of whole runs: hosts are killed with SIGKILL at every step; the next one must neither lose nor repeat work."""
import json
import os
import signal
import subprocess
import sys
import time

import pytest

from sched_env import CODEX, activate, agent, alive, command, due, env, host_with, sched, traces, wait_for  # noqa: F401

DONE = ("succeeded", "completed_unverified", "failed", "interrupted", "timed_out", "cancelled")

# where the host dies, how often the command may have run in total, and the only honest result
POINTS = {
    "after the claim": ("after(Store, 'claim')", 1, "succeeded"),
    "attempt saved, nothing started": ("after(Store, 'begin_attempt')", 1, "succeeded"),
    "child started, not recorded": ("after(host.subprocess, 'Popen', lambda a, *x, **k: 'atlas_core.sched.work' in a)", 1, "succeeded"),
    "child recorded, no go": ("after(Store, 'update_attempt', lambda *a, **k: k.get('child_pgid'))", 1, "succeeded"),
    "child running": ("before(host.Host, '_follow_child')", 1, "succeeded"),
    "child finished, result not recorded": ("after(host.Host, '_follow_child')", 1, "succeeded"),
    "result recorded, run not closed": ("after(Store, 'update_attempt', lambda *a, **k: k.get('phase') == 'done')", 1, "succeeded"),
}


@pytest.mark.parametrize("point", POINTS)
def test_a_command_survives_the_death_of_its_host(sched, point):
    patch, runs, final = POINTS[point]
    activate(sched, command(params={"seconds": 1}))
    xid = due(sched, "job")
    p = host_with(sched, xid, patch)
    assert p.returncode == -signal.SIGKILL, p.stderr
    e = wait_for(sched, xid, *DONE)
    time.sleep(1.5)                                     # a forgotten child would leave a second trace
    assert (e["state"], traces(sched, xid)) == (final, runs), sched.store.attempts(xid)
    assert any(t["reason"] == "taken over" for t in sched.store.transitions(xid))


AGENT_POINTS = {
    "job started, not recorded": "after(runner, 'start')",
    "job recorded": "after(Store, 'update_attempt', lambda *a, **k: k.get('job_id'))",
    "job finished, not judged": "before(host.Host, '_judge')",
    "before the job": "before(runner, 'start')",
}


@pytest.mark.parametrize("point", AGENT_POINTS)
def test_an_agent_job_survives_the_death_of_its_host(sched, point):
    activate(sched, agent())
    xid = due(sched, "job")
    p = host_with(sched, xid, AGENT_POINTS[point])
    assert p.returncode == -signal.SIGKILL, p.stderr
    e = wait_for(sched, xid, *DONE)
    jobs = [json.loads(f.read_text()) for f in sched.paths.jobs.glob("j_*.json")]
    assert e["state"] == "completed_unverified" and len(jobs) == 1 and jobs[0]["status"] == "succeeded", (e, jobs)


def kill_child(s, xid):
    for _ in range(200):
        a = next((a for a in s.store.attempts(xid) if a["child_pgid"]), None)
        if a and traces(s, xid):
            os.kill(a["child_pgid"], signal.SIGKILL)
            return a
        time.sleep(0.1)
    raise AssertionError("the step never started")


@pytest.mark.parametrize("idempotent,state,runs", [(False, "interrupted", 1), (True, "succeeded", 2)])
def test_work_with_an_unknown_result_is_repeated_only_if_declared_harmless(sched, idempotent, state, runs):
    retry = {"max_attempts": 3, "idempotent": True, "backoff_seconds": 10} if idempotent else {}
    activate(sched, command(params={"seconds": 3}, retry=retry))
    xid = due(sched, "job")
    sched.daemon.tick()
    kill_child(sched, xid)
    if idempotent:
        e = wait_for(sched, xid, "queued", timeout=20, tick=False)
        assert e["not_before"] - time.time() > 5 and sched.store.ready() == []
        sched.store._db.execute("UPDATE executions SET not_before=1")
    e = wait_for(sched, xid, *DONE)
    assert (e["state"], traces(sched, xid)) == (state, runs)


def test_host_and_child_both_killed_is_interrupted_not_success(sched):
    activate(sched, command(params={"seconds": 60}))
    xid = due(sched, "job")
    sched.daemon.tick()
    kill_child_host = sched.hosts[-1]
    for _ in range(200):
        if traces(sched, xid):
            break
        time.sleep(0.1)
    kill_child_host.kill()
    kill_child(sched, xid)
    assert wait_for(sched, xid, *DONE)["state"] == "interrupted" and traces(sched, xid) == 1


def test_a_run_that_keeps_killing_its_host_is_given_up(sched):
    activate(sched, command(params={"seconds": 1}))
    xid = due(sched, "job")
    host_with(sched, xid, "after(Store, 'claim')")

    def bad(paths, x, fence):
        return subprocess.Popen([sys.executable, "-c", f"""
import os, signal
from atlas_core.paths import AtlasPaths
from atlas_core.sched.store import Store
from atlas_core.sched import host
old = Store.take_over
Store.take_over = lambda *a: (old(*a), os.kill(os.getpid(), signal.SIGKILL))
host.main([{x!r}, {str(fence)!r}])"""], env=host_env(sched))
    sched.daemon = sched.new_daemon(spawn=bad)
    e = wait_for(sched, xid, *DONE, timeout=60)
    assert e["state"] == "interrupted" and "repeatedly" in e["reason"] and traces(sched, xid) == 0


def host_env(s):
    from atlas_core.sched.host import child_env
    return child_env(s.paths)


def test_a_replaced_host_stops_without_writing(sched):
    """The lease is taken away while the host works: it must leave the new owner's record alone."""
    activate(sched, command(params={"seconds": 100}))
    xid = due(sched, "job")
    sched.daemon.tick()
    for _ in range(200):
        if traces(sched, xid):
            break
        time.sleep(0.1)
    e = sched.store.execution(xid)
    new = sched.store.take_over(xid, e["fence"], "other", 600, os.getpid(), "me")
    assert sched.hosts[-1].wait(25) == 0, "it must notice soon, not when its work ends"
    e = sched.store.execution(xid)
    assert (e["state"], e["fence"], e["lease_owner"]) == ("running", new, "other")


# ---- the daemon itself

def start_daemon(s):
    return subprocess.Popen([sys.executable, "-m", "atlas_core.sched.daemon"], env=host_env(s), cwd=str(s.paths.root), stderr=subprocess.PIPE)


def until(check, timeout=40):
    end = time.time() + timeout
    while time.time() < end:
        if check():
            return True
        time.sleep(0.1)
    return False


def test_daemon_killed_with_running_and_queued_work(sched):
    activate(sched, command("slow", params={"seconds": 6}))
    activate(sched, command("next"))
    running = due(sched, "slow")
    d = start_daemon(sched)
    try:
        assert until(lambda: traces(sched, running))
        d.kill(); d.wait()
        queued = due(sched, "next")
        time.sleep(1)
        assert sched.store.execution(running)["state"] == "running" and sched.store.execution(queued)["state"] == "queued"
        d = start_daemon(sched)
        assert until(lambda: sched.store.execution(running)["state"] == sched.store.execution(queued)["state"] == "succeeded")
        assert traces(sched, running) == traces(sched, queued) == 1
        assert not any(t["reason"] == "taken over" for t in sched.store.transitions(running)), "a living host is left alone"
        second = start_daemon(sched)
        assert second.wait(30) == 0 and b"already running" in second.stderr.read()
        d.terminate()
        assert d.wait(20) == 0
    finally:
        d.kill()


def test_four_daemons_without_the_lock_run_each_due_time_once(sched):
    activate(sched, command(overlap="queue_one", missed={"policy": "run_all", "max_catchup_runs": 10}, trigger={"type": "interval", "every_seconds": 60, "anchor": "2026-01-01T00:00:00"}))
    row = sched.store.schedule("job")
    sched.store.set_schedule("job", row["digest"], (int(time.time()) // 60 - 8) * 60)
    ds = [sched.new_daemon() for _ in range(4)]
    import threading
    from atlas_core.sched import host

    def go(i):
        ds[i].store = host.open_store(sched.paths)      # one connection per thread
        ds[i].gatekeeper = None
        for _ in range(12):
            ds[i].tick()
            time.sleep(0.2)
    for d in ds:
        d.store.close()
    ts = [threading.Thread(target=go, args=(i,)) for i in range(4)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    rows = sched.store.executions("job", limit=100)
    ran = [e for e in rows if e["state"] != "skipped"]
    assert 8 <= len(ran) <= 10 and len({e["fire_key"] for e in rows}) == len(rows)
    for e in ran:
        assert wait_for(sched, e["id"], *DONE)["state"] == "succeeded" and traces(sched, e["id"]) == 1 and sched.store.execution(e["id"])["fence"] == 1


def test_work_is_not_repeated_when_the_system_cannot_tell_if_it_lives(sched):
    """ps may fail under load; a living child must not be taken for dead."""
    activate(sched, command(params={"seconds": 4}))
    xid = due(sched, "job")
    p = host_with(sched, xid, """
from atlas_core.sched import host as h
old = runner._proc_start_time
count = [0]
def flaky(pid):
    count[0] += 1
    return None if count[0] % 2 else old(pid)
runner._proc_start_time = flaky
""".strip())
    assert p.returncode == 0, p.stderr
    e = sched.store.execution(xid)
    assert e["state"] == "succeeded" and traces(sched, xid) == 1 and len(sched.store.attempts(xid)) == 1


def test_a_child_that_cannot_be_identified_never_begins(sched):
    activate(sched, command())
    xid = due(sched, "job")
    host_with(sched, xid, "me = os.getpid(); old = runner._proc_start_time; runner._proc_start_time = lambda pid: old(pid) if pid == me else None")
    assert sched.store.execution(xid)["state"] == "waiting_resources" and traces(sched, xid) == 0


def test_step_time_limit_still_holds_after_the_host_was_replaced(sched):
    import json as j
    job = command(params={"seconds": 200})
    activate(sched, job)
    xid = due(sched, "job")
    host_with(sched, xid, "before(host.Host, '_follow_child')")
    row = sched.store.attempts(xid)[0]
    f = sched.paths.scheduler / "runs" / xid / row["id"] / "spec.json"
    for _ in range(100):
        if traces(sched, xid):
            break
        time.sleep(0.1)
    f.write_text(j.dumps({**j.loads(f.read_text()), "timeout": 1}))      # the child already read 600: only the host can stop it now
    t = time.time()
    e = wait_for(sched, xid, *DONE, timeout=80)
    assert e["state"] == "timed_out" and time.time() - t < 70 and not alive(row["child_pgid"])


# ---- a restart, a logout or a kill from outside: everything gets SIGTERM

RETRY = {"max_attempts": 2, "idempotent": True, "backoff_seconds": 10}


def running_child(s, xid, nth=1):
    """The n-th attempt's process, once its command really runs."""
    assert until(lambda: (s.daemon.tick(), traces(s, xid) >= nth)[1])
    return next(a for a in s.store.attempts(xid) if a["phase"] != "done")


def test_a_step_stopped_from_outside_is_interrupted_and_not_repeated(sched):
    activate(sched, command(params={"seconds": 60}))    # a retry without idempotent: true cannot even be saved
    xid = due(sched, "job")
    os.kill(running_child(sched, xid)["child_pgid"], signal.SIGTERM)
    e = wait_for(sched, xid, *DONE)
    time.sleep(1.5)
    sched.daemon.tick()
    a = sched.store.attempts(xid)
    assert (e["state"], traces(sched, xid), len(a), a[0]["error_category"]) == ("interrupted", 1, 1, "interrupted"), a


def test_repeatable_work_stopped_from_outside_is_retried_up_to_its_limit(sched):
    activate(sched, command(params={"seconds": 60}, retry=RETRY))
    xid = due(sched, "job")
    os.kill(running_child(sched, xid)["child_pgid"], signal.SIGTERM)
    e = wait_for(sched, xid, "queued", timeout=30, tick=False)
    assert e["not_before"] - time.time() > 5 and sched.store.ready() == [], "the pause before a retry is kept"
    sched.store._db.execute("UPDATE executions SET not_before=1 WHERE id=?", (xid,))
    os.kill(running_child(sched, xid, 2)["child_pgid"], signal.SIGTERM)
    e = wait_for(sched, xid, *DONE)
    time.sleep(1.5)
    sched.daemon.tick()
    assert (e["state"], traces(sched, xid), len(sched.store.attempts(xid))) == ("interrupted", 2, 2), sched.store.attempts(xid)


def test_a_cancel_by_the_owner_stays_cancelled_even_if_the_host_dies_too(sched):
    activate(sched, command(params={"seconds": 60}, retry=RETRY))
    xid = due(sched, "job")
    a = running_child(sched, xid)
    sched.hosts[-1].kill()
    sched.hosts[-1].wait()
    assert sched.store.request_cancel(xid, "owner") == "requested"
    os.kill(a["child_pgid"], signal.SIGTERM)
    assert until(lambda: not alive(a["child_pgid"]))
    e = wait_for(sched, xid, *DONE)
    time.sleep(1.5)
    sched.daemon.tick()
    assert (sched.store.execution(xid)["state"], traces(sched, xid)) == ("cancelled", 1), (e, sched.store.attempts(xid))


def test_a_shutdown_of_everything_keeps_history_and_repeats_nothing(sched):
    from atlas_core import coordination
    activate(sched, command("old"))
    activate(sched, command("long", params={"seconds": 60}))
    old = wait_for(sched, due(sched, "old"), "succeeded")
    xid = due(sched, "long")
    d = start_daemon(sched)
    try:
        assert until(lambda: traces(sched, xid))
        e = sched.store.execution(xid)
        child = next(a for a in sched.store.attempts(xid))["child_pgid"]
        for pid in (d.pid, e["host_pid"], child):           # as macOS does it: everyone, at once
            os.kill(pid, signal.SIGTERM)
        assert d.wait(20) == 0 and until(lambda: not alive(child))
        d = start_daemon(sched)
        assert until(lambda: sched.store.execution(xid)["state"] in DONE)
        time.sleep(1.5)
        e = sched.store.execution(xid)
        assert (e["state"], traces(sched, xid), e["lease_owner"]) == ("interrupted", 1, None), e
        assert sched.store.execution(old["id"]) == old and traces(sched, old["id"]) == 1, "finished runs are untouched"
        assert not [r for r in coordination.status() if r["in_use"]], "nothing stays reserved for a dead process"
    finally:
        d.kill()
