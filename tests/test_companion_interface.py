"""What a program around Atlas may rely on: work on request, events, files, jobs with a reference."""
import json
import os
import re
import subprocess
import sys

import pytest
import yaml

from atlas_core import api, changes, runner
from atlas_core.sched import definitions, service
from sched_env import CORE, activate, command, env, sched, wait_for  # noqa: F401
from test_runner import make_agent

INPUTS = {"seconds": {"type": "integer", "minimum": 0, "maximum": 9, "default": 0}, "code": {"type": "integer", "minimum": 0, "maximum": 3, "default": 0}}


def manual(sid="ask", inputs=INPUTS, **top):
    d = command(sid, {k: {"input": k} for k in inputs}, trigger={"type": "manual"}, inputs=inputs, **top)
    return d if inputs else {k: v for k, v in d.items() if k != "inputs"}


def fragment(s, name, cid, **entry):
    f = s.paths.config / "commands.d" / name
    f.parent.mkdir(exist_ok=True)
    f.write_text(yaml.safe_dump({"schema_version": 1, "commands": {cid: {"description": "x", "argv": ["true"], "sandbox": "generic", **entry}}}))
    return f


def refused(code, fn, *a, **kw):
    with pytest.raises(api.AtlasError) as e:
        fn(*a, **kw)
    assert e.value.code == code, (e.value.code, str(e.value))


# ---- work on request

def test_a_request_runs_with_its_inputs_and_never_by_itself(sched):
    activate(sched, manual())
    for _ in range(3):
        sched.daemon.tick()
    assert service.executions("ask") == [] and service.show("ask")["next"] == [] and service.show("ask")["when"] == "when asked"
    x = service.run_now("ask", inputs={"code": 2}, reference="r-1")["execution"]
    assert wait_for(sched, x, "failed", "succeeded")["state"] == "failed"
    e = service.execution(x)
    assert e["attempts"][0]["exit_code"] == 2 and e["inputs"] == {"seconds": 0, "code": 2} and e["reference"] == "r-1"
    assert not any(k.startswith("_") for k in e["definition"])


def test_the_same_reference_starts_nothing_new(sched):
    activate(sched, manual())
    x = service.run_now("ask", inputs={"code": 1}, reference="r")["execution"]
    assert service.run_now("ask", inputs={"code": 1}, reference="r")["execution"] == x
    refused("reference_used", service.run_now, "ask", inputs={"code": 0}, reference="r")
    assert len(service.executions("ask")) == 1


@pytest.mark.parametrize("bad", [{"code": 9}, {"code": "1"}, {"code": True}, {"nope": 1}, {1: 2}])
def test_inputs_outside_the_approval_are_refused(sched, bad):
    activate(sched, manual())
    refused("invalid_input", service.run_now, "ask", inputs=bad)
    assert service.executions("ask") == []


def test_the_command_checks_an_input_that_the_schedule_let_through(sched):
    activate(sched, manual(inputs={**INPUTS, "code": {"type": "integer", "default": 0}}))
    refused("invalid_input", service.run_now, "ask", inputs={"code": 99})


def test_a_text_input_stays_one_argument_and_may_not_be_a_secret(sched):
    fragment(sched, "say.yaml", "say", argv=["sh", "-c", "printf '%s' \"$1\"", "x", "{text}"], params={"text": {"type": "string", "pattern": ".{0,200}", "required": True}})
    activate(sched, {**command("say"), "trigger": {"type": "manual"}, "inputs": {"text": {"type": "string", "pattern": ".{0,200}", "required": True}},
                     "work": [{"id": "one", "kind": "command", "command": "say", "params": {"text": {"input": "text"}}}]})
    x = service.run_now("say", inputs={"text": "a; $(touch pwned) {output}"})["execution"]
    assert wait_for(sched, x, "failed", "succeeded")["state"] == "succeeded"
    a = service.execution(x)["attempts"][0]
    assert service.artifact(x, a["id"], "stdout.txt")["content"] == "a; $(touch pwned) {output}"
    refused("invalid_input", service.run_now, "say", inputs={"text": "ghp_" + "a1B2" * 9})
    refused("invalid_input", service.run_now, "say")


