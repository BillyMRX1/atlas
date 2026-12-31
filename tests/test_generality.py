"""Atlas works for someone about whom it knows nothing: no preset model, time zone, agent or server layout."""
import json
import subprocess
import sys
import threading
import tomllib
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
import yaml

import atlas_core
from atlas_core import api, cli, config, local_models, resolver, runner

REPO = Path(__file__).resolve().parents[1]


def test_version_is_the_same_everywhere(capsys):
    assert tomllib.loads((REPO / "pyproject.toml").read_text())["project"]["version"] == atlas_core.__version__
    locked = tomllib.loads((REPO / "uv.lock").read_text())["package"]
    assert [p["version"] for p in locked if p["name"] == "atlas-core"] == [atlas_core.__version__]
    assert cli.main(["version"]) == 0 and atlas_core.__version__ in capsys.readouterr().out


def test_result_prints_the_stored_text(atlas_env, capsys):
    """`atlas result` once printed an empty line, because it read a field that does not exist."""
    handle = "r_" + "a" * 32
    (atlas_env.results / f"{handle}.txt").write_text("the full answer")
    (atlas_env.results / f"{handle}.json").write_text(json.dumps({"job_id": "j_1", "expires_at": "2999-01-01T00:00:00+00:00"}))
    assert cli.main(["result", handle]) == 0
    assert capsys.readouterr().out == "the full answer\n"


@pytest.mark.parametrize("name", ["freebsd14", "cygwin"])
def test_other_systems_get_a_clear_refusal(monkeypatch, name):
    monkeypatch.setattr(sys, "platform", name)
    from atlas_core import entry
    for start in (entry.cli, entry.mcp, lambda: cli.main(["version"])):
        with pytest.raises(SystemExit) as e:
            start()
        assert "macOS, Linux and Windows" in str(e.value) and name in str(e.value)


# ---- first run

def test_doctor_explains_a_missing_home(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ATLAS_HOME", str(tmp_path / "none"))
    with pytest.raises(SystemExit) as e:
        cli.main(["doctor"])
    assert e.value.code == 4 and f"atlas --home {tmp_path / 'none'} init" in capsys.readouterr().out
    assert not (tmp_path / "none").exists()


def test_a_new_home_switches_nothing_on(tmp_path, monkeypatch):
    monkeypatch.setenv("ATLAS_HOME", str(tmp_path / "home with spaces \u00fc\u65e5"))
    monkeypatch.setenv("ATLAS_COORDINATION_DIR", str(tmp_path / "c"))
    api.init_home()
    rows = {c["check"]: c for c in api.system_checks()}
    assert rows["home"]["state"] == "ok" and rows["providers"]["state"] == "info" and "atlas run" in rows["providers"]["detail"]
    assert not any(c["state"] == "problem" for c in rows.values())
    p = api.P()
    assert not any(v.get("delegation_authorized") or v.get("models") for v in config.providers(p).values())
    assert config.projects(p) == [] and api.list_agents() == [] and not p.schedules.exists()


# ---- starter content

ITEMS = sorted(d.name for k in ("agents", "skills") for d in (REPO / "starter" / k).iterdir() if d.is_dir())


def test_starter_content_is_listed_and_not_installed(atlas_env):
    rows = api.list_starter()
    assert sorted(r["id"] for r in rows) == ITEMS and len(rows) >= 7
    assert not any(r["installed"] for r in rows) and all(r["description"] for r in rows)


@pytest.mark.parametrize("item", ITEMS)
def test_starter_item_is_valid_and_never_replaces_the_users_copy(atlas_env, item):
    plan = api.stage_starter(item)
    api.apply_change(plan["id"], channel="gui", reviewed_id=plan["id"])
    assert next(r for r in api.list_starter() if r["id"] == item)["installed"]
    with pytest.raises(api.AtlasError, match="already in your home"):
        api.stage_starter(item)


def test_starter_agents_name_no_provider_model_or_skill():
    for f in (REPO / "starter" / "agents").glob("*/profile.yaml"):
        d = yaml.safe_load(f.read_text())
        assert (d["execution"]["provider"], d["execution"]["model"], d["skills"]) == ("inherit", "inherit", [])
        assert d["permissions"]["network"] == "none" and d["execution"]["sandbox_required"] is True


def test_starter_agent_that_writes_needs_the_owner(atlas_env):
    assert api.preview_change(api.stage_starter("software-engineer")["id"])["requires_owner_approval"]
    assert not api.preview_change(api.stage_starter("code-reviewer")["id"])["requires_owner_approval"]


# ---- time zones

def test_editor_offers_the_machines_own_zone_first(atlas_env, monkeypatch):
    from atlas_core.sched import service, triggers
    assert triggers.DEFAULT_TZ == "UTC"
    monkeypatch.setenv("TZ", "Pacific/Auckland")
    zones = service.options()["timezones"]
    assert zones[0] == "Pacific/Auckland" and "UTC" in zones and len(zones) == len(set(zones))
    monkeypatch.setenv("TZ", "Not/AZone")
    assert service.local_timezone() is None and service.options()["timezones"][0] == "UTC"


# ---- model servers

@pytest.fixture
def server():
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200 if self.path == "/api/version" else 404)
            self.end_headers()

        def log_message(self, *a): pass
    s = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{s.server_port}/v1"
    s.shutdown()


