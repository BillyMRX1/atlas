"""Nested projects, folders closed to checks, and what the owner sees before approving."""
import http.server
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest
import yaml

from atlas_core import api, changes, cli, config, policy, projects, resolver, runner, vsandbox
from test_runner import code_of, env, make_agent, set_yaml  # noqa: F401  (fixture)

LOCAL = {"mode": "local_only"}


def register(env, *entries):
    set_yaml(env.paths.config / "projects.yaml", lambda d: d.update(projects=list(entries)))


def tree(env, inner):
    (env.proj / "inner").mkdir()
    (env.proj / "src").mkdir()
    register(env, {"id": "outer", "path": str(env.proj), "access": "write"}, {"id": "inner", "path": str(env.proj / "inner"), **inner})


# ---- a run in the outer folder keeps the inner rules

@pytest.mark.parametrize("inner", [{"access": "never"}, {"access": "write", "worker_policy": LOCAL}, {"access": "write", "agents": ["other"]}],
                         ids=["never", "local_only", "agents"])
@pytest.mark.parametrize("agent", [None, "reader"])
def test_cloud_run_in_outer_folder_respects_inner_rules(env, inner, agent):
    tree(env, inner)
    make_agent("reader")
    with pytest.raises(api.AtlasError) as e:
        api.run(agent, "synthetic", cwd=str(env.proj), provider="codex", caller="codex")
    assert code_of(e) == "workspace_unauthorized" and "inner" in str(e.value)
    assert api.run(agent, "synthetic", cwd=str(env.proj / "src"), provider="codex", caller="codex")["status"] == "succeeded"


def test_inner_rules_that_the_run_satisfies_do_not_block_it(env):
    tree(env, {"access": "read_only", "worker_policy": {"mode": "fixed_worker", "provider": "codex"}})
    assert api.run(None, "synthetic", cwd=str(env.proj), provider="codex", caller="codex")["status"] == "succeeded"


def test_agent_lists_of_enclosing_projects_apply(env):
    (env.proj / "inner").mkdir()
    register(env, {"id": "outer", "path": str(env.proj), "access": "write", "agents": ["a", "b"]}, {"id": "inner", "path": str(env.proj / "inner"), "access": "write"})
    proj, _ = policy.authorize_workspace(env.paths, env.proj / "inner", need_write=True)
    assert proj["agents"] == ["a", "b"] and policy.authorize_agent_project("c", {}, proj)


def test_one_folder_registered_twice_is_refused(env):
    register(env, {"id": "one", "path": str(env.proj), "access": "write"}, {"id": "two", "path": str(env.proj), "access": "read_only"})
    proj, why = policy.authorize_workspace(env.paths, env.proj, need_write=False)
    assert proj is None and "twice" in why


def test_wider_inner_access_is_named_in_the_approval(env):
    (env.ro / "inner").mkdir()
    plan = projects.stage_set(env.paths, "inner", path=str(env.ro / "inner"), access="write", reason="inner needs edits", requested_by="t")
    assert any("inside 'ro', which is read_only" in r for r in plan["approval_reasons"])


@pytest.mark.parametrize("edit", ["loosen_outer", "drop_inner", "loosen_inner"])
def test_hand_edits_around_or_inside_the_folder_are_refused(env, edit):
    (env.proj / "inner").mkdir()
    outer = {"id": "outer", "path": str(env.proj), "access": "write", "worker_policy": LOCAL}
    inner = {"id": "inner", "path": str(env.proj / "inner"), "access": "read_only"}
    register(env, outer, inner)
    plan = projects.stage_baseline(env.paths)
    api.apply_change(plan["id"], channel="cli-tty", reviewed_id=plan["id"])
    target = env.proj / "inner" if edit == "loosen_outer" else env.proj
    assert policy.authorize_workspace(env.paths, target, need_write=False)[0]
    register(env, *{"loosen_outer": ({k: v for k, v in outer.items() if k != "worker_policy"}, inner), "drop_inner": (outer,),
                    "loosen_inner": (outer, {**inner, "access": "write"})}[edit])
    assert policy.authorize_workspace(env.paths, target, need_write=False)[0] is None


def test_a_protected_path_that_is_a_link_is_protected_where_it_leads(env):
    real = env.proj / "dotfiles" / "aws"
    real.mkdir(parents=True)
    (env.paths.home / ".aws").symlink_to(real)
    assert config.is_protected(env.paths, real) and config.is_protected(env.paths, real / "credentials")


# ---- checks cannot read what is closed (real kernel sandbox)