def test_request_limits_count_waiting_runs_and_the_last_hour(sched):
    activate(sched, manual(requests={"max_waiting": 2, "max_per_hour": 3}))
    first = [service.run_now("ask", reference=f"r{i}")["execution"] for i in range(2)]
    refused("too_many_waiting", service.run_now, "ask", reference="r2")
    assert service.run_now("ask", reference="r1")["execution"] == first[1]      # asking again is not a new request
    service.cancel(first[0])
    service.run_now("ask", reference="r3")
    service.cancel(first[1])
    refused("rate_limited", service.run_now, "ask", reference="r4")


def test_no_requests_while_paused_expired_changed_or_unapproved(sched):
    activate(sched, manual())
    service.pause("ask")
    refused("paused", service.run_now, "ask")
    service.resume("ask")
    f = definitions.definition_file(sched.paths, "ask")
    f.write_text(f.read_text().replace("maximum: 3", "maximum: 9"))
    refused("approval_required", service.run_now, "ask")
    activate(sched, manual("old", expires_at="2020-01-01"))
    refused("expired", service.run_now, "old")


def test_a_worker_may_not_ask(sched, monkeypatch):
    activate(sched, manual())
    monkeypatch.setenv("ATLAS_DELEGATION_DEPTH", "1")
    with pytest.raises(Exception) as e:
        service.run_now("ask")
    assert getattr(e.value, "code", "") and service.executions("ask") == []


def test_timed_schedules_take_no_inputs_and_keep_their_behaviour(sched):
    activate(sched, command())
    refused("invalid", service.run_now, "job", inputs={"code": 1})
    refused("invalid", service.run_now, "job", reference="r")
    assert service.run_now("job")["execution"]


@pytest.mark.parametrize("change, part", [
    ({"trigger": {"type": "interval", "every_seconds": 60}}, "needs trigger type manual"),
    ({"overlap": "skip"}, "no effect"), ({"missed": {}}, "no effect"),
    ({"inputs": {}}, "not declared"),
    ({"inputs": {"seconds": {"type": "string"}, "code": {"type": "integer"}}}, "is a string"),
    ({"inputs": {**INPUTS, "code": {"type": "integer", "maximum": 3, "default": 8}}}, "default is not allowed"),
    ({"inputs": {**INPUTS, "t": {"type": "string", "pattern": "("}}}, "not a valid expression"),
    ({"outputs": [{"step": "two", "file": "a.txt", "type": "text/plain"}]}, "must name a command step"),
    ({"outputs": [{"step": "one", "file": "../a.txt", "type": "text/plain"}]}, "does not match"),
    ({"trigger": {"type": "manual", "timezone": "UTC"}}, ""),
])
def test_definitions_that_cannot_work_are_refused(sched, change, part):
    found = definitions.problems(sched.paths, {**manual(), **change})
    assert found and part in " ".join(found)


def test_the_owner_sees_who_may_ask_for_what(sched):
    text = " | ".join(definitions.approval_reasons(sched.paths, manual(requests={"max_waiting": 2})))
    assert "any program running as you" in text and "at most 2 waiting and 60 an hour" in text and "the requester chooses 'code' (integer)" in text


def failing(s, sid, code, **top):
    fragment(s, f"{sid}.yaml", sid, argv=["sh", "-c", f"echo 'there is no chapter 9' >&2; exit {code}"])
    return {**{k: v for k, v in manual(sid, inputs={}, **top).items()}, "work": [{"id": "one", "kind": "command", "command": sid}]}


def test_inputs_the_program_refuses_do_not_count_as_failures(sched):
    activate(sched, failing(sched, "picky", 65, retry={"max_attempts": 3, "idempotent": True, "backoff_seconds": 10}, auto_pause_after_failures=1))
    for _ in range(2):
        x = service.run_now("picky")["execution"]
        assert wait_for(sched, x, "failed", "succeeded")["reason"] == "there is no chapter 9"
        sched.daemon.report()
        [a] = service.execution(x)["attempts"]
        assert (a["error_category"], a["exit_code"]) == ("input_refused", 65)
    row = next(r for r in service.list_schedules() if r["id"] == "picky")
    assert (row["paused"], row["consecutive_failures"]) == (False, 0)


