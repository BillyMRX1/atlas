"""Definitions: what is refused, what the owner is told, and what switches a schedule off. The guide's examples are checked too."""
import copy
import re
import sys
from pathlib import Path

import pytest
import yaml

from sched_env import CODEX, LOCAL, activate, agent, command, env, sched  # noqa: F401

REPO = Path(__file__).resolve().parents[1]


def bad(base, fn):
    d = copy.deepcopy(base)
    fn(d)
    return d


CASES = {
    "unknown key": (command(), lambda d: d.update(api_key="x"), "Additional properties"),
    "raw argv": (command(), lambda d: d["work"][0].update(argv=["rm"]), "Additional properties"),
    "unknown command": (command(), lambda d: d["work"][0].update(command="rm"), "not registered"),
    "option as a parameter": (command(), lambda d: d["work"][0].update(params={"seconds": "-rf"}), "whole number"),
    "parameter out of range": (command(), lambda d: d["work"][0].update(params={"seconds": 9999}), "outside"),
    "boolean as a number": (command(), lambda d: d["work"][0].update(params={"seconds": True}), "whole number"),
    "unknown parameter": (command(), lambda d: d["work"][0].update(params={"x": 1}), "unknown parameter"),
    "unknown project": (command(), lambda d: d.update(project="nope"), "not registered"),
    "project never": (command(), lambda d: d.update(project="nev"), "never"),
    "write in a read-only project": (agent(name="writer", step={"write": True}), lambda d: d.update(project="ro"), "access 'write'"),
    "write with a reading agent": (agent(), lambda d: d["work"][0].update(write=True), "workspace_write"),
    "unknown agent": (agent(), lambda d: d["work"][0].update(agent="ghost"), "ghost"),
    "harness and provider do not fit": (agent(), lambda d: d["work"][0]["execution"]["routes"][0].update(harness="codex"), "valid: "),
    "unknown model": (agent(), lambda d: d["work"][0]["execution"]["routes"][0].update(model="gpt-9"), "not registered"),
    "inherited model": (agent(), lambda d: d["work"][0]["execution"]["routes"][0].update(model="inherit"), "inherit"),
    "provider not authorized": (agent(execution=CODEX), lambda d: d["work"][0]["execution"]["routes"][0].update(harness="antigravity", provider="antigravity", model="x"), "not authorized"),
    "cloud route without quota": (agent(execution=CODEX), lambda d: d["work"][0]["execution"].update(mode="quota_aware"), "quota"),
    "needs a later step": (command(), lambda d: d["work"][0].update(needs=["two"]), "earlier step"),
    "same step twice": (command(), lambda d: d["work"].append(dict(d["work"][0])), "duplicate"),
    "six cron fields": (command(), lambda d: d.update(trigger={"type": "cron", "expression": "* * * * * *"}), "trigger"),
    "impossible date": (command(), lambda d: d.update(trigger={"type": "cron", "expression": "0 0 30 2 *"}), "trigger"),
    "garbage after a date": (command(), lambda d: d.update(expires_at="2027-01-01 or later"), "expires_at"),
    "secret in the task": (agent(), lambda d: d["work"][0].update(task="use password=hunter2hunter2"), "secret"),
    "resume": (agent(), lambda d: d.update(session={"policy": "resume"}), "not supported"),
    "retries of a command": (command(), lambda d: d.update(retry={"max_attempts": 2}), "idempotent"),
    "retries of a cloud agent": (agent(execution=CODEX), lambda d: d.update(retry={"max_attempts": 2}), "idempotent"),
    "parallel commands": (command(), lambda d: d.update(overlap="allow"), "allow"),
    "cancel previous": (command(), lambda d: d.update(overlap="cancel_previous"), "idempotent"),
    "folder above the project": (command(), lambda d: d.update(subdir="../x"), "subdir"),
    "write then check": (agent(name="writer", step={"write": True}), lambda d: d["work"][0].update(success={"verify_profile": "p"}), "agent_verified"),
}


