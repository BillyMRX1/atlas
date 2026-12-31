"""`atlas setup`: looking changes nothing, creating asks, and what may be passed on names nobody."""
import json
import os
from pathlib import Path

import pytest

from atlas_core import api, cli, home, redact, selfcheck


@pytest.fixture
def empty(tmp_path, monkeypatch):
    for k in [k for k in os.environ if k.startswith("ATLAS_")]:
        monkeypatch.delenv(k)
    user = tmp_path / "somebody"
    user.mkdir()
    monkeypatch.setenv("ATLAS_TARGET_HOME", str(user))
    monkeypatch.setenv("ATLAS_HOME", str(user / ".atlas"))
    monkeypatch.setenv("ATLAS_COORDINATION_DIR", str(tmp_path / "c"))
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))         # no real AI tool is asked for its version
    return user


def test_looking_changes_nothing(empty, capsys):
    cli.main(["setup", "--plan"])
    assert "not created yet" in capsys.readouterr().out and not list(empty.iterdir())


def test_a_home_is_created_only_with_a_yes(empty, capsys):
    assert cli.main(["setup"]) == 2 and not list(empty.iterdir())
    assert "--yes" in capsys.readouterr().err
    assert cli.main(["setup", "--yes"]) in (0, 4) and (empty / ".atlas" / home.MARKER).is_file()
    capsys.readouterr()
    before = (empty / ".atlas" / home.MARKER).read_bytes()
    assert cli.main(["setup", "--yes"]) in (0, 4) and (empty / ".atlas" / home.MARKER).read_bytes() == before


@pytest.mark.parametrize("argv", [["--json", "setup", "--plan"], ["setup", "--plan", "--json"], ["doctor", "--system", "--json"]])
def test_json_before_or_after_the_command(empty, capsys, argv):
    api.init_home()
    cli.main(argv)
    json.loads(capsys.readouterr().out)
    cli.main(["version"])
    assert capsys.readouterr().out.startswith("atlas ")          # the switch does not stay on


def test_the_state_names_what_is_unsupported_and_what_is_next(empty, monkeypatch):
    api.init_home()
    monkeypatch.setattr("atlas_core.platforms.sandbox_refusal", lambda: "no sandbox for this system")
    s = api.setup_state()
    states = {f["feature"]: f["state"] for f in s["features"]}
    assert states["delegated workers"] == states["project checks in a sandbox"] == "unsupported" and states["agents, skills, approvals, MCP server"] == "available"
    assert s["next"][-1] == "atlas starter add code-reviewer"


def test_a_report_names_nobody_and_replaces_nothing(empty, tmp_path, monkeypatch, capsys):
    api.init_home()
    monkeypatch.setenv("USERNAME", "Somebody")
    monkeypatch.setattr("platform.node", lambda: "tower-of-somebody.local")
    (empty / ".atlas" / "config" / "providers.yaml").write_text("schema_version: 1\nproviders:\n  pi-local: {endpoint: 'http://127.0.0.1:9/v1', api_key: sk-abcdefghijklmnop1234}\n")
    f = tmp_path / "report.json"
    cli.main(["setup", "--plan", "--report", str(f)])
    text = f.read_text(encoding="utf-8")
    assert json.loads(text)["home"].startswith("~") and "somebody" not in text.lower() and "sk-abc" not in text
    capsys.readouterr()
    assert cli.main(["setup", "--plan", "--report", str(f)]) == 2 and f.read_text(encoding="utf-8") == text
    assert "exists already" in capsys.readouterr().err


@pytest.mark.parametrize("text,wanted", [
    (r"C:\Users\Ann Lee\.atlas", r"~\.atlas"), ("C:/Users/Ann Lee/.atlas", "~/.atlas"), (r"C:\\Users\\Ann Lee\\x", r"~\\x"), (r"c:\users\ann lee\x", r"~\x"),
    ("/home/bob/x", "/home/<user>/x"), (r"D:\Users\bob\x", r"D:\Users\<user>\x"), ("mail ann@example.com now", "mail <email> now"),
    ("on ANNS-PC today", "on <private> today"), ("planned", "planned"), ("password: hunter2hunter2", "password: [REDACTED]")])
def test_private_names_are_replaced(text, wanted):
    assert redact.impersonal({"k": [text]}, {r"C:\Users\Ann Lee": "~"}, ["ann", "anns-pc", ""]) == {"k": [wanted]}


def test_the_self_check_passes_here_and_leaves_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr("tempfile.tempdir", None)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")               # real AI tools, asked for their version, may leave files of their own
    rows = selfcheck.run()
    assert [r for r in rows if r["state"] == "FAILED"] == [] and sum(r["state"] == "PASSED" for r in rows) >= 15
    assert not list(tmp_path.iterdir())


def test_a_wrong_answer_is_a_failure_and_not_an_error(tmp_path):
    t = selfcheck.Trial(tmp_path)
    t.check("a", lambda: t.atlas("no-such-command"))
    t.check("b", lambda: None)
    t.check("c", lambda: ("UNSUPPORTED", "why"))
    assert [r["state"] for r in t.rows] == ["FAILED", "PASSED", "UNSUPPORTED"] and "ended with 2" in t.rows[0]["detail"]


def test_a_tool_asked_for_its_version_takes_the_given_folder_for_the_users(tmp_path, monkeypatch):
    """Windows programs do not look at HOME: without the others, a check in a throwaway folder would reach the real profile."""
    from atlas_core import harness, platforms
    monkeypatch.setattr(platforms, "WINDOWS", True)
    env = harness._tool_env(tmp_path)
    assert {k: Path(env[k]).is_relative_to(tmp_path) for k in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA")} == dict.fromkeys(("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA"), True)
    assert harness._tool_env(platforms.user_home()).get("USERPROFILE") == os.environ.get("USERPROFILE")


def test_a_report_that_exists_is_named_before_the_checks_run(tmp_path, monkeypatch, capsys):
    from atlas_core import api
    (tmp_path / "r.json").write_text("mine")
    monkeypatch.setattr(api, "self_check", lambda: pytest.fail("a minute of checks for nothing"))
    assert cli.main(["setup", "--verify", "--report", str(tmp_path / "r.json")]) == 2 and (tmp_path / "r.json").read_text() == "mine"