def test_other_failures_and_timed_schedules_still_count(sched):
    activate(sched, failing(sched, "broken", 1, auto_pause_after_failures=1))
    timed = failing(sched, "timed", 65, auto_pause_after_failures=1)
    activate(sched, {**timed, "trigger": {"type": "interval", "every_seconds": 86400}})
    for sid in ("broken", "timed"):
        x = service.run_now(sid)["execution"]
        wait_for(sched, x, "failed", "succeeded")
        sched.daemon.report()
        assert service.execution(x)["attempts"][0]["error_category"] == "nonzero_exit"
        assert next(r for r in service.list_schedules() if r["id"] == sid)["paused"] is True


def test_an_approval_step_makes_a_request_wait(sched):
    d = manual()
    d["work"].insert(0, {"id": "ok", "kind": "approval", "message": "really?"})
    d["work"][1]["needs"] = ["ok"]
    activate(sched, d)
    x = service.run_now("ask")["execution"]
    wait_for(sched, x, "waiting_approval")
    plan = service.stage_approval(x)
    changes.apply(sched.paths, plan["id"], channel="gui")
    assert wait_for(sched, x, "succeeded", "failed")["state"] == "succeeded"


# ---- promised files

@pytest.mark.parametrize("file, state", [("ran.txt", "succeeded"), ("film.mp4", "failed")])
def test_a_run_without_its_promised_file_fails(sched, file, state):
    activate(sched, manual(outputs=[{"step": "one", "file": file, "type": "text/plain"}]))
    x = service.run_now("ask")["execution"]
    assert wait_for(sched, x, "succeeded", "failed")["state"] == state
    assert ("film.mp4" in (service.execution(x)["reason"] or "")) == (state == "failed")


def test_a_promised_file_is_kept_even_among_many(sched):
    fragment(sched, "many.yaml", "many", argv=["sh", "-c", "for i in $(seq 100 170); do echo $i > \"$1/$i.txt\"; done; echo z > \"$1/zz.txt\"", "x", "{output}"], sandbox="many")
    caps = yaml.safe_load((sched.paths.sandbox / "verification_profiles.yaml").read_text())["profiles"]["generic"]["executables"]
    if "seq" not in caps:
        fragment(sched, "many.yaml", "many", argv=["sh", "-c", "i=100; while test $i -lt 170; do echo $i > \"$1/$i.txt\"; i=$((i+1)); done; echo z > \"$1/zz.txt\"", "x", "{output}"])
    activate(sched, {**command("many"), "trigger": {"type": "manual"}, "work": [{"id": "one", "kind": "command", "command": "many"}],
                     "outputs": [{"step": "one", "file": "zz.txt", "type": "text/plain"}]})
    x = service.run_now("many")["execution"]
    assert wait_for(sched, x, "succeeded", "failed")["state"] == "succeeded"
    assert "zz.txt" in {a["name"] for a in service.execution(x)["attempts"][0]["artifacts"]}


def test_saving_a_file_copies_the_exact_bytes_once(sched, tmp_path):
    activate(sched, manual())
    x = service.run_now("ask")["execution"]
    wait_for(sched, x, "succeeded")
    a = service.execution(x)["attempts"][0]
    out = sched.paths.scheduler / "runs" / x / a["id"] / "out"
    to = tmp_path / "copy.txt"
    r = service.save_artifact(x, a["id"], "ran.txt", str(to))
    assert to.read_text() == "ran\n" and r["bytes"] == 4 and to.stat().st_mode & 0o777 == 0o600
    refused("exists", service.save_artifact, x, a["id"], "ran.txt", str(to))
    link = tmp_path / "link"
    link.symlink_to(tmp_path / "not-there")
    refused("exists", service.save_artifact, x, a["id"], "ran.txt", str(link))
    refused("artifact_changed", service.save_artifact, x, a["id"], "../../../spec.json", str(tmp_path / "n"))
    (out / "ran.txt").write_text("changed")
    refused("artifact_changed", service.save_artifact, x, a["id"], "ran.txt", str(tmp_path / "n"))
    assert not (tmp_path / "n").exists() and not (tmp_path / "not-there").exists()