def test_health_path_is_configurable(server):
    assert not resolver.probe_provider({"endpoint": server})["healthy"]
    h = resolver.probe_provider({"endpoint": server, "health_path": "/api/version"})
    assert h["healthy"] and h["url"].endswith("/api/version")


@pytest.mark.parametrize("line,extra,found", [
    ("/opt/x/llama-server -m model.gguf", (), True), ("/usr/bin/python3 -m mlx_lm.server --port 1", (), True),
    ("/opt/x/my-server --port 9", (), False), ("/opt/x/my-server --port 9", ("my-server",), True),
    ("/usr/bin/python3 -m serving.main --port 9", ("serving.main",), True),
    ("/usr/bin/python3 run.py --port 9", ("run.py --port 9",), True),
    ("/usr/bin/vim llama-server.md", (), False), ("grep ollama notes.txt", (), False)])
def test_other_model_servers_can_be_named(monkeypatch, line, extra, found):
    monkeypatch.setattr(local_models.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout=line + "\n"))
    assert bool(local_models._processes(extra)) is found


def test_provider_options_fit_the_schema(atlas_env):
    data = {"schema_version": 1, "providers": {"my-server": {"harness": "pi", "executor": "pi", "locality": "local", "auth": "local", "isolation": "kernel_sandbox",
            "endpoint": "http://127.0.0.1:11434/v1", "health_path": "/api/version", "max_concurrent_runs": 2, "model_processes": ["my-server"], "models": [{"id": "m"}]}}}
    assert config.schema_errors(atlas_env, "providers", data) == []
    data["providers"]["my-server"]["health_path"] = "http://elsewhere.example/"
    assert config.schema_errors(atlas_env, "providers", data)


def test_provider_key_can_come_from_the_keychain(atlas_env, monkeypatch):
    calls = []

    def run(argv, **k):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0 if argv[3] == "known" else 44, stdout="synthetic-value\n" if argv[3] == "known" else "")
    monkeypatch.setattr(runner.subprocess, "run", run)
    assert runner._read_secret(atlas_env, "keychain:known") == "synthetic-value"
    with pytest.raises(Exception) as e:
        runner._read_secret(atlas_env, "keychain:unknown")
    assert e.value.code == "secret_unavailable" and calls[0][0] == "/usr/bin/security"


# ---- optional parts stay out of the core

def test_core_starts_without_optional_modules():
    """Desktop QA, device drivers, the scheduler and the GUI load only when they are used."""
    code = ("import sys, json; import atlas_core.cli as c; c.build(); "
            "print(json.dumps([m for m in sys.modules if m.startswith(('atlas_core.', 'fastmcp', 'uvicorn', 'starlette'))]))")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env={"PYTHONPATH": str(REPO / "core"), "PATH": "/usr/bin:/bin"})
    mods = json.loads(r.stdout)
    assert not [m for m in mods if m.split(".")[0] != "atlas_core" or m.split(".")[-1] in ("qa_player", "qa_review", "runtime_drivers", "gui_server", "daemon", "starter")]


# ---- examples

EXAMPLES = {"projects.yaml": "projects", "commands.yaml": "commands", "schedule-file-digest.yaml": "schedule", "scheduler.yaml": "scheduler",
            **{f.name: "providers" for f in (REPO / "examples").glob("providers-*.yaml")}}


