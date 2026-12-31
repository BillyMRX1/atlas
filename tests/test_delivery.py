"""A delegated worker gets the whole approved agent or the job says what is missing; without a required part no worker starts.

The workers are the stand-in programs of test_runner; validation, approval, runner and kernel sandbox are the real ones.
"""
import hashlib
import json

import pytest
import yaml
from conftest import write_skill
from test_runner import api, code_of, env, last_call, make_agent, pin, set_mode, set_yaml, wait_status  # noqa: F401

LOCAL = pin("pi-local", "example-local")
WORDS = ("WORD-SHARED", "WORD-OWN", "WORD-REFERENCE")


def add_skill(env, name, word):
    f = write_skill(env.tmp / "source", name) / "SKILL.md"
    f.write_text(f.read_text() + f"\n{word}\n")
    api().apply_change(api().stage_skill_import(str(f.parent))["id"], channel="gui")


def agent(env, slug="whole", required=None, change=None):
    """An approved agent with a shared skill, an own skill and a reference, each with its own word."""
    add_skill(env, "shared-one", "WORD-SHARED")

    def mutate(d):
        LOCAL(d)
        d["skills"], d["private_skills"] = ["shared-one"], ["own-one"]
        if required:
            d["required"] = required
        folder = env.paths.staging / "agents" / slug
        own = write_skill(folder / "skills", "own-one") / "SKILL.md"
        own.write_text(own.read_text() + "\nWORD-OWN\n")
        (folder / "references").mkdir(exist_ok=True)
        (folder / "references" / "limits.md").write_text("WORD-REFERENCE\n")
        if change:
            change(d, folder)
    make_agent(slug, mutate)


def run(env, slug="whole", **kw):
    return api().run(agent=slug, task="hello", cwd=str(env.proj), caller="claude", wait=True, **kw)


def received(env, name="pi"):
    call = last_call(env, name)
    return "\n".join(call["argv"]) + call["stdin"]


def switch_off(name):
    api().apply_change(api().stage_skill_enabled(name, False)["id"], channel="gui")


def refused(env, code, **kw):
    """The run is refused, nothing was started, and the event log keeps the attempt."""
    from atlas_core.events import read_events
    with pytest.raises(Exception) as e:
        run(env, **kw)
    assert code_of(e) == code and not list(env.paths.jobs.glob("j_*"))
    return e.value, read_events(env.paths, kind="run.refused")[0]


def test_the_worker_receives_every_part_and_the_record_matches(env):
    agent(env)
    r = run(env)
    text, d = received(env), api().job(r["job_id"])["delivery"]
    assert (r["status"], d["state"], r["notes"]) == ("succeeded", "complete", []) and all(w in text for w in WORDS)
    assert [p["kind"] for p in d["parts"]] == ["role", "skill", "private_skill", "reference"]
    part = d["parts"][-1]                                 # the fingerprint is that of the text in the prompt
    assert part["sha256"] == hashlib.sha256(b"WORD-REFERENCE").hexdigest() and part["bytes"] == 14
    assert "WORD-" not in json.dumps(d) and str(env.tmp) not in json.dumps(d)


@pytest.mark.parametrize("allowed", [False, True])
def test_own_parts_reach_a_cloud_provider_only_if_the_owner_allowed_it(env, allowed):
    agent(env)
    f = env.paths.config / "policy.yaml"
    set_yaml(f, lambda d: d.update(delivery={"private_to_providers": ["codex"]}))
    if allowed:
        api().apply_change(api().stage_policy_approval()["id"], channel="gui")
    r = run(env, provider="codex", model="example-cloud")
    text = received(env, "codex")
    assert [w in text for w in WORDS] == [True, allowed, allowed]
    assert r["delivery"]["state"] == ("complete" if allowed else "partial") and ("own-one" in text) == allowed


def test_a_part_that_cannot_be_delivered_is_named(env):
    agent(env, change=lambda d, folder: (folder / "references" / "picture.bin").write_bytes(b"\xff\xfe\x00"))
    r = run(env)
    assert r["status"] == "succeeded" and r["delivery"]["state"] == "partial" and any("picture.bin" in n for n in r["notes"])


