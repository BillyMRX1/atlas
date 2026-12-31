"""Daemon tests: a fake clock and a fake host, so no host process is ever started."""
import os
import time
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
import yaml

from atlas_core import changes, owned, runner
from atlas_core.sched import daemon, definitions, records
from atlas_core.sched.store import Store
from sched_env import activate, agent, command, env, sched  # noqa: F401


@pytest.fixture
def world(sched):
    """A daemon on a fake clock; definitions are activated at the real current time, so start there."""
    now = [int(time.time())]
    spawned = []
    def fake(paths, xid, fence):
        spawned.append((xid, fence))
        h = SimpleNamespace(gone=False)
        h.poll = lambda: 0 if h.gone else None
        return h
    store = Store(sched.paths.scheduler / "scheduler.db", sched.paths.schemas / "scheduler-store.sql", clock=lambda: now[0])
    d = sched.new_daemon(store=store, clock=lambda: now[0], spawn=fake)
    sched.daemon = d
    return SimpleNamespace(now=now, d=d, daemon=d, store=store, spawned=spawned, paths=sched.paths, room=sched.room)


def fire_now(w, sid, key):
    d = w.d.defs[sid]
    return w.store.fire(sid, key, digest=d.digest, definition=daemon.frozen(w.paths, d), scheduled_for=w.now[0], advance=False)


def finish(w, xid, state):
    fence = w.store.claim(xid, "t", 60, os.getpid(), "x")
    w.store.transition(xid, state, expect="running", actor="t", fence=fence)


def free_pid():
    for pid in range(999999, 1000, -1):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return pid


def seoul(seconds):
    return datetime.fromtimestamp(seconds, ZoneInfo("Asia/Seoul")).strftime("%Y-%m-%dT%H:%M:%S")


def test_nothing_fires_before_the_due_time(world):
    w = world
    sid = activate(w, command())
    w.d.tick()
    assert w.store.executions(sid) == []
    w.now[0] = due_at = w.store.schedule(sid)["next_fire_at"]
    w.d.tick()
    w.d.tick()                              # many ticks at the same time add nothing
    ex = w.store.executions(sid)
    assert len(ex) == 1 and ex[0]["state"] == "queued" and len(w.spawned) == 1
    assert w.store.schedule(sid)["next_fire_at"] == due_at + 3600


def test_five_hours_ten_minutes_of_sleep_coalesce(world):
    w = world
    sid = activate(w, command())
    w.now[0] = w.store.schedule(sid)["next_fire_at"] + 15000
    w.d.tick()
    ex = w.store.executions(sid)
    assert len(ex) == 2 and sorted(e["state"] for e in ex) == ["queued", "skipped"]
    assert all("missed" in e["reason"] for e in ex)


def test_missed_policy_skip_drops_every_late_due(world):
    w = world
    sid = activate(w, command(missed={"policy": "skip"}))
    w.now[0] = w.store.schedule(sid)["next_fire_at"] + 15000
    w.d.tick()
    ex = w.store.executions(sid)
    assert len(ex) == 1 and ex[0]["state"] == "skipped" and "missed" in ex[0]["reason"]


def test_run_all_catches_up_at_most_three(world):
    w = world
    sid = activate(w, command(missed={"policy": "run_all", "max_catchup_runs": 3}))
    w.now[0] = w.store.schedule(sid)["next_fire_at"] + 15000
    w.d.tick()
    ex = w.store.executions(sid)
    assert len(ex) == 4 and sum(e["state"] == "queued" for e in ex) == 3 and sum(e["state"] == "skipped" for e in ex) == 1


def test_the_clock_moving_back_does_not_fire_early(world):
    w = world
    sid = activate(w, command())
    w.now[0] = w.store.schedule(sid)["next_fire_at"]
    w.d.tick()
    finish(w, w.store.executions(sid)[0]["id"], "succeeded")
    w.now[0] -= 7200                          # two hours back: before the last due time
    w.d.tick()
    assert len(w.store.executions(sid)) == 1
    w.now[0] += 10800                         # the next due time after the last one
    w.d.tick()
    ex = w.store.executions(sid)
    assert len(ex) == 2 and len({e["fire_key"] for e in ex}) == 2


def test_overlap_skip_leaves_the_previous_run_alone(world):
    w = world
    sid = activate(w, command())
    w.now[0] = w.store.schedule(sid)["next_fire_at"]
    w.d.tick()
    w.now[0] += 3600
    w.d.tick()
    ex = w.store.executions(sid)              # newest first
    assert (ex[1]["state"], ex[0]["state"], ex[0]["reason"]) == ("queued", "skipped", "the previous run has not finished")


