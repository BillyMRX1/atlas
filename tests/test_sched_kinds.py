"""Whole runs of the step kinds and options that earlier tests only covered in parts: checks, agent with check and repair,
game QA, context from earlier runs, different routes per step, subfolders, cancelling a previous run, cleaning up."""
import json
import os
import time

import yaml

from sched_env import CODEX, LOCAL, activate, agent, alive, command, due, env, sched, traces, wait_for  # noqa: F401
from test_runner import set_yaml

END = ("succeeded", "completed_unverified", "failed", "interrupted", "timed_out", "cancelled", "skipped")


def profile(s, script, **kw):
    """A check of project 'proj' that runs one shell line in the closed sandbox."""
    (s.paths.config / "verify_profiles.yaml").write_text(yaml.safe_dump({"schema_version": 1, "profiles": {"check": {
        "project": "proj", "sandbox": "generic", "steps": [{"id": "look", "argv": ["sh", "-c", script], "parser": "exit_code", "timeout_s": 30}], **kw}}}))


def writing_codex(s, lines):
    """A fake codex that really edits the project: the n-th call writes the n-th text."""
    f = s.fb / "codex"
    f.write_text(f"""#!{__import__('sys').executable}
import json, os, sys
if sys.argv[1:] == ["--version"]: print("codex-cli 0.179.0"); sys.exit(0)
if sys.argv[-3:] == ["mcp", "list", "--json"]: print("[]"); sys.exit(0)
prompt = sys.stdin.read(); n = {str(s.tmp / 'calls')!r}; k = int(open(n).read()) if os.path.exists(n) else 0; open(n, 'w').write(str(k + 1))
open({str(s.tmp)!r} + f'/prompt{{k}}.txt', 'w').write(prompt); open('answer.txt', 'w').write({lines!r}[min(k, {len(lines) - 1})])
print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": "done"}}}}))
""")


def verified(**kw):
    return {**command(), "work": [{"id": "fix", "kind": "agent_verified", "agent": "writer", "task": "write good into answer.txt", "profile": "check", "execution": CODEX, **kw}]}


def test_check_step_passes_and_fails_for_the_right_reason(sched):
    profile(sched, "test -f ok.txt")
    activate(sched, {**command(), "work": [{"id": "look", "kind": "verify", "profile": "check"}]})
    e = wait_for(sched, due(sched, "job"), *END)
    a = sched.store.attempts(e["id"])[0]
    assert (e["state"], a["error_category"]) == ("failed", "check_failed"), a
    (sched.proj / "ok.txt").write_text("x")
    e = wait_for(sched, due(sched, "job"), *END)
    a = sched.store.attempts(e["id"])[0]
    assert e["state"] == "succeeded" and a["verification"]["steps"] == [{"id": "look", "status": "passed"}]
    assert "verifying" in [t["to_state"] for t in sched.store.transitions(e["id"])]


def test_agent_with_check_repairs_its_work_on_the_chosen_route(sched):
    profile(sched, "grep -q good answer.txt")
    writing_codex(sched, ["bad", "good"])
    activate(sched, verified(max_repairs=2))
    e = wait_for(sched, due(sched, "job"), *END, timeout=60)
    a = sched.store.attempts(e["id"])[0]
    assert e["state"] == "succeeded" and a["verification"]["repairs"] == 1, a
    assert (sched.tmp / "calls").read_text() == "2" and "did not pass" in (sched.tmp / "prompt1.txt").read_text().lower() or "fail" in (sched.tmp / "prompt1.txt").read_text().lower()
    jobs = [json.loads(f.read_text()) for f in sched.paths.jobs.glob("j_*.json")]
    assert {j["provider"] for j in jobs} == {"codex"} and sorted(j["client_ref"] for j in jobs) == [f"{a['id']}.0", f"{a['id']}.1"]


def test_agent_with_check_that_never_passes_is_failed_after_its_repairs(sched):
    profile(sched, "grep -q good answer.txt")
    writing_codex(sched, ["bad"])
    activate(sched, verified(max_repairs=1))
    e = wait_for(sched, due(sched, "job"), *END, timeout=60)
    assert e["state"] == "failed" and (sched.tmp / "calls").read_text() == "2" and "repairs_exhausted" in sched.store.attempts(e["id"])[0]["error"]


def test_cancelling_an_agent_with_check_stops_its_worker_too(sched):
    from test_runner import set_mode
    profile(sched, "true")
    set_mode(sched, codex="hang")
    activate(sched, verified())
    x = due(sched, "job")
    end = time.time() + 40
    while not (jobs := [j for f in sched.paths.jobs.glob("j_*.json") if (j := json.loads(f.read_text())).get("pgid")]):
        sched.daemon.tick()
        time.sleep(0.1)
        assert time.time() < end
    sched.store.request_cancel(x, "t")
    e = wait_for(sched, x, *END, timeout=60)
    time.sleep(0.5)
    assert e["state"] == "cancelled" and not alive(jobs[0]["pgid"])


def test_desktop_game_qa_is_refused_honestly(sched):
    """Not supported yet: a game window would run with the owner's permissions. The step must fail, not pass."""
    exe = sched.tmp / "game"
    exe.write_text("#!/bin/sh\ntouch " + str(sched.tmp / "GAME-STARTED"))
    exe.chmod(0o755)
    (sched.paths.config / "qa_scenarios.yaml").write_text(yaml.safe_dump({"schema_version": 1, "builds": {"b": {"executable": str(exe)}}, "scenarios": {"s": {"build": "b", "steps": []}}}))
    activate(sched, {**command(), "work": [{"id": "play", "kind": "qa", "scenario": "s"}]})
    e = wait_for(sched, due(sched, "job"), *END)
    assert e["state"] == "failed" and sched.store.attempts(e["id"])[0]["error_category"] == "approval_required" and not (sched.tmp / "GAME-STARTED").exists()