def test_a_required_skill_that_was_switched_off_stops_the_run_before_a_worker(env):
    agent(env, required={"skills": ["shared-one"]})
    switch_off("shared-one")
    error, event = refused(env, "delivery_blocked")
    assert "shared-one" in str(error) and event["delivery"]["state"] == "blocked" and "WORD-" not in json.dumps(event)
    assert [p["sha256"] for p in event["delivery"]["parts"] if p["kind"] == "reference"] == [hashlib.sha256(b"WORD-REFERENCE").hexdigest()]


def test_an_older_agent_still_runs_without_the_skill_and_says_so(env):
    agent(env)
    switch_off("shared-one")
    r = run(env)
    assert r["status"] == "succeeded" and r["delivery"]["state"] == "partial" and any("shared-one" in n and "switched off" in n for n in r["notes"])


def test_the_limit_of_the_home_counts_and_a_wider_one_needs_approval(env):
    agent(env, required={"references": ["limits.md"]})
    f = env.paths.config / "policy.yaml"
    set_yaml(f, lambda d: d.update(delivery={"max_bytes": 20, "progressive": "off"}))
    r = run(env)                                          # inline-only: required reference goes first, skills are omitted
    assert {p["kind"]: p["state"] for p in r["delivery"]["parts"]} == {"role": "delivered", "reference": "delivered", "skill": "omitted", "private_skill": "omitted"}
    set_yaml(f, lambda d: d.update(delivery={"max_bytes": 20, "progressive": "auto"}))
    r_prog = run(env)                                     # progressive (Pi default): overflow skills remain available_on_demand
    assert {p["kind"]: p["state"] for p in r_prog["delivery"]["parts"]} == {"role": "delivered", "reference": "delivered", "skill": "available_on_demand", "private_skill": "available_on_demand"}
    set_yaml(f, lambda d: d.update(delivery={"max_bytes": 300000}))
    assert api().policy_status()["ignored_loosenings"] == ["delivery.max_bytes"] and run(env)["delivery"]["max_bytes"] == 60000


def test_a_required_part_over_the_limit_stops_the_run(env):
    agent(env, required={"references": ["limits.md"]})
    set_yaml(env.paths.config / "policy.yaml", lambda d: d.update(delivery={"max_bytes": 5}))
    error, _ = refused(env, "delivery_blocked")
    assert "14 bytes, 5 left of 5" in str(error)


def test_chosen_skills_and_the_required_ones(env):
    agent(env, required={"skills": ["own-one"]})
    r = run(env, skills=[])
    text = received(env)
    assert [w in text for w in WORDS] == [False, True, True] and r["delivery"]["state"] == "complete" and r["delivery"]["selection"] == []
    run(env, skills=["shared-one", "shared-one"])
    assert all(w in received(env) for w in WORDS)


@pytest.mark.parametrize("skills,code", [(["other"], "unknown_skill"), (["shared-one"], "delivery_blocked")])
def test_a_choice_that_cannot_be_kept_is_refused(env, skills, code):
    add_skill(env, "other", "WORD-OTHER")                 # exists in this home, but the agent does not declare it
    agent(env)
    switch_off("shared-one")
    refused(env, code, skills=skills)


def test_skills_need_an_agent(env):
    with pytest.raises(Exception) as e:
        api().run(agent=None, task="x", cwd=str(env.proj), caller="claude", provider="pi-local", model="example-local", skills=["a"])
    assert code_of(e) == "invalid"


def mcp(env, required):
    server = {"enabled": True, "transport": "stdio", "command": "/usr/bin/true", "tools": {"read": {}, "write": {}}}
    env.paths.mcp_registry.parent.mkdir(exist_ok=True)
    env.paths.mcp_registry.write_text(yaml.safe_dump({"schema_version": 1, "servers": {"notes": server}}))
    agent(env, required=required, change=lambda d, _: d["permissions"].update(
        mcp_tools=[{"tool": "notes.read", "access": "allow"}, {"tool": "notes.write", "access": "deny"}]))