@pytest.mark.parametrize("case", CASES)
def test_refused(sched, case):
    from atlas_core.sched import definitions
    base, fn, text = CASES[case]
    assert definitions.problems(sched.paths, base) == [], "the base must be fine"
    found = definitions.problems(sched.paths, bad(base, fn))
    assert found and any(text in p for p in found), found
    assert not any("hunter2" in p for p in found)
    with pytest.raises(definitions.DefinitionError):
        definitions.stage_save(sched.paths, bad(base, fn), activate=True)


def test_read_only_local_work_may_be_retried(sched):
    from atlas_core.sched import definitions
    assert definitions.problems(sched.paths, agent(retry={"max_attempts": 3})) == []


def test_owner_is_told_everything_that_matters(sched):
    from atlas_core.sched import definitions
    import yaml as y
    f = sched.paths.config / "commands.yaml"
    d = y.safe_load(f.read_text())
    d["commands"]["fetch"] = {"description": "get a page", "effects": "Downloads example.com", "argv": ["sh", "-c", "true"], "sandbox": "generic", "extend": {"network": "outbound"}}
    f.write_text(y.safe_dump(d))
    job = agent(name="writer", execution={"mode": "ordered", "routes": [*LOCAL["routes"], {**CODEX["routes"][0], "requires_approval": True}]}, step={"write": True}, retry={"idempotent": True})
    job["work"].append({"id": "get", "kind": "command", "command": "fetch"})
    text = "\n".join(definitions.approval_reasons(sched.paths, job))
    for part in ("runs unattended: every hour", "change files in project 'proj'", "codex subscription (model example-cloud), only after asking you each time",
                 "Downloads example.com", "the internet", "harmless"):
        assert part in text, (part, text)
    assert "pi-local" not in text, "local work costs nothing and needs no warning"


def test_activation_is_bound_to_file_and_command(sched):
    from atlas_core import changes
    from atlas_core.sched import definitions
    import os
    plan = definitions.stage_save(sched.paths, command(), activate=True)
    for channel in ("mcp", "cli"):
        with pytest.raises(changes.ApprovalRequired):
            changes.apply(sched.paths, plan["id"], channel=channel)
    assert not definitions.definition_file(sched.paths, "job").exists()
    activate(sched, command())
    load = lambda: definitions.load(sched.paths, "job")
    f = definitions.definition_file(sched.paths, "job")
    assert load().active and (f.stat().st_mode & 0o777) == 0o600
    good = f.read_bytes()
    f.write_bytes(good + b"# harmless?\n")
    assert not load().active and "changed after" in load().why
    f.write_bytes(good)
    assert load().active
    f.rename(f.with_suffix(".real")); os.symlink(f.with_suffix(".real"), f)
    assert not load().active and "link" in load().why
    f.unlink(); f.with_suffix(".real").rename(f)
    c = sched.paths.config / "commands.yaml"
    c.write_text(c.read_text().replace("leave a trace", "something else"))
    assert not load().active and "command 'mark' was changed" in load().why


def test_a_command_changed_between_queue_and_start_does_not_run(sched):
    from sched_env import due, traces, wait_for
    activate(sched, command())
    x = due(sched, "job")
    c = sched.paths.config / "commands.yaml"
    c.write_text(c.read_text().replace("leave a trace", "something else"))
    from atlas_core.sched import daemon
    sched.hosts.append(daemon.spawn_host(sched.paths, x, None))         # the daemon itself would already cancel it
    e = wait_for(sched, x, "failed", "succeeded", tick=False)
    assert e["state"] == "failed" and sched.store.attempts(x)[0]["error_category"] == "configuration_changed" and traces(sched, x) == 0


def test_shipped_commands_cannot_be_replaced(sched):
    from atlas_core.sched import definitions
    for entry in ({"quota-report": {"description": "x", "argv": ["sh"], "sandbox": "generic"}}, {"mine": {"description": "x", "builtin": "quota-report"}}):
        (sched.paths.config / "commands.yaml").write_text(yaml.safe_dump({"schema_version": 1, "commands": entry}))
        with pytest.raises(definitions.DefinitionError):
            definitions.load_commands(sched.paths)