def test_overlap_queue_one_waits_for_a_free_slot(world):
    w = world
    sid = activate(w, command(overlap="queue_one"))
    w.now[0] = w.store.schedule(sid)["next_fire_at"]
    w.d.tick()
    finish(w, w.store.executions(sid)[0]["id"], "succeeded")
    w.now[0] += 3600
    w.d.tick()
    assert len([e for e in w.store.executions(sid) if e["state"] == "queued"]) == 1
    w.now[0] += 3600
    w.d.tick()
    ex = w.store.executions(sid)              # newest first
    assert (ex[1]["state"], ex[0]["state"], ex[0]["reason"]) == ("queued", "skipped", "one run is already waiting")


def test_overlap_cancel_previous_cancels_the_queued_run(world):
    w = world
    sid = activate(w, command(overlap="cancel_previous", retry={"idempotent": True}))
    w.now[0] = w.store.schedule(sid)["next_fire_at"]
    w.d.tick()
    w.now[0] += 3600
    w.d.tick()
    ex = w.store.executions(sid)              # newest first
    assert (ex[1]["state"], ex[0]["state"]) == ("cancelled", "queued")


def test_a_definition_edited_after_approval_is_deactivated(world):
    w = world
    sid = activate(w, command())
    w.now[0] = w.store.schedule(sid)["next_fire_at"]
    w.d.tick()
    xid = w.store.executions(sid)[0]["id"]
    f = definitions.definition_file(w.paths, sid)
    f.write_text(f.read_text() + "# edited after approval\n")
    w.d.tick()
    assert w.store.execution(xid)["state"] == "cancelled" and w.store.schedule(sid)["next_fire_at"] is None
    assert any(n["kind"] == "deactivated" for n in records.inbox(w.store._db))
    w.now[0] += 7200
    w.d.tick()
    assert len(w.store.executions(sid)) == 1


def test_disable_and_enable_without_a_deactivated_message(world):
    w = world
    sid = activate(w, command())
    w.now[0] = w.store.schedule(sid)["next_fire_at"]
    w.d.tick()
    xid = w.store.executions(sid)[0]["id"]
    assert definitions.disable(w.paths, sid)
    w.d.tick()
    assert w.store.execution(xid)["state"] == "cancelled" and w.store.schedule(sid)["next_fire_at"] is None
    assert not any(n["kind"] == "deactivated" for n in records.inbox(w.store._db))
    plan = definitions.stage_enable(w.paths, sid)
    changes.apply(w.paths, plan["id"], channel="gui")
    w.d.tick()
    assert w.store.schedule(sid)["next_fire_at"]
    w.now[0] = max(w.now[0], w.store.schedule(sid)["next_fire_at"])
    w.d.tick()
    assert len(w.store.executions(sid)) == 2


def test_paused_schedules_do_not_catch_up(world):
    w = world
    sid = activate(w, command())
    base = w.store.schedule(sid)["next_fire_at"]
    w.store.pause(sid, "maintenance")
    w.now[0] = base + 4200                    # a due time passes while paused
    w.d.tick()
    assert w.store.executions(sid) == []
    w.store.resume(sid)
    w.d.tick()
    assert w.store.executions(sid) == [] and w.store.schedule(sid)["next_fire_at"] == base + 7200
    w.now[0] = base + 7200
    w.d.tick()
    assert len(w.store.executions(sid)) == 1


def test_expires_at_ends_a_schedule(world):
    w = world
    end = seoul(int(time.time()) + 5400)      # 90 minutes ahead, local time there
    activate(w, command("oncejob", trigger={"type": "once", "at": seoul(int(time.time()) + 120), "timezone": "Asia/Seoul"}, expires_at=end))
    w.now[0] = w.store.schedule("oncejob")["next_fire_at"]
    w.d.tick()
    assert len(w.store.executions("oncejob")) == 1 and w.store.schedule("oncejob")["next_fire_at"] is None
    activate(w, command("ivjob", trigger={"type": "interval", "every_seconds": 3600, "timezone": "Asia/Seoul"}, expires_at=end))
    w.now[0] = w.store.schedule("ivjob")["next_fire_at"]
    w.d.tick()
    assert len(w.store.executions("ivjob")) == 1 and w.store.schedule("ivjob")["next_fire_at"] is None