def test_a_granted_tool_is_reported_as_not_available(env):
    mcp(env, None)
    r = run(env)
    rows = {p["id"]: p for p in r["delivery"]["parts"] if p["kind"] == "mcp_tool"}
    assert [rows["notes.read"][k] for k in ("registered", "granted", "offered", "invoked", "state")] == [True, True, False, False, "unsupported"]
    assert rows["notes.write"]["state"] == "denied" and r["delivery"]["state"] == "partial"
    assert any("notes.read" in n for n in r["notes"]) and not any("notes.write" in n for n in r["notes"])
    assert "notes.read" in received(env) and "--no-mcp" in last_call(env, "pi")["argv"]


def test_a_required_tool_stops_the_run(env):
    mcp(env, {"mcp_tools": ["notes.read"]})
    refused(env, "delivery_blocked")
    from atlas_core import agents
    check = next(c for c in agents.validate_dir(env.paths, env.paths.agents / "whole", slug="whole")["checks"] if c["id"] == "required")
    assert check["status"] == "warn" and "delegated runs will be refused" in check["message"]


@pytest.mark.parametrize("required", [{"skills": ["not-declared"]}, {"references": ["nothing.md"]}, {"mcp_tools": ["notes.read"]}, {"skill": ["shared-one"]}, ["shared-one"]])
def test_an_agent_whose_required_parts_can_never_arrive_is_not_approved(env, required):
    with pytest.raises(Exception, match="required|validation failed"):
        agent(env, required=required)


@pytest.mark.parametrize("required,status", [({"skills": ["shared-one"]}, "pass"), ({"skills": ["own-one"]}, "warn"), ({"references": ["limits.md"]}, "warn")])
def test_approval_says_that_required_own_parts_exclude_cloud_providers(env, required, status):
    from atlas_core import agents
    agent(env, required=required)
    check = next(c for c in agents.validate_dir(env.paths, env.paths.agents / "whole", slug="whole")["checks"] if c["id"] == "required")
    assert check["status"] == status and ("cloud provider" in check["message"]) == (status == "warn")


def test_an_own_skill_that_changes_while_the_run_waits_is_not_used(env, monkeypatch):
    from atlas_core import runner
    agent(env)
    real = runner._acquire_worker

    def slow(*a, **kw):
        with open(env.paths.agents / "whole" / "skills" / "own-one" / "SKILL.md", "a") as f:
            f.write("\nchanged\n")
        return real(*a, **kw)
    monkeypatch.setattr(runner, "_acquire_worker", slow)
    assert "authorization changed" in str(run(env)["error"]) and not list(env.paths.jobs.glob("j_*/tmp/call-pi.json"))


def test_an_agent_without_parts_is_unchanged(env):
    make_agent("simple", LOCAL)
    r = run(env, "simple")
    prompt = last_call(env, "pi")["argv"][-1]
    role = (env.paths.agents / "simple" / "AGENT.md").read_text()
    from atlas_core import runner
    assert prompt == f"{role}\n\n---\n\n{runner.READONLY_NOTE}\n\nhello" and r["delivery"]["state"] == "complete" and r["notes"] == []


def test_a_skill_that_changes_while_the_run_waits_is_not_used(env, monkeypatch):
    """What was read is what is launched: the same check that protects the agent's own files."""
    from atlas_core import runner
    agent(env)
    real = runner._acquire_worker

    def slow(*a, **kw):
        with open(env.paths.global_skills / "shared-one" / "SKILL.md", "a") as f:
            f.write("\nchanged\n")
        return real(*a, **kw)
    monkeypatch.setattr(runner, "_acquire_worker", slow)
    r = run(env)
    assert r["status"] != "succeeded" and "authorization changed" in str(r["error"]) and not list(env.paths.jobs.glob("j_*/tmp/call-pi.json"))