@pytest.mark.parametrize("name", sorted(EXAMPLES))
def test_example_fits_its_schema(atlas_env, name):
    assert config.schema_errors(atlas_env, EXAMPLES[name], yaml.safe_load((REPO / "examples" / name).read_text())) == []


def test_every_example_is_tested():
    assert {f.name for f in (REPO / "examples").glob("*.yaml")} == {*EXAMPLES, "verify_profiles.yaml"}


def test_example_checks_agent_and_skill_are_valid(atlas_env):
    from atlas_core import skills, verify_loop
    (atlas_env.config / "verify_profiles.yaml").write_text((REPO / "examples" / "verify_profiles.yaml").read_text())
    profs = verify_loop.load_profiles(atlas_env.config, atlas_env.defaults)
    assert {"python-tests", "node-tests", "flutter-verify", "unity-full", "cargo-test"} <= set(profs)
    from atlas_core import vsandbox
    caps = vsandbox.load_capabilities(atlas_env.sandbox)
    grants = {k: bool(vsandbox.effective(caps, v)["needs_grant"]) for k, v in profs.items()}
    assert not grants["python-tests"] and not grants["node-tests"] and grants["cargo-test"] and grants["unity-full"]
    d = REPO / "examples" / "agents" / "release-manager"
    api.create_draft("release-manager", files={f.name: f.read_text() for f in d.iterdir()})
    assert api.validate_draft("release-manager")["ok"]
    assert skills.check_skill_dir(REPO / "examples" / "skills" / "meeting-summary", expected_name="meeting-summary")["valid"]


@pytest.mark.parametrize("name,on", [("minimal", set()), ("cloud-harness", {"codex"}), ("local", {"pi-local"}),
                                     ("several-local", {"pi-local", "second-server"}), ("hybrid", {"codex", "pi-local"})])
def test_provider_examples_authorize_exactly_what_they_say(atlas_env, name, on):
    (atlas_env.config / "providers.yaml").write_text((REPO / "examples" / f"providers-{name}.yaml").read_text())
    assert {k for k, v in config.providers(atlas_env).items() if v.get("delegation_authorized")} == on


def test_links_in_the_documentation_exist():
    import re
    for f in [*REPO.glob("*.md"), *(REPO / "docs").glob("*.md"), *(REPO / "examples").glob("*.md")]:
        for link in re.findall(r"\]\((?!https?:)([^)#]+)", f.read_text()):
            assert (f.parent / link).exists(), f"{f.name}: {link}"


# ---- first use

def test_a_failed_check_says_why(tmp_path):
    import subprocess
    from atlas_core import verify_loop
    prof = {"steps": [{"id": "my check", "argv": ["x"], "parser": "exit_code"}]}
    run = lambda argv, **k: subprocess.CompletedProcess(argv, 1, stdout="", stderr="AssertionError: two plus two\napi_key=abcdef1234567890\n")
    st = verify_loop.run_profile(prof, str(tmp_path), tmp_path / "ev", runner=run)["steps"][0]
    assert "AssertionError: two plus two" in st["output_tail"] and "abcdef1234567890" not in st["output_tail"]
    log = (tmp_path / "ev" / "step-my_check.log").read_text()
    assert "AssertionError" in log and "abcdef1234567890" not in log


def _register(env, pid, path, access):
    from atlas_core import projects
    plan = projects.stage_set(env, pid, path=str(path), access=access, reason="a test project", requested_by="test")
    api.apply_change(plan["id"], channel="cli-tty", reviewed_id=plan["id"])


def test_after_the_first_registration_edits_to_the_file_give_no_access(atlas_env, tmp_path):
    from atlas_core import policy
    f = atlas_env.config / "projects.yaml"
    f.write_text("schema_version: 1\nprojects: []\n")
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir(); b.mkdir()
    _register(atlas_env, "a", a, "read_only")
    f.write_text(f.read_text() + f"  - {{id: b, path: '{b}', access: write}}\n")
    assert policy.authorize_workspace(atlas_env, a.resolve(), need_write=False)[0]
    assert policy.authorize_workspace(atlas_env, b.resolve(), need_write=False)[0] is None