def test_max_running_one_spawns_only_one_host(world):
    w = world
    (w.paths.config / "scheduler.yaml").write_text(yaml.safe_dump({"schema_version": 1, "max_running": 1}))
    a, b = activate(w, command("a")), activate(w, command("b"))
    w.now[0] = max(w.store.schedule(a)["next_fire_at"], w.store.schedule(b)["next_fire_at"])
    w.d.tick()
    assert len(w.spawned) == 1 and (xid := w.spawned[0][0])
    finish(w, xid, "succeeded")
    w.d.hosts[xid][0].gone = True             # the fake host is gone
    w.d.tick()
    assert len(w.spawned) == 2 and w.spawned[1][0] != xid


def test_no_room_waits_and_runs_when_there_is_room(world):
    w = world
    sid = activate(w, command())
    w.room.why = "no room"
    w.now[0] = w.store.schedule(sid)["next_fire_at"]
    w.d.tick()
    e = w.store.executions(sid)[0]
    assert (e["state"], e["reason"], w.spawned) == ("waiting_resources", "no room", [])
    w.room.why = None
    w.d.tick()
    e = w.store.execution(e["id"])
    assert e["state"] == "queued" and w.spawned == [(e["id"], None)]


def test_notifications_dedupe_per_hour_and_follow_the_events(world):
    w = world
    sid = activate(w, agent())
    finish(w, fire_now(w, sid, "k1"), "failed")
    finish(w, fire_now(w, sid, "k2"), "failed")
    w.d.tick()
    failed = [n for n in records.inbox(w.store._db) if n["kind"] == "failed"]
    assert len(failed) == 1 and failed[0]["count"] == 2 and "look around" not in failed[0]["title"]
    finish(w, fire_now(w, sid, "k3"), "succeeded")
    w.d.tick()
    assert not any(n["kind"] == "succeeded" for n in records.inbox(w.store._db))
    loud = activate(w, command("loud", notify={"events": ["succeeded"]}))
    finish(w, fire_now(w, loud, "k1"), "succeeded")
    w.d.tick()
    assert any(n["kind"] == "succeeded" for n in records.inbox(w.store._db))


def test_one_broken_definition_file_does_not_stop_the_others(world):
    w = world
    sid = activate(w, command())
    (w.paths.schedules / "broken.yaml").write_text("id: broken\ntrigger: [oops\n")
    w.now[0] = w.store.schedule(sid)["next_fire_at"]
    w.d.tick()
    assert len(w.store.executions(sid)) == 1


def test_tick_returns_at_most_fifteen_seconds(world):
    w = world
    assert w.d.tick() == daemon.TICK          # nothing scheduled
    activate(w, command())
    w.now[0] = w.store.schedule("job")["next_fire_at"] - 10
    assert 0.5 <= w.d.tick() < 15             # a due time is near


def test_recover_replaces_a_gone_host_and_leaves_a_live_one(world):
    w = world
    sid = activate(w, command())
    w.now[0] = w.store.schedule(sid)["next_fire_at"]
    w.d.tick()
    xid = w.store.executions(sid)[0]["id"]
    del w.d.hosts[xid]                        # as if the daemon had restarted
    fence = w.store.claim(xid, "old", 60, free_pid(), "gone")
    w.now[0] += 120                           # the lease has expired
    w.d.tick()
    assert (xid, fence) in w.spawned
    xid2 = fire_now(w, sid, "k2")
    w.store.claim(xid2, "me", 60, os.getpid(), owned.process_started(os.getpid()))
    w.now[0] += 120
    w.d.tick()
    assert xid2 not in [x for x, _ in w.spawned] and w.store.execution(xid2)["state"] == "running"


def test_an_unreadable_command_list_stops_new_runs_but_loses_nothing(world):
    w = world
    sid = activate(w, command())
    xid = fire_now(w, sid, "k")
    w.room.why = "closed"
    f = w.paths.config / "commands.yaml"
    good = f.read_text()
    f.write_text("commands: [")
    w.now[0] = w.store.schedule(sid)["next_fire_at"]
    w.d.tick()
    assert w.store.execution(xid)["state"] in ("queued", "waiting_resources") and len(w.store.executions(sid)) == 1
    assert records.inbox(w.store._db) == []
    f.write_text(good)
    w.d.tick()
    assert len(w.store.executions(sid)) == 2