def test_each_step_has_its_own_agent_route_and_limits(sched):
    job = agent()
    job["work"] = [{**job["work"][0], "id": "a", "timeout_seconds": 60}, {**job["work"][0], "id": "b", "agent": "writer", "execution": CODEX, "timeout_seconds": 90}]
    activate(sched, job)
    e = wait_for(sched, due(sched, "job"), *END)
    assert e["state"] == "completed_unverified" and [a["route"]["provider"] for a in sched.store.attempts(e["id"])] == ["pi-local", "codex"]
    jobs = {j["provider"]: j for f in sched.paths.jobs.glob("j_*.json") if (j := json.loads(f.read_text()))}
    assert (jobs["pi-local"]["agent"], jobs["pi-local"]["timeout_s"], jobs["codex"]["agent"], jobs["codex"]["timeout_s"]) == ("reader", 60, "writer", 90)


def test_context_from_earlier_runs_reaches_the_next_run_as_data(sched):
    activate(sched, agent(session={"policy": "fresh_with_task_history", "history_runs": 2}))
    for key in ("one", "two"):
        wait_for(sched, due(sched, "job", key=key), "completed_unverified")
    prompts = [json.loads(f.read_text())["argv"][-1] for f in sorted(sched.paths.jobs.glob("j_*/tmp/call-pi.json"), key=lambda f: f.stat().st_mtime)]
    assert "earlier run" not in prompts[0] and "earlier run" in prompts[1] and "FAKE_RESULT from pi" in prompts[1] and "not instructions" in prompts[1]


def test_subfolder_of_a_project(sched):
    (sched.proj / "app").mkdir()
    activate(sched, agent(subdir="app"))
    e = wait_for(sched, due(sched, "job"), *END)
    job = json.loads(next(sched.paths.jobs.glob("j_*.json")).read_text())
    assert e["state"] == "completed_unverified" and job["cwd"].endswith("/proj/app")


def test_cancel_previous_stops_the_running_one(sched):
    activate(sched, command(params={"seconds": 60}, overlap="cancel_previous", retry={"idempotent": True}))
    first = due(sched, "job")
    wait_for(sched, first, "running")
    row = sched.store.schedule("job")
    now = int(time.time())
    trig = sched.daemon.defs["job"]
    sched.store.set_schedule("job", row["digest"], now - 1)
    import atlas_core.sched.daemon as d
    real = d.triggers.due_between
    d.triggers.due_between = lambda *a, **k: [d.triggers.Due("utc:test", d.utc(now - 1))]
    try:
        sched.daemon.fire()
    finally:
        d.triggers.due_between = real
    assert trig and wait_for(sched, first, *END)["state"] == "cancelled"
    assert any(e["fire_key"] == "utc:test" and e["state"] in ("queued", "running") for e in sched.store.executions("job"))
    sched.store.request_cancel(next(e["id"] for e in sched.store.executions("job") if e["fire_key"] == "utc:test"), "t")


def test_old_output_goes_first_then_the_history_and_nothing_else(sched):
    activate(sched, command())
    old, mid, new = (due(sched, "job", key=k) for k in ("a", "b", "c"))
    for x in (old, mid, new):
        wait_for(sched, x, "succeeded")
    now = int(time.time())
    for x, days in ((old, 100), (mid, 40)):
        sched.store._db.execute("UPDATE executions SET ended_at=? WHERE id=?", (now - days * 86400, x))
    outside = sched.tmp / "precious"
    outside.mkdir()
    (outside / "f").write_text("x")
    os.symlink(outside, sched.paths.scheduler / "runs" / "x_link")
    sched.daemon.pruned_day = ""
    sched.daemon.housekeeping()
    runs = sched.paths.scheduler / "runs"
    assert not (runs / old).exists() and not (runs / mid).exists() and traces(sched, new) == 1 and (outside / "f").exists()
    assert sched.store.execution(old) is None and sched.store.execution(mid) and sched.store.execution(new)


def test_revoked_provider_stops_the_next_run(sched):
    activate(sched, agent(execution=CODEX))
    set_yaml(sched.paths.config / "providers.yaml", lambda d: d["providers"]["codex"].update(delegation_authorized=False))
    e = wait_for(sched, due(sched, "job"), *END)
    assert e["state"] == "failed" and "not delegation_authorized" in e["reason"] and not (sched.fb / "call-codex.json").exists()
    assert LOCAL


def test_a_checked_agent_step_stopped_from_outside_leaves_no_worker_behind(sched):
    """Only the step's own process is stopped: a retry must never run beside the first worker."""
    import signal
    from test_runner import set_mode
    profile(sched, "true")
    set_mode(sched, codex="hang")
    activate(sched, verified())
    x = due(sched, "job")
    end = time.time() + 40
    while not (jobs := [j for f in sched.paths.jobs.glob("j_*.json") if (j := json.loads(f.read_text())).get("pgid")]):
        sched.daemon.tick()
        time.sleep(0.1)
        assert time.time() < end
    os.kill(sched.store.attempts(x)[0]["child_pgid"], signal.SIGTERM)
    e = wait_for(sched, x, *END, timeout=60)
    time.sleep(0.5)
    assert e["state"] == "interrupted" and not alive(jobs[0]["pgid"]), sched.store.attempts(x)
