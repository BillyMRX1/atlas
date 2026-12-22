"""The scheduler's surfaces: templates, command line, MCP tools and GUI routes offer what they should and nothing more."""
import json
from pathlib import Path

import pytest
import yaml

from sched_env import CODEX, activate, agent, command, due, env, sched, wait_for  # noqa: F401

REPO = Path(__file__).resolve().parents[1]
TEMPLATES = sorted((REPO / "templates" / "schedules").glob("*.yaml"))


@pytest.mark.parametrize("f", TEMPLATES, ids=lambda f: f.stem)
def test_templates_fit_the_schema_and_name_only_placeholders(atlas_env, f):
    from atlas_core import config
    from atlas_core.sched import definitions, triggers
    from datetime import datetime, timezone
    data = yaml.safe_load(f.read_text())
    assert config.schema_errors(atlas_env, "schedule", data) == [] and data["id"] == f.stem and data["project"] == "example-project"
    triggers.validate(definitions.with_anchor(data, datetime.now(timezone.utc)))
    problems = definitions.problems(atlas_env, data)
    assert problems and all("example-" in p or "not authorized" in p or "does not exist" in p or "not registered" in p or "not released" in p for p in problems), problems


def test_a_new_home_has_no_schedule(atlas_env):
    from atlas_core.sched import service
    assert service.list_schedules() == [] and service.status()["daemon"] == {"running": False}


def cli(capsys, *argv):
    from atlas_core import cli as c
    rc = 0
    try:
        rc = c.main(["--json", *argv])
    except SystemExit as e:
        rc = e.code
    cap = capsys.readouterr()
    return rc, json.loads(cap.out) if cap.out.strip() else json.loads(cap.err)


def test_command_line_from_file_to_history(sched, capsys, tmp_path):
    f = tmp_path / "job.yaml"
    f.write_text(yaml.safe_dump(command()))
    assert cli(capsys, "schedule", "validate", str(f))[1]["ok"] is True
    rc, r = cli(capsys, "schedule", "create", str(f), "--yes")
    assert rc == 0 and r["kind"] == "schedule.save"
    rc, rows = cli(capsys, "schedule", "list")
    assert [(x["id"], x["active"], x["why"]) for x in rows] == [("job", False, "not activated")]
    rc, r = cli(capsys, "schedule", "run", "job")
    assert rc == 2 and r["code"] == "approval_required"
    rc, r = cli(capsys, "schedule", "enable", "job", "--yes")
    assert rc == 2 and r["code"] == "approval_required", "--yes must not replace the owner"
    activate(sched, command())
    rc, r = cli(capsys, "schedule", "run", "job")
    assert rc == 0 and r["scheduler_running"] is False
    wait_for(sched, r["execution"], "succeeded")
    rc, h = cli(capsys, "schedule", "history", "job")
    assert h[0]["state"] == "succeeded"
    rc, e = cli(capsys, "schedule", "logs", r["execution"])
    assert e["attempts"][0]["artifacts"][0]["name"] == "ran.txt" and "_commands" not in e["definition"]
    rc, e = cli(capsys, "schedule", "export", "job")
    assert e["id"] == "job"
    assert cli(capsys, "schedule", "pause", "job")[1]["paused"] is True and cli(capsys, "schedule", "resume", "job")[1]["paused"] is False
    assert cli(capsys, "schedule", "disable", "job")[1]["disabled"] is True
    assert cli(capsys, "scheduler", "install")[1]["code"] == "not_available"
    bad = command(); bad["work"][0]["command"] = "nope"
    f.write_text(yaml.safe_dump(bad))
    rc, r = cli(capsys, "schedule", "validate", str(f))
    assert rc == 4 and "not registered" in r["problems"][0]


@pytest.mark.parametrize("argv", [["schedule", "pause", "job"], ["schedule", "run", "job"], ["schedule", "disable", "job"], ["schedule", "cancel", "x_" + "0" * 16],
                                  ["schedule", "create", "FILE"], ["schedule", "enable", "job"], ["schedule", "delete", "job"]])