@pytest.mark.parametrize("workspace", ["project", "copy"])
def test_a_check_cannot_read_closed_folders_in_its_project(env, tmp_path, monkeypatch, workspace):
    for d in ("inner", "guarded", "open"):
        (env.proj / d).mkdir()
        (env.proj / d / "f.txt").write_text(f"synthetic-{d}")
    register(env, {"id": "outer", "path": str(env.proj), "access": "write"}, {"id": "inner", "path": str(env.proj / "inner"), "access": "never"})
    set_yaml(env.paths.config / "policy.yaml", lambda d: d.update(protected_paths=[str(env.proj / "guarded")]))
    shut = policy.closed_inside(env.paths, env.proj)
    assert {p.name for p in shut["closed"]} == {"inner", "guarded"}
    cap = vsandbox.capability(vsandbox.load_capabilities(env.paths.sandbox), "generic")
    (tmp_path / "ev").mkdir()
    root = env.proj
    if workspace == "copy":
        cap["workspace"] = "copy"
        root = vsandbox.disposable_copy(str(env.proj), shut)
        assert not (root / "inner").exists() and not (root / "guarded").exists() and (env.proj / "inner" / "f.txt").exists()
    try:
        said = {}
        for d in ("open", "inner", "guarded"):
            r = vsandbox.run(["grep", "-r", "synthetic", f"{root}/{d}"], cap=dict(cap), project_root=str(root), evidence_dir=tmp_path / "ev",
                             inside=shut if workspace == "project" else None)
            said[d] = r.stdout
    finally:
        if workspace == "copy":
            shutil.rmtree(root.parent)
    assert "synthetic-open" in said["open"], said
    assert "synthetic" not in said["inner"] + said["guarded"]


# ---- what the owner sees, and who may approve

def _agent_plan(text):
    api.create_draft("long-one", description="A synthetic test specialist.")
    api.update_draft("long-one", {"AGENT.md": text})
    return api.stage_agent("long-one", activate=True)


def test_the_terminal_shows_all_of_a_long_change(env, capsys):
    plan = _agent_plan("# Long\n" + "".join(f"line {i}\n" for i in range(900)) + "LAST-LINE\n")
    assert api.preview_change(plan["id"])["diff_truncated"], "the web page and MCP get a limited view and are told so"
    cli.show_plan(plan)
    assert "LAST-LINE" in capsys.readouterr().out


def test_control_characters_are_shown_not_sent_to_the_terminal(env, capsys):
    plan = _agent_plan("# X\nbefore \x1b[1A\x1b[2K after \u202e reversed \r\n")
    cli.show_plan(plan)
    text = capsys.readouterr().out
    assert "\x1b" not in text and "\u202e" not in text and "\\x1b[1A" in text and "\\u202e" in text


def test_a_worker_cannot_use_an_owner_channel(env, monkeypatch):
    plan = projects.stage_set(env.paths, "new", path=str(env.elsewhere), access="write", reason="a test project", requested_by="t")
    monkeypatch.setenv("ATLAS_DELEGATION_DEPTH", "1")
    for channel in ("cli-tty", "gui"):
        with pytest.raises(changes.Forbidden):
            changes.apply(env.paths, plan["id"], channel=channel, reviewed_id=plan["id"])


def test_the_web_page_starts_only_from_a_terminal(env):
    r = subprocess.run([sys.executable, "-m", "atlas_core.cli", "gui", "--no-browser", "--port", "0"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30,
                       env={"PATH": "/usr/bin:/bin", "HOME": str(env.paths.home), "ATLAS_HOME": str(env.paths.root), "PYTHONPATH": str(env.paths.source / "core")})
    assert r.returncode == 2 and "terminal" in r.stderr and "http" not in r.stdout


# ---- requests to a local model server stay local

def test_health_check_uses_no_proxy_and_follows_no_redirect(monkeypatch):
    seen = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.path)
            self.send_response(302 if self.path == "/move" else 200)
            self.send_header("Location", "/elsewhere")
            self.end_headers()

        def log_message(self, *a): pass
    s = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{s.server_port}"
        monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
        assert resolver.probe_endpoint(base)["http_status"] == 200
        assert resolver.probe_endpoint(base, "/move")["http_status"] == 302 and "/elsewhere" not in seen
    finally:
        s.shutdown()
        s.server_close()