def test_delivery_changes_no_permission(env):
    """The same command line, tools and kernel rules with and without delivered parts."""
    make_agent("simple", LOCAL)
    agent(env)
    shapes = []
    for slug in ("simple", "whole"):
        job = run(env, slug)["job_id"]
        argv = last_call(env, "pi")["argv"][1:-1]
        shapes.append([a.replace(job, "JOB") for a in argv])
    assert shapes[0] == shapes[1]


def test_load_names_references_and_required_parts(env):
    agent(env, required={"skills": ["own-one"]})
    r = api().load_agent("whole")
    assert [x["id"] for x in r["references"]] == ["limits.md"] and r["required"] == {"skills": ["own-one"]}


def test_command_line_choice(env, capsys, monkeypatch):
    from atlas_core import cli
    agent(env)
    cli.main(["run", "whole", "--task", "hello", "--cwd", str(env.proj), "--skills", "own-one"])
    assert "delivery: complete" in capsys.readouterr().out and "WORD-SHARED" not in received(env)


def test_the_record_outlives_a_failed_and_a_cancelled_worker(env):
    """What was delivered, how the worker ended and what the result is worth are three separate things."""
    agent(env, change=lambda d, _: d["execution"].update(provider="codex", model="example-cloud"))
    set_mode(env, codex="auth_fail")
    r = run(env)
    assert r["status"] == "failed" and r["delivery"]["state"] == "partial" and r["delivery"]["stage"] == "dispatched"
    set_mode(env, codex="hang")
    r = api().run(agent="whole", task="x", cwd=str(env.proj), caller="claude", wait=False)
    assert r["delivery"]["state"] == "partial" and r["delivery"]["stage"] == "prepared" and r["delivery"]["dispatched"] is False
    running = wait_status(r["job_id"], ("running",))
    assert running["delivery"]["stage"] == "dispatched" and running["delivery"]["dispatched"] is True and running["delivery"]["received"] is None
    api().cancel(r["job_id"])
    cancelled = wait_status(r["job_id"], ("cancelled",))
    assert cancelled["delivery"] == running["delivery"]
    assert {k: v for k, v in cancelled["delivery"].items() if k not in ("stage", "dispatched")} == {
        k: v for k, v in r["delivery"].items() if k not in ("stage", "dispatched")
    }


def test_a_worker_program_that_is_missing_starts_nothing(env):
    agent(env)
    (env.fb / "pi").unlink()
    with pytest.raises(Exception):
        run(env)
    assert not list(env.paths.jobs.glob("j_*/tmp/call-pi.json"))


def test_a_verified_run_passes_the_choice_on_and_keeps_delivery_apart_from_acceptance(env, monkeypatch):
    import atlas_core.api as a
    from atlas_core import verify_loop, vsandbox
    agent(env, change=lambda d, _: (d["permissions"].update(filesystem="workspace_write"), d["execution"].update(provider="codex", model="example-cloud")))
    monkeypatch.setattr(a, "_verification", lambda *x, **k: ({"id": "proj", "root": str(env.proj)}, {"steps": []}, {}, None))
    monkeypatch.setattr(vsandbox, "effective", lambda *x: {})
    monkeypatch.setattr(vsandbox, "require_grant", lambda *x: None)
    monkeypatch.setattr(verify_loop, "run_profile", lambda *x, **k: {"status": "passed", "steps": [{"id": "t", "status": "passed"}]})
    r = api().run_verified("whole", "x", cwd=str(env.proj), profile_id="p", skills=[])
    assert r["stop_reason"] == "passed" and r["attempts"][0]["delivery"] == "partial" and "WORD-SHARED" not in received(env, "codex")


def test_the_gateway_passes_the_choice_on(env):
    import asyncio
    from atlas_core import gateway
    from fastmcp import Client
    agent(env)

    async def ask():
        async with Client(gateway.build_gateway(caller="claude", mode="direct")) as c:
            return (await c.call_tool("atlas_run_agent", {"agent": "whole", "task": "x", "cwd": str(env.proj), "skills": ["own-one"]})).data
    r = asyncio.run(ask())
    assert r["delivery"]["selection"] == ["own-one"] and "WORD-SHARED" not in received(env) and "WORD-OWN" in received(env)