def test_a_worker_can_change_nothing(sched, capsys, tmp_path, monkeypatch, argv):
    activate(sched, command())
    f = tmp_path / "job.yaml"
    f.write_text(yaml.safe_dump(command()))
    before = {p: p.read_bytes() for p in [*sched.paths.schedules.rglob("*"), *(sched.paths.state / "schedules").rglob("*")] if p.is_file()}
    monkeypatch.setenv("ATLAS_DELEGATION_DEPTH", "1")
    rc, r = cli(capsys, *[str(f) if a == "FILE" else a for a in argv])
    assert rc == 2 and r["code"] == "forbidden", r
    assert all(p.read_bytes() == b for p, b in before.items()) and sched.store.executions() == []


def test_worker_cannot_start_a_scheduler(sched, monkeypatch):
    from atlas_core.sched import daemon
    monkeypatch.setenv("ATLAS_DELEGATION_DEPTH", "1")
    with pytest.raises(Exception, match="cannot"):
        daemon.main()


def test_mcp_can_look_and_stage_but_not_run_or_approve(sched):
    from atlas_core import gateway
    src = (REPO / "core" / "atlas_core" / "gateway.py").read_text()
    for forbidden in ("run_now", "stage_approval", "service.reject", "service.cancel", "service.pause", "service.disable", "stage_enable", "stage_delete"):
        assert forbidden not in src, forbidden
    assert {k: v for k, v in gateway.ATLAS_TOOL_EFFECTS.items() if "schedule" in k} == {
        "atlas_schedule_list": "read", "atlas_schedule_show": "read", "atlas_schedule_history": "read", "atlas_stage_schedule": "write"}


# ---- GUI

@pytest.fixture
def gui(sched):
    from starlette.testclient import TestClient
    from atlas_core import gui_server
    g = gui_server.Guard(7477)
    c = TestClient(gui_server.build_app(g), base_url="http://127.0.0.1:7477")
    c.get(f"/login?token={g.token}")
    c.head_ = {"origin": "http://127.0.0.1:7477", "x-atlas-csrf": g.csrf}
    return c


def all_routes():
    from atlas_core import gui_scheduler
    reads, writes = gui_scheduler.routes(None, None, None)
    fill = lambda p: p.replace("{sid}", "job").replace("{xid}", "x_" + "0" * 16).replace("{aid}", "a_" + "0" * 16)
    return [fill(p) for p, _ in reads], [fill(p) for p, _ in writes]


def test_every_gui_route_needs_the_session_the_origin_and_the_token(sched, gui):
    from starlette.testclient import TestClient
    reads, writes = all_routes()
    stranger = TestClient(gui.app, base_url="http://127.0.0.1:7477")
    for p in reads:
        assert stranger.get(p).status_code == 401, p
        assert gui.get(p, headers={"host": "evil.example"}).status_code == 421, p
    for p in writes:
        assert stranger.post(p, json={}, headers=gui.head_).status_code == 401, p
        assert gui.post(p, json={}, headers={**gui.head_, "origin": "http://evil.example"}).status_code == 403, p
        assert gui.post(p, json={}, headers={"origin": gui.head_["origin"]}).status_code == 403, p
        assert gui.get(p).status_code in (400, 404, 405) or "text/html" in gui.get(p).headers["content-type"], p