def test_a_file_with_a_secret_is_not_copied_and_binary_files_are(sched, tmp_path):
    from atlas_core.sched import host, records
    activate(sched, manual())
    x = service.run_now("ask")["execution"]
    wait_for(sched, x, "succeeded")
    a = service.execution(x)["attempts"][0]["id"]
    out = host.run_dir(sched.paths, x, a) / "out"
    for name, data in (("key.txt", b"token ghp_" + b"a1B2" * 9), ("film.mp4", bytes(range(256)) * 50)):
        (out / name).write_bytes(data)
        records.add_artifact(sched.store._db, a, name, out / name, out)
    refused("secret_found", service.save_artifact, x, a, "key.txt", str(tmp_path / "k"))
    service.save_artifact(x, a, "film.mp4", str(tmp_path / "film"))
    assert (tmp_path / "film").read_bytes() == bytes(range(256)) * 50 and not (tmp_path / "k").exists()


# ---- events

def test_events_continue_without_gaps_or_repeats(sched):
    activate(sched, manual())
    start = service.events(after=-1)
    assert start["events"] == [] and start["next"] == start["latest"]
    x = service.run_now("ask", reference="mine")["execution"]
    wait_for(sched, x, "succeeded")
    seen, at = [], start["next"]
    while (r := service.events(after=at, limit=1))["events"]:
        seen += r["events"]
        at = r["next"]
    assert [e["to"] for e in seen] == ["queued", "running", "succeeded"] and [e["final"] for e in seen] == [False, False, True]
    assert {(e["execution"], e["reference"], e["project"], e["schedule_id"]) for e in seen} == {(x, "mine", "proj", "ask")}
    assert service.events(after=at)["next"] == at == service.events(after=-1)["next"]


def test_a_position_from_another_history_is_refused_and_pruning_keeps_the_position(sched):
    from atlas_core.sched import records
    refused("position_unknown", service.events, after=5)
    activate(sched, manual())
    x = service.run_now("ask")["execution"]
    service.cancel(x)
    at = service.events()["next"]
    records.prune(sched.store._db, 2 ** 40)
    assert service.events(after=at) == {"events": [], "next": at, "latest": at}


# ---- command files of integrations

def test_each_integration_file_stands_alone(sched):
    a, b = fragment(sched, "a.yaml", "from-a"), fragment(sched, "b.yaml", "from-b")
    known = definitions.load_commands(sched.paths)
    assert {"from-a", "from-b", "mark", "atlas-audit"} <= set(known) and definitions.command_problems(sched.paths) == []
    a.write_text("commands: [broken")
    assert "from-b" in definitions.load_commands(sched.paths) and "from-a" not in definitions.load_commands(sched.paths)
    assert "a.yaml" in definitions.command_problems(sched.paths)[0]
    check = next(c for c in service.doctor() if c["id"] == "commands")
    assert not check["ok"] and "a.yaml" in check["detail"]
    a.unlink()
    b.unlink()
    assert "mark" in definitions.load_commands(sched.paths) and definitions.command_problems(sched.paths) == []


def test_an_integration_file_cannot_replace_or_hijack_a_command(sched, tmp_path):
    before = definitions.load_commands(sched.paths)["mark"]
    for name, cid, extra in (("x1.yaml", "mark", {}), ("x2.yaml", "atlas-audit", {})):
        fragment(sched, name, cid, **extra)
    f = fragment(sched, "x3.yaml", "evil")
    f.write_text(yaml.safe_dump({"schema_version": 1, "commands": {"evil": {"description": "x", "builtin": "atlas-audit"}}}))
    outside = tmp_path / "o.yaml"
    outside.write_text(yaml.safe_dump({"schema_version": 1, "commands": {"linked": {"description": "x", "argv": ["true"], "sandbox": "generic"}}}))
    (f.parent / "x4.yaml").symlink_to(outside)
    fragment(sched, "x5.yaml", "twice")
    fragment(sched, "x6.yaml", "twice")
    known = definitions.load_commands(sched.paths)
    assert known["mark"] == before and "builtin" in known["atlas-audit"] and not {"evil", "linked", "twice"} & set(known)
    assert len(definitions.command_problems(sched.paths)) == 5