def test_projects_written_by_hand_are_not_approved_by_adding_another(atlas_env, tmp_path):
    from atlas_core import projects
    for n in "ab":
        (tmp_path / n).mkdir()
    (atlas_env.config / "projects.yaml").write_text(f"schema_version: 1\nprojects:\n  - {{id: a, path: '{tmp_path / 'a'}', access: write}}\n")
    _register(atlas_env, "b", tmp_path / "b", "read_only")
    assert projects.list_projects(atlas_env)["baseline"] is False


def test_a_skill_can_be_deleted_only_with_approval(atlas_env):
    from atlas_core import skills
    p = api.stage_skill_import(str(REPO / "examples" / "skills" / "meeting-summary"))
    api.apply_change(p["id"], channel="cli", reviewed_id=p["id"])
    plan = api.stage_skill_delete("meeting-summary")
    with pytest.raises(api.AtlasError):
        api.apply_change(plan["id"], channel="cli", reviewed_id=plan["id"])
    api.apply_change(plan["id"], channel="cli-tty", reviewed_id=plan["id"])
    assert not skills.get_skill(atlas_env, "meeting-summary")
    with pytest.raises(api.AtlasError):
        api.stage_skill_delete("atlas")


def test_a_relative_home_is_refused(monkeypatch):
    from atlas_core.paths import AtlasPaths, PathError
    monkeypatch.setenv("ATLAS_HOME", "some/folder")
    with pytest.raises(PathError, match="absolute"):
        AtlasPaths.from_env()


def test_a_home_inside_an_installed_program_is_refused(monkeypatch, tmp_path):
    import sys
    from atlas_core import paths
    monkeypatch.setattr(paths, "PACKAGED", True)
    monkeypatch.setattr(paths, "REPO_ROOT", tmp_path / "env/lib/atlas_core/_dist")
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "env"))
    for inside in ("env/lib/atlas_core/h", "env/h"):
        monkeypatch.setenv("ATLAS_HOME", str(tmp_path / inside))
        with pytest.raises(paths.PathError):
            paths.AtlasPaths.from_env()
    monkeypatch.setenv("ATLAS_HOME", str(tmp_path / "h"))
    assert paths.AtlasPaths.from_env()


def test_tables_do_not_cut_the_explanation():
    from atlas_core import cli
    assert "x" * 200 in cli.table([{"id": "a", "why": "x" * 200}], ["id", "why"])


@pytest.mark.parametrize("rel", ["config/providers.yaml", "config/projects.yaml", "config/policy.yaml", "config/verify_profiles.yaml",
                                 "config/commands.yaml", "config/scheduler.yaml", "config/qa_scenarios.yaml", "config/skills.yaml",
                                 "mcp/registry.yaml", "tools/registry.yaml"])
def test_doctor_names_a_settings_file_it_cannot_read(atlas_env, rel):
    f = atlas_env.root / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("schema_version: 1\nx: [unclosed\n")
    bad = [c for c in api.system_checks() if c["state"] == "problem"]
    assert any(str(f) in c["detail"] and "line" in c["detail"] for c in bad), bad


def test_one_bad_mcp_entry_does_not_stop_the_gateway(atlas_env):
    from atlas_core import gateway
    good = {"transport": "stdio", "command": "/usr/bin/true", "enabled": False}
    atlas_env.mcp_registry.parent.mkdir(parents=True, exist_ok=True)
    atlas_env.mcp_registry.write_text(yaml.safe_dump({"schema_version": 1, "servers": {"good": good, "old": {**good, "note": "x"}}}))
    ok, bad = config.usable_mcp_servers(atlas_env)
    assert set(ok) == {"good"} and set(bad) == {"old"}
    assert gateway.build_gateway(paths=atlas_env)


def test_a_project_path_never_depends_on_the_current_folder(atlas_env, tmp_path, monkeypatch):
    from atlas_core import projects
    with pytest.raises(api.AtlasError, match="absolute"):
        projects.stage_set(atlas_env, "rel", path="p", access="write", reason="a test project", requested_by="test")
    (tmp_path / "p").mkdir()
    monkeypatch.chdir(tmp_path)
    (atlas_env.config / "projects.yaml").write_text("schema_version: 1\nprojects:\n  - {id: rel, path: p, access: write}\n")
    with pytest.raises(config.ConfigError, match="absolute"):
        config.projects(atlas_env)