def test_gui_shows_runs_and_only_stages_changes(sched, gui):
    assert gui.get("/api/schedules").json() == []
    r = gui.post("/api/schedules/stage", json={"definition": command(), "activate": True}, headers=gui.head_).json()
    assert r["requires_owner_approval"] and not sched.paths.schedules.joinpath("job.yaml").exists()
    r = gui.post(f"/api/changes/{r['id']}/apply", json={"confirm": True, "reviewed_id": r["id"]}, headers=gui.head_)
    assert r.status_code == 200 and gui.get("/api/schedules").json()[0]["active"]
    assert gui.post("/api/schedules/job/run", json={}, headers=gui.head_).json()["code"] == "confirm_required"
    x = gui.post("/api/schedules/job/run", json={"confirm": True}, headers=gui.head_).json()["execution"]
    sched.daemon.sync()
    wait_for(sched, x, "succeeded")
    e = gui.get(f"/api/executions/{x}").json()
    art = gui.get(f"/api/executions/{x}/artifacts/{e['attempts'][0]['id']}", params={"name": "ran.txt"}).json()
    assert art["content"] == "ran\n" and gui.get("/api/executions", params={"limit": "x"}).status_code == 400
    assert gui.get("/api/executions/x_../../etc").status_code in (400, 404) or "text/html" in gui.get("/api/executions/x_../../etc").headers["content-type"]
    assert gui.get("/api/schedules/options").json()["commands"]
    ok = gui.post("/api/schedules/validate", json={"text": yaml.safe_dump(command()) + "# a comment\n"}, headers=gui.head_).json()
    assert ok["ok"] and len(ok["next"]) == 5
    for text in ("id: [", "just words", "!!python/object/apply:os.system ['true']"):
        assert gui.post("/api/schedules/validate", json={"text": text}, headers=gui.head_).json()["code"] == "invalid", text
    for p in ("/api/scheduler/status", "/api/scheduler/doctor", "/api/approvals", "/api/inbox", "/api/quota"):
        assert gui.get(p).status_code == 200, p


def test_a_changed_artifact_is_not_shown(sched, gui):
    activate(sched, command())
    x = due(sched, "job")
    wait_for(sched, x, "succeeded")
    a = sched.store.attempts(x)[0]["id"]
    (sched.paths.scheduler / "runs" / x / a / "out" / "ran.txt").write_text("forged")
    assert gui.get(f"/api/executions/{x}/artifacts/{a}", params={"name": "ran.txt"}).json()["code"] == "artifact_changed"


def test_secrets_in_command_output_are_masked_when_shown(sched, gui, capsys):
    c = sched.paths.config / "commands.yaml"
    d = yaml.safe_load(c.read_text())
    d["commands"]["leak"] = {"description": "x", "argv": ["sh", "-c", "echo ATLAS_DUMMY_SECRET_abc123; echo ATLAS_DUMMY_SECRET_abc123 > \"$1/f.txt\"", "x", "{output}"], "sandbox": "generic"}
    c.write_text(yaml.safe_dump(d))
    activate(sched, {**command(), "work": [{"id": "one", "kind": "command", "command": "leak"}]})
    x = due(sched, "job")
    wait_for(sched, x, "succeeded")
    a = sched.store.attempts(x)[0]["id"]
    for name in ("f.txt", "stdout.txt"):
        assert "abc123" not in gui.get(f"/api/executions/{x}/artifacts/{a}", params={"name": name}).text
        assert "abc123" not in json.dumps(cli(capsys, "schedule", "logs", x)[1])
    from atlas_core.sched import service
    assert "[REDACTED]" in service.artifact(x, a, "f.txt")["content"]


def test_json_output_of_the_real_program(sched):
    import os
    import subprocess
    activate(sched, command())
    for argv in (["schedule", "list"], ["schedule", "show", "job"], ["schedule", "run", "job"], ["schedule", "history"], ["scheduler", "status"], ["scheduler", "doctor"], ["quota", "status"], ["schedule", "inbox"]):
        r = subprocess.run([str(REPO / "bin" / "atlas"), "--json", *argv], capture_output=True, text=True, env=os.environ)
        json.loads(r.stdout)
        assert r.stderr == "", argv
        assert subprocess.run([str(REPO / "bin" / "atlas"), *argv], capture_output=True, text=True, env=os.environ).stdout[:1] not in "{[", argv