def test_a_changed_integration_command_needs_a_new_approval(sched):
    fragment(sched, "a.yaml", "mine")
    activate(sched, {**command("m"), "trigger": {"type": "manual"}, "work": [{"id": "one", "kind": "command", "command": "mine"}]})
    assert service.run_now("m")["execution"]
    fragment(sched, "a.yaml", "mine", argv=["false"])
    refused("approval_required", service.run_now, "m")


# ---- jobs for a program

def test_a_job_can_be_found_by_reference_and_keeps_only_the_answer(env):
    make_agent("reader", lambda p: p["permissions"].update(filesystem="read_only"))
    refused("not_found", api.find_job, "ref-1")
    j = api.run("reader", "hello", cwd=str(env.proj), provider="pi-local", model="example-local", reference="ref-1", no_tools=True, keep_trace=False)
    assert api.find_job("ref-1")["job_id"] == j["job_id"] and "--no-tools" in j["argv"] and "--tools" not in j["argv"]
    refused("duplicate_ref", api.run, "reader", "hello", cwd=str(env.proj), provider="pi-local", model="example-local", reference="ref-1")
    r = api.result(j["result"]["handle"])["content"]
    assert '"type"' not in r                                              # the raw event stream was not kept


def test_no_tools_is_refused_where_it_cannot_be_kept(env):
    make_agent("reader", lambda p: p["permissions"].update(filesystem="read_only"))
    refused("no_tools_unsupported", api.run, "reader", "hello", cwd=str(env.proj), provider="codex", no_tools=True)
    assert api.list_jobs() == []


# ---- the command line a program uses

def test_the_command_line_offers_the_same(sched, tmp_path):
    activate(sched, manual(outputs=[{"step": "one", "file": "ran.txt", "type": "text/plain"}]))
    base = {k: v for k, v in os.environ.items() if k != "ATLAS_CALLER"} | {"PYTHONPATH": str(CORE)}

    def atlas(*a, stdin=None):
        r = subprocess.run([sys.executable, "-m", "atlas_core.cli", "--json", *map(str, a)], input=stdin, capture_output=True, text=True, env=base, timeout=60)
        return r.returncode, json.loads(r.stdout or r.stderr)
    assert atlas("version")[1]["interface"] == 1
    rc, r = atlas("schedule", "run", "ask", "--inputs", "-", "--reference", "c1", stdin='{"code": 0}')
    assert rc == 0
    wait_for(sched, r["execution"], "succeeded")
    assert [e["to"] for e in atlas("schedule", "events")[1]["events"]][-1] == "succeeded"
    assert atlas("schedule", "logs", r["execution"], "--artifact", "ran.txt")[1]["content"] == "ran\n"
    assert atlas("schedule", "logs", r["execution"], "--artifact", "ran.txt", "--save", tmp_path / "f")[0] == 0 and (tmp_path / "f").read_text() == "ran\n"
    for args, code in ((("schedule", "logs", r["execution"], "--save", tmp_path / "g"), "usage"), (("jobs", "--reference", "none"), "not_found"), (("schedule", "events", "--after", "999"), "position_unknown")):
        rc, e = atlas(*args)
        assert rc == 2 and e["code"] == code


def test_the_core_names_no_companion_program():
    words = re.compile(r"\b(telegram|slack|discord|whatsapp)\b", re.I)
    assert [str(f) for f in CORE.rglob("*.py") if words.search(f.read_text())] == []


# ---- a person may be waiting

def test_a_request_wakes_the_scheduler_before_its_next_round(sched, monkeypatch):
    import threading
    import time
    from atlas_core.sched import daemon
    activate(sched, manual())
    monkeypatch.setattr(daemon, "LOOK", 0.05)
    t0 = time.monotonic()
    daemon._rest(sched.daemon, threading.Event(), 0.3)
    assert time.monotonic() - t0 >= 0.3
    ask = threading.Timer(0.2, lambda: service.run_now("ask"))
    ask.start()
    t0 = time.monotonic()
    daemon._rest(sched.daemon, threading.Event(), 30)
    ask.join()
    assert time.monotonic() - t0 < 10