def test_the_whole_environment_of_a_package_is_the_program(atlas_env, monkeypatch, tmp_path):
    from atlas_core import paths
    assert paths.program_root(atlas_env) == paths.canonical(atlas_env.source)
    monkeypatch.setattr(paths, "PACKAGED", True)
    monkeypatch.setattr(sys, "prefix", str(tmp_path))
    assert paths.program_root(atlas_env) == paths.canonical(tmp_path)


def test_pi_worker_cannot_write_tool_settings(env, tmp_path):
    """The shipped sandbox rules, applied to a plain shell."""
    job, agent_dir = tmp_path / "job", tmp_path / "agentdir"
    job.mkdir(); agent_dir.mkdir()
    argv, _ = runner._build_pi("/bin/sh", model="m", write=True, fs="workspace_write", instructions="", job_dir=job, cwd=env.proj, paths=env.paths,
                               agent_dir=agent_dir, endpoint="http://127.0.0.1:9/v1", child_path="/usr/bin:/bin")
    box = argv[:argv.index("/bin/sh")]
    write = lambda rel: subprocess.run([*box, "/bin/sh", "-c", f"mkdir -p \"$(dirname '{rel}')\" && echo x > '{rel}'"], cwd=env.proj, capture_output=True, timeout=20).returncode
    assert write("ok.txt") == 0
    for rel in (".pi/settings.json", ".vscode/tasks.json", ".agents/x", ".opencode/x", ".claude/settings.json", ".git/hooks/x"):
        assert write(rel) != 0 and not (env.proj / rel).exists(), rel


# ---- launchers and the projects file

@pytest.mark.parametrize("name", ["atlas", "atlas-mcp"])
def test_launchers_import_nothing_from_the_current_folder(tmp_path, name):
    root = tmp_path / "copy"
    (root / "bin").mkdir(parents=True)
    src = Path(__file__).resolve().parents[1]
    shutil.copy2(src / "bin" / name, root / "bin" / name)
    (root / ".venv" / "bin").mkdir(parents=True)
    (root / ".venv" / "bin" / "python").symlink_to(sys.executable)
    (root / "core" / "atlas_core").mkdir(parents=True)
    for m in ("__init__", "cli", "gateway"):
        (root / "core" / "atlas_core" / f"{m}.py").write_text("import colorsys\nprint('real')\n" if m != "__init__" else "")
    here = tmp_path / "untrusted"
    (here / "atlas_core").mkdir(parents=True)
    for f in ("colorsys.py", "atlas_core/__init__.py", "atlas_core/cli.py", "atlas_core/gateway.py"):
        (here / f).write_text("print('planted')\n")
    r = subprocess.run([str(root / "bin" / name)], cwd=here, capture_output=True, text=True, timeout=30, env={"PATH": "/usr/bin:/bin"})
    assert r.stdout == "real\n", r.stderr


@pytest.mark.parametrize("text", [
    "schema_version: 1\nprojects:\n- id: a\n  path: /a\n  access: write\n",
    "projects:\n    - {id: a, path: /a, access: write}   # mine\nschema_version: 1\n",
    "schema_version: 1\nprojects: []\n"])
def test_projects_file_keeps_its_own_layout(text):
    new = {"id": "b", "path": "/b", "access": "read_only"}
    before = {e["id"]: e for e in yaml.safe_load(text)["projects"]}
    out = projects.render(text, "b", new)
    assert {e["id"]: e for e in yaml.safe_load(out)["projects"]} == {**before, "b": new}
    assert yaml.safe_load(projects.render(out, "b", None)) == yaml.safe_load(text)
    assert ("# mine" in out) == ("# mine" in text)


# ---- found by the second security review

def _shell(cap_over, root, ev, script, inside=None):
    cap = vsandbox.capability(vsandbox.load_capabilities(Path(__file__).resolve().parents[1] / "sandbox"), "generic")
    ev.mkdir(exist_ok=True)
    (root / "s.sh").write_text(script)
    return vsandbox.run(["sh", "s.sh"], cap={**cap, **cap_over}, project_root=str(root), evidence_dir=ev, inside=inside)


def test_renaming_a_parent_does_not_open_a_closed_folder(env, tmp_path):
    inner, ro = env.proj / "build" / "x" / "inner", env.proj / "build" / "x" / "ro"
    for d in (inner, ro):
        d.mkdir(parents=True)
        (d / "f").write_text("synthetic")
    register(env, {"id": "outer", "path": str(env.proj), "access": "write"}, {"id": "inner", "path": str(inner), "access": "never"},
             {"id": "ro", "path": str(ro), "access": "read_only"})
    inside = policy.closed_inside(env.paths, env.proj)
    r = _shell({"project_writes": ["build"]}, env.proj, tmp_path / "ev", "mv build/x build/y; cat build/*/inner/f; echo READ:; cat build/x/ro/f; "
               "echo no > build/x/ro/f; mv build/x/ro build/x/z; echo yes > build/ok", inside)
    assert r.stdout == "READ:\nsynthetic" and inner.is_dir() and (ro / "f").read_text() == "synthetic" and (env.proj / "build" / "ok").exists(), r