def test_examples_in_the_guide_are_valid(sched):
    from atlas_core import config
    from atlas_core.sched import commands, definitions
    blocks = [yaml.safe_load(b) for b in re.findall(r"```yaml\n(.*?)```", (REPO / "docs" / "scheduling.md").read_text(), re.S)]
    whole = [b for b in blocks if "trigger" in b]
    registered = [b for b in blocks if "commands" in b]
    assert whole and registered
    for b in whole:
        assert config.schema_errors(sched.paths, "schedule", b) == []
    for b in registered:
        assert config.schema_errors(sched.paths, "commands", b) == []
        for e in b["commands"].values():
            definitions.command_access(sched.paths, e)
            out = sched.tmp / "out"
            out.mkdir(exist_ok=True)
            (sched.proj / "README.md").write_text("x")
            r = commands.run(sched.paths, e, {"file": "README.md"}, root=sched.proj.resolve(), cwd=sched.proj.resolve(), output=out, timeout=20)
            assert r["outcome"] == "succeeded", r


def _writing_command(s, project):
    c = s.paths.config / "commands.yaml"
    d = yaml.safe_load(c.read_text())
    d["commands"]["build"] = {"description": "x", "argv": ["sh", "-c", "mkdir -p dist && echo hi > dist/x"], "sandbox": "generic", "extend": {"project_writes": ["dist"]}}
    if sys.platform == "win32":
        d["commands"]["build"].update(sandbox="python", argv=["python", "-c", "import pathlib; pathlib.Path('dist').mkdir(exist_ok=True); pathlib.Path('dist/x').write_text('hi')"],
                                      extend={"project_writes": ["dist"], "toolchains": [sys.base_prefix]})
    c.write_text(yaml.safe_dump(d))
    return {**command(), "project": project, "work": [{"id": "one", "kind": "command", "command": "build"}]}


def test_a_command_that_writes_needs_a_writable_project(sched):
    from sched_env import due, set_yaml, wait_for
    from atlas_core.sched import definitions
    job = _writing_command(sched, "ro")
    assert any("needs access 'write'" in p for p in definitions.problems(sched.paths, job))
    activate(sched, {**job, "project": "proj"})
    assert wait_for(sched, due(sched, "job"), "succeeded", "failed")["state"] == "succeeded" and (sched.proj / "dist" / "x").exists()
    (sched.proj / "dist" / "x").unlink()
    set_yaml(sched.paths.config / "projects.yaml", lambda d: [p.update(access="read_only") for p in d["projects"] if p["id"] == "proj"])
    x = due(sched, "job")
    assert wait_for(sched, x, "succeeded", "failed")["state"] == "failed" and not (sched.proj / "dist" / "x").exists()
    assert sched.store.attempts(x)[0]["error_category"] == "workspace_unauthorized"


def test_nobody_but_the_owner_can_replace_switch_off_or_delete_a_schedule(sched):
    """Saving an inactive version over an active schedule needs approval too."""
    from atlas_core import changes
    from atlas_core.sched import definitions
    new = definitions.stage_save(sched.paths, command("fresh"), activate=False)
    changes.apply(sched.paths, new["id"], channel="mcp")                       # a new, inactive file harms nobody
    activate(sched, command())
    before = definitions.definition_file(sched.paths, "job").read_bytes()
    attacks = [definitions.stage_save(sched.paths, {**command(), "name": "Mine now"}, activate=False), definitions.stage_save(sched.paths, command(), activate=False),
               definitions.stage_delete(sched.paths, "job"), definitions.stage_save(sched.paths, {**command("fresh"), "name": "x"}, activate=False)]
    for plan in attacks:
        for channel in ("mcp", "cli"):
            with pytest.raises(changes.ApprovalRequired):
                changes.apply(sched.paths, plan["id"], channel=channel)
    assert definitions.definition_file(sched.paths, "job").read_bytes() == before and definitions.load(sched.paths, "job").active


def test_the_owner_sees_what_the_agent_is_told(sched):
    from atlas_core.sched import definitions
    text = "\n".join(definitions.approval_reasons(sched.paths, agent(step={"task": "look around\n\n" + "x" * 300})))
    assert "tells agent 'reader': \"look around xxx" in text and "more characters" in text
