"""Waiting for a busy local model: order, dead waiters, other homes, and finishing a switch whose process died."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from atlas_core import api, config, coordination as coord, local_models, runner

NAME = "local-llm:127.0.0.1:18080"
WAITER = """
import sys, time
from atlas_core import coordination as c
fh = c.wait(sys.argv[1], seconds=float(sys.argv[3]), priority=sys.argv[2], label=sys.argv[4], poll=0.05)
if fh: open(sys.argv[5], "a").write(sys.argv[4] + "\\n"); time.sleep(0.2)
sys.exit(0 if fh else 3)
"""


@pytest.fixture
def folder(tmp_path, monkeypatch):
    monkeypatch.setenv("ATLAS_COORDINATION_DIR", str(tmp_path / "c"))
    started = []

    def waiter(label, priority="normal", seconds=20):
        n = len(coord.waiting(NAME))
        p = subprocess.Popen([sys.executable, "-c", WAITER, NAME, priority, str(seconds), label, str(tmp_path / "order")],
                             env={**os.environ, "PYTHONPATH": str(Path(coord.__file__).parents[1])})
        started.append(p)
        until(lambda: len(coord.waiting(NAME)) == n + 1)
        return p
    yield tmp_path, waiter
    for p in started:
        p.kill()
        p.wait()


def until(what, seconds=10):
    end = time.monotonic() + seconds
    while not what():
        assert time.monotonic() < end, "it did not happen in time"
        time.sleep(0.02)


def test_turns_follow_urgency_then_arrival(folder):
    tmp, waiter = folder
    slot = coord.acquire(NAME)
    ps = [waiter("late work", "background"), waiter("first", "normal"), waiter("second", "normal"), waiter("person", "interactive")]
    assert [w["label"] for w in coord.waiting(NAME)] == ["person", "first", "second", "late work"]
    coord.release(slot)
    assert [p.wait(20) for p in ps] == [0] * 4
    assert (tmp / "order").read_text().split("\n")[:4] == ["person", "first", "second", "late work"]
    assert coord.waiting(NAME) == [] and list((tmp / "c" / f"{NAME.replace(':', '_')}.queue").iterdir()) == []


def test_nobody_waits_forever(folder, monkeypatch):
    """Background work that waited longer than its handicap goes before a new interactive request."""
    now = time.time_ns()
    monkeypatch.setattr(coord.time, "time_ns", lambda: now - 3 * coord.AGING * 10**9 - 10**9)
    _, a = coord._enter(NAME, "background", "old", "")
    monkeypatch.setattr(coord.time, "time_ns", lambda: now)
    _, b = coord._enter(NAME, "interactive", "new", "")
    assert [w["label"] for w in coord.waiting(NAME)] == ["old", "new"]
    a.close(), b.close()


def test_who_does_not_wait_does_not_push_in(folder):
    _, waiter = folder
    slot = coord.acquire(NAME)
    ticket, lock = coord._enter(NAME, "background", "waiting", "")
    coord.release(slot)
    assert coord.acquire(NAME) is None                          # free, but somebody was first
    assert (mine := coord.acquire(NAME, ticket=ticket)) is not None
    lock.close(), coord.release(mine)


def test_a_killed_waiter_is_no_obstacle(folder):
    _, waiter = folder
    slot = coord.acquire(NAME)
    p = waiter("gone", "interactive")
    p.send_signal(signal.SIGKILL)
    p.wait()
    assert coord.waiting(NAME) == []
    coord.release(slot)
    coord.release(coord.acquire(NAME))


def test_waiting_ends_in_time_and_on_request(folder):
    slot = coord.acquire(NAME)
    t = time.monotonic()
    assert coord.wait(NAME, seconds=0.3, poll=0.05) is None and 0.25 < time.monotonic() - t < 3
    assert coord.wait(NAME, seconds=30, poll=0.05, cancelled=lambda: True) is None

    def stop():
        raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        coord.wait(NAME, seconds=30, cancelled=stop)
    assert coord.waiting(NAME) == []
    coord.release(slot)
    with pytest.raises(coord.CoordinationError, match="priority"):
        coord.wait(NAME, seconds=1, priority="now")


def test_a_persons_reservation_is_not_waited_for(folder):
    coord.hold(NAME, reason="benchmark", by="owner")
    t = time.monotonic()
    with pytest.raises(coord.Held):
        coord.wait(NAME, seconds=30)
    assert time.monotonic() - t < 2


def test_an_on_demand_model_is_waited_for(folder):
    coord.hold(NAME, reason="on-demand model", by="j_00000000000000aa", kind=coord.SWITCH)
    threading.Timer(0.4, coord.unhold, [NAME]).start()
    fh = coord.wait(NAME, seconds=10, poll=0.05)
    assert fh is not None
    coord.release(fh)


# ---- a switch whose process died

@pytest.fixture
def server(folder, monkeypatch):
    up, calls = {"primary": False}, []

    def control(spec, action, log, timeout):
        calls.append(action)
        up["primary"] = True
    monkeypatch.setattr(local_models, "_primary_ready", lambda s: up["primary"])
    monkeypatch.setattr(local_models, "_http", lambda *a: None)
    monkeypatch.setattr(local_models, "_empty_models", lambda *a: calls.append("empty"))
    monkeypatch.setattr(local_models, "_control", control)
    prov = {"endpoint": "http://127.0.0.1:18080/v1", "model_switch_control": "/x", "models": [{"id": "big", "on_demand": {"endpoint": "http://127.0.0.1:18081/v1"}}]}
    return prov, up, calls


def leftover(**more):
    return coord.hold(NAME, reason="on-demand model big", by="j_00000000000000aa", kind=coord.SWITCH, **more)


def test_a_switch_that_goes_on_is_left_alone(server):
    prov, up, calls = server
    slot = coord.acquire(NAME)                                  # the switch's guardian keeps this until it is done
    leftover(phase="on-demand model in use")
    up["primary"] = True
    assert local_models.recover(prov, NAME) is False
    assert coord.active_hold(NAME) and not calls
    coord.release(slot)


def test_an_interrupted_switch_is_finished(server):
    prov, up, calls = server
    leftover(phase="loading")
    assert local_models.recover(prov, NAME) is True
    assert calls == ["empty", "start"] and coord.active_hold(NAME) is None
    coord.release(coord.acquire(NAME))


def test_a_persons_reservation_is_never_lifted(server):
    prov, up, calls = server
    up["primary"] = True
    coord.hold(NAME, reason="benchmark", by="owner")
    with pytest.raises(local_models.SwitchError, match="only by whoever"):
        local_models.recover(prov, NAME)
    assert coord.active_hold(NAME)


def test_the_hold_stays_when_the_main_server_does_not_return(server, monkeypatch):
    prov, up, calls = server
    leftover(phase="loading")
    monkeypatch.setattr(local_models, "_control", lambda *a: None)
    with pytest.raises(local_models.SwitchError, match="did not come back"):
        local_models.recover(prov, NAME)
    assert coord.active_hold(NAME)["phase"] == "failed"
    assert coord.acquire.__name__ and coord.claim(NAME) is not None          # its lock was given back


def test_a_leftover_on_demand_server_blocks_recovery(server, monkeypatch):
    prov, up, calls = server
    up["primary"] = True
    leftover()
    monkeypatch.setattr(local_models, "_http", lambda *a: {"data": []})
    with pytest.raises(local_models.SwitchError, match="still runs"):
        local_models.recover(prov, NAME)
    assert coord.active_hold(NAME)


def test_a_failed_restoration_is_not_repeated_by_an_ordinary_run(server):
    prov, up, calls = server
    leftover(phase="failed")
    runner._finish_switch(prov, NAME)
    assert not calls and coord.active_hold(NAME)
    up["primary"] = True                                        # somebody repaired it: then it is only a leftover
    runner._finish_switch(prov, NAME)
    assert not calls and coord.active_hold(NAME) is None


def test_a_leftover_of_an_older_version_is_finished_too(server):
    prov, up, calls = server
    coord.hold(NAME, reason="Atlas on-demand model big", by="j_00000000000000aa")          # no kind, no phase
    runner._finish_switch(prov, NAME, patient=False)             # who cannot wait does not start a server
    assert not calls and coord.active_hold(NAME)
    runner._finish_switch(prov, NAME)
    assert calls == ["empty", "start"] and coord.active_hold(NAME) is None


def test_a_running_switch_cannot_be_released_by_hand(server):
    slot = coord.acquire(NAME)
    leftover(phase="loading")
    with pytest.raises(api.AtlasError, match="going on"):
        api.release_resource(NAME)
    coord.release(slot)
    assert api.release_resource(NAME)["released"]


def test_on_demand_programs_count_as_model_servers():
    models = [{"id": "a", "on_demand": {"argv": ["/opt/bin/bigserver", "serve"]}}, {"id": "b", "on_demand": {"argv": ["/usr/bin/python3", "x.py"]}}, {"id": "c"}]
    assert local_models.server_names({"model_processes": ["mine"], "models": models}) == ["mine", "bigserver"]


def test_requests_of_other_programs_are_finished_before_a_switch(server, monkeypatch):
    prov, up, calls = server
    busy = iter([["1"], ["1"], []])
    monkeypatch.setattr(local_models, "_clients", lambda e: next(busy))
    monkeypatch.setattr(local_models, "_closed", lambda *a: False)
    local_models._drain({"primary_endpoint": prov["endpoint"]}, None)
    monkeypatch.setattr(local_models, "_clients", lambda e: ["1"])
    with pytest.raises(local_models.SwitchError, match="was not stopped"):
        local_models._drain({"primary_endpoint": prov["endpoint"], "drain_seconds": 0}, None)


def test_connections_to_a_server_are_seen():
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        url = f"http://127.0.0.1:{s.getsockname()[1]}/v1"
        assert local_models._clients(url) == []
        with socket.create_connection(s.getsockname()):
            assert local_models._clients(url) == [str(os.getpid())]


@pytest.mark.parametrize("hold,used,healthy,want", [
    (None, False, True, "ready"), (None, True, True, "busy"), (None, False, False, "offline"),
    ({"by": "owner", "reason": "benchmark"}, False, True, "reserved"),
    ({"kind": "model_switch", "phase": "switching"}, True, False, "switching"),
    ({"kind": "model_switch", "phase": "loading"}, True, False, "loading"),
    ({"kind": "model_switch", "phase": "on-demand model in use"}, True, False, "on_demand"),
    ({"kind": "model_switch", "phase": "restoring"}, True, False, "switching"),
    ({"kind": "model_switch", "phase": "failed"}, False, False, "failed"),
    ({"by": "j_00000000000000aa"}, False, True, "stale")])
def test_states_are_told_apart(monkeypatch, hold, used, healthy, want):
    monkeypatch.setattr(local_models.resolver, "probe_provider", lambda p: {"healthy": healthy})
    monkeypatch.setattr(local_models, "_command_lines", lambda extra=(): [])
    row = {"hold": hold, "in_use": [{"label": "a run", "since": "now"}] if used else []}
    assert local_models.state({"endpoint": "http://127.0.0.1:18080/v1"}, row)[0] == want


def test_a_starting_server_is_loading_not_offline(monkeypatch):
    monkeypatch.setattr(local_models.resolver, "probe_provider", lambda p: {"healthy": False})
    monkeypatch.setattr(local_models, "_command_lines", lambda extra=(): ["/x/llama-server --port 18080"])
    assert local_models.state({"endpoint": "http://127.0.0.1:18080/v1"}, {})[0] == "loading"


def test_states_are_shown_where_programs_cannot_be_listed(monkeypatch):
    def refused(extra=()):
        raise PermissionError(1, "Operation not permitted", "/bin/ps")
    monkeypatch.setattr(local_models.resolver, "probe_provider", lambda p: {"healthy": False})
    monkeypatch.setattr(local_models, "_command_lines", refused)
    assert local_models.state({"endpoint": "http://127.0.0.1:18080/v1"}, {})[0] == "offline"


# ---- the home's policy

def test_policy_names_waiting_time_and_urgency_per_caller(atlas_env):
    f = atlas_env.config / "policy.yaml"
    f.write_text("schema_version: 1\nqueue:\n  default: {wait_seconds: 60}\n  callers:\n    chat: {wait_seconds: 20, priority: interactive}\n")
    assert runner.queue_rule(atlas_env, "chat") == {"wait_seconds": 20, "priority": "interactive"}
    assert runner.queue_rule(atlas_env, None) == {"wait_seconds": 60, "priority": "normal"}
    f.write_text("schema_version: 1\nqueue:\n  default: {priority: first}\n")
    with pytest.raises(config.ConfigError):
        config.policy(atlas_env)


def test_without_a_policy_nothing_waits(atlas_env):
    assert runner.queue_rule(atlas_env, "claude")["wait_seconds"] == 0