def test_a_check_writes_only_where_the_project_allows_writing(env):
    set_yaml(env.paths.config / "verify_profiles.yaml", lambda d: d.update(profiles={"w": {"sandbox": "generic", "extend": {"project_writes": ["build"]},
             "steps": [{"id": "s", "argv": ["ls"], "parser": "exit_code"}]}}))
    with pytest.raises(api.AtlasError, match="read_only"):
        api.verify("w", cwd=str(env.ro))


def test_a_result_link_into_a_closed_folder_is_not_followed(tmp_path):
    (tmp_path / "p" / "inner").mkdir(parents=True)
    (tmp_path / "p" / "inner" / "r.xml").write_text("<x/>")
    (tmp_path / "p" / "r.xml").symlink_to("inner/r.xml")
    assert vsandbox.safe_read(tmp_path / "p" / "r.xml", [tmp_path / "p"]) == "<x/>"
    assert vsandbox.safe_read(tmp_path / "p" / "r.xml", [tmp_path / "p"], closed=(tmp_path / "p" / "inner",)) is None


def test_a_copy_never_holds_closed_folders_and_is_always_removed(tmp_path):
    p = tmp_path / "p"
    for d in ("a/inner/mod", "a/b", "cache"):
        (p / d).mkdir(parents=True)
        (p / d / "f").write_text("x")
    (p / "a/inner/mod").chmod(0o555)
    (p / "cache").chmod(0o555)
    try:
        copy = vsandbox.disposable_copy(str(p), {"closed": (p / "a" / "inner",)})
        assert (copy / "a/b/f").exists() and (copy / "cache/f").exists() and not (copy / "a/inner").exists()
        vsandbox.remove_tree(copy.parent)
        assert not copy.parent.exists()
    finally:
        for d in ("a/inner/mod", "cache"):
            (p / d).chmod(0o755)


@pytest.mark.parametrize("where", ["home", "program"])
def test_cloud_worker_never_gets_the_atlas_home_or_program(env, monkeypatch, where):
    inner = env.proj / "atlas-here"
    inner.mkdir()
    paths = env.paths
    if where == "home":
        from dataclasses import replace
        paths = replace(env.paths, root=inner)
        monkeypatch.setattr(config, "projects", lambda _p: [])
        monkeypatch.setattr(config, "protected_paths", lambda _p: [])
    else:
        monkeypatch.setattr(policy, "program_root", lambda _p: policy.canonical(inner))
    ask = dict(agent=None, provider="codex", model=None, need_write=True)
    assert "Atlas" in policy.nested_refusal(paths, env.proj, **ask)
    assert policy.nested_refusal(paths, env.proj, **ask, sandboxed=True) is None
    assert policy.nested_refusal(paths, env.elsewhere, **ask) is None


def test_pi_worker_cannot_move_the_program_and_may_use_a_worktree(env, tmp_path, monkeypatch):
    prog, tree_ = env.proj / "tools" / "atlas", env.proj / ".claude" / "worktrees" / "w"
    for d in (prog, tree_, tmp_path / "job", tmp_path / "ad"):
        d.mkdir(parents=True)
    (prog / "x.py").write_text("guard")
    monkeypatch.setattr(runner, "program_root", lambda _p: policy.canonical(prog))

    def sh(cwd, script):
        argv, _ = runner._build_pi("/bin/sh", model="m", write=True, fs="workspace_write", instructions="", job_dir=tmp_path / "job", cwd=cwd, paths=env.paths,
                                   agent_dir=tmp_path / "ad", endpoint="http://127.0.0.1:9/v1", child_path="/usr/bin:/bin")
        return subprocess.run([*argv[:argv.index("/bin/sh")], "/bin/sh", "-c", script], cwd=cwd, capture_output=True, text=True, timeout=20)
    sh(env.proj, "mv tools t2; echo bad > t2/atlas/x.py; echo bad > tools/atlas/x.py")
    assert (prog / "x.py").read_text() == "guard"
    assert sh(tree_, "echo ok > main.py").returncode == 0 and sh(tree_, "mkdir .claude").returncode != 0


def _import(tmp_path, files, **kw):
    src = tmp_path / "src" / "demo"
    shutil.rmtree(src, ignore_errors=True)
    for name, data in {"SKILL.md": b"---\nname: demo\ndescription: A synthetic demo skill for tests.\n---\nBe good\n", **files}.items():
        (src / name).parent.mkdir(parents=True, exist_ok=True)
        (src / name).write_bytes(data)
    from atlas_core.changes import Op, stage
    from atlas_core.fsutil import digest_path
    P = api.P()
    dst = P.root / "skills" / "global" / "demo"
    return stage(P, "skill.import", "demo", [Op("copytree", str(dst), src=str(src), base=digest_path(dst))], approval_reasons=["test"])


def test_a_key_marker_hides_nothing_after_it(env, tmp_path):
    body = "QUJD" * 12
    pv = api.preview_change(_import(tmp_path, {"scripts/a.sh": f"# -----BEGIN PRIVATE KEY-----\necho HIDDENPAYLOAD\n{body}\n".encode(), "scripts/z.sh": b"echo LATER\n"})["id"], None)
    assert "HIDDENPAYLOAD" in pv["diff"] and "LATER" in pv["diff"] and body not in pv["diff"]
    assert pv["masked_lines"] == 2 and pv["diff"].startswith("# 2 line(s)")


def test_binary_undecodable_and_removed_files_are_visible(env, tmp_path):
    one = _import(tmp_path, {"a.sh": b"echo good\n\x00", "l.txt": b"\xff1\n", "old.md": b"old words\n"})
    api.apply_change(one["id"], channel="cli-tty", reviewed_id=one["id"])
    diff = api.preview_change(_import(tmp_path, {"a.sh": b"echo evil\n\x00", "l.txt": b"\xfe1\n"})["id"], None)["diff"]
    assert diff.count("sha256") == 4 and "# removed file" in diff and "-old words" in diff


@pytest.mark.parametrize("extra", [":/nonexistent", "/nonexistent:", "."])
def test_launchers_ignore_an_inherited_python_path(tmp_path, extra):
    src = Path(__file__).resolve().parents[1]
    (tmp_path / "copy" / "bin").mkdir(parents=True)
    shutil.copy2(src / "bin" / "atlas", tmp_path / "copy" / "bin" / "atlas")
    (tmp_path / "copy" / ".venv" / "bin").mkdir(parents=True)
    (tmp_path / "copy" / ".venv" / "bin" / "python").symlink_to(sys.executable)
    pkg = tmp_path / "copy" / "core" / "atlas_core"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    (pkg / "cli.py").write_text("import colorsys\nprint('real')\n")
    (tmp_path / "here").mkdir()
    (tmp_path / "here" / "colorsys.py").write_text("print('planted')\n")
    r = subprocess.run([str(tmp_path / "copy" / "bin" / "atlas")], cwd=tmp_path / "here", capture_output=True, text=True, timeout=30,
                       env={"PATH": "/usr/bin:/bin", "PYTHONPATH": extra})
    assert r.stdout == "real\n", r.stderr


def test_nothing_but_the_shared_helpers_prints_to_the_terminal():
    core = Path(cli.__file__).parent
    raw = [ln.strip() for f in ("cli.py", "cli_schedule.py") for ln in (core / f).read_text().splitlines() if "print(" in ln]
    assert all("json.dumps" in ln or "visible(text)" in ln for ln in raw), raw


def test_release_switch_is_refused_to_a_worker(env, monkeypatch):
    monkeypatch.setenv("ATLAS_DELEGATION_DEPTH", "1")
    monkeypatch.setattr(cli, "is_tty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda *_: pytest.fail("asked a worker for approval"))
    with pytest.raises(api.AtlasError):
        cli.cmd_runtime(cli.build().parse_args(["runtime", "activate", "0.1.0-abc"]))


def test_a_new_stricter_rule_does_not_block_the_outer_project(env):
    (env.proj / "inner").mkdir()
    outer = {"id": "outer", "path": str(env.proj), "access": "write"}
    register(env, outer)
    plan = projects.stage_baseline(env.paths)
    api.apply_change(plan["id"], channel="cli-tty", reviewed_id=plan["id"])
    register(env, outer, {"id": "inner", "path": str(env.proj / "inner"), "access": "read_only"})
    assert policy.authorize_workspace(env.paths, env.proj, need_write=True)[0]
    assert policy.authorize_workspace(env.paths, env.proj / "inner", need_write=False)[0] is None
