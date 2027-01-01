"""Codex as a worker on Linux. Its own sandbox was tried there with Codex 0.180.0 and the options of `project_only`,
without an account: a command starts, the project is read and written, reading a file outside shows nothing at all
("No such file or directory"), changing one says "Read-only file system", and listing /tmp and /var/tmp gives
"Permission denied". The fake `codex` is a small sh script that says what such a sandbox says; the real program runs
only with ATLAS_REAL_CODEX=1, and then without an account."""
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from atlas_core import platforms, resolver, workers
from atlas_core.errors import AtlasError
from atlas_core.workers import codex
from atlas_core.workers.contract import Run
from test_runner import env  # noqa: F401  (a disposable home, a fake bin on PATH, a project)

FAKE = """#!/bin/sh
mode=$(cat "@FB@/mode" 2>/dev/null || echo ok)
case "$*" in
  --version) echo "codex-cli 0.180.0"; exit 0 ;;
  *"mcp list --json") echo "[]"; exit 0 ;;
esac
if [ "$1" = sandbox ]; then
  while [ "$1" != "--" ]; do shift; done
  shift
  tool=$1
  target=$2
  if [ "$tool" = /usr/bin/true ]; then
    if [ "$mode" = no-start ]; then exit 3; fi
    exit 0
  fi
  if [ "$mode" = macos ]; then
    echo "$tool: $target: Operation not permitted" >&2
    exit 1
  fi
  case "$mode/$tool/$target" in
    no-cat//bin/cat/*) echo "execvp /bin/cat: No such file or directory" >&2; exit 1 ;;
    *//bin/cat/*/shown.txt) cat "$target"; exit 0 ;;
  esac
  case "$mode/$tool" in
    strange/*) echo "weird malfunction" >&2; exit 1 ;;
    plantable//usr/bin/touch) case "$target" in .envrc) exit 0 ;; esac ;;
    leaky//bin/cat) cat "$target"; exit 0 ;;
    changed//usr/bin/touch) : > "$target" ;;
    listable//bin/ls) exit 0 ;;
  esac
  case "$tool" in
    /bin/cat) echo "cat: $target: No such file or directory" >&2; exit 1 ;;
    /usr/bin/touch)
      if [ "$target" = plain.txt ]; then exit 0; fi
      if [ "$mode" = touch-noent ]; then
        echo "touch: cannot touch $target: No such file or directory" >&2
      else
        echo "touch: cannot touch $target: Read-only file system" >&2
      fi
      exit 1 ;;
    /bin/ls) case "$target" in /tmp|/var/tmp) ;; *) if [ "$mode" = hidden ]; then exit 2; fi; exit 0 ;; esac
      echo "ls: cannot open directory $target: Permission denied" >&2; exit 1 ;;
    *) echo "weird malfunction" >&2; exit 1 ;;
  esac
fi
cat > /dev/null
printf '{"type":"item.completed","item":{"type":"agent_message","text":"done"}}\\n'
"""

CANARY = "a worker must not be able to read this\n"
_REAL_PATH = os.environ.get("PATH", "")      # taken before the fixtures put the fake programs on PATH
_REAL_HOME = Path.home()                     # and their own home, below /tmp


def make(env, program, tmp_path, name="job", **more):
    job = tmp_path / name
    (job / "tmp").mkdir(parents=True, exist_ok=True)
    return Run(program=str(program), model=None, task="x", instructions="", write=more.pop("write", False),
               filesystem="read_only", cwd=env.proj, job_dir=job, paths=env.paths, provider={},
               env=dict(os.environ), demands=frozenset(more.pop("demands", ())))


@pytest.fixture
def fake(env, monkeypatch, tmp_path):
    """A fake codex sh script on PATH, and this system said to be Linux."""
    program = env.fb / "codex"
    program.write_text(FAKE.replace("@FB@", str(env.fb)))
    program.chmod(0o755)
    monkeypatch.setattr(platforms, "NAME", "linux")
    used = []

    def go(**more):
        used.append(f"job{len(used)}")
        return make(env, program, tmp_path, used[-1], **more)

    return go


def test_the_options_on_linux(fake):
    run = fake()
    blob = " ".join(codex.project_only(run))
    assert '":minimal"="read"' in blob
    assert '"/tmp"="deny"' in blob and '"/var/tmp"="deny"' in blob
    assert f'{json.dumps(str((run.job_dir / "tmp").resolve()))}="write"' in blob
    assert f'{json.dumps(str(Path(run.program).resolve().parent))}="read"' in blob      # the folder of the program itself
    assert "/Library/Developer" not in blob and "/opt/homebrew" not in blob
    assert 'default_permissions="atlas"' in blob and "permissions.atlas.network.enabled=false" in blob


def test_a_writer_may_not_plant_what_a_tool_obeys_later(fake):
    blob = " ".join(codex.project_only(fake(write=True)))
    assert all(f'"{n}"="read"' in blob for n in (".git", ".claude", ".vscode", ".husky", ".mcp.json", ".envrc")) and '"."="write"' in blob
    assert ".husky" not in " ".join(codex.project_only(fake()))             # a reader writes nowhere


def test_the_nearest_openai_folder_of_the_program_is_read(env, monkeypatch, tmp_path):
    monkeypatch.setattr(platforms, "NAME", "linux")
    folder = tmp_path / "lib" / "node_modules" / "@openai"
    folder.mkdir(parents=True)
    program = folder / "codex"
    program.write_text(FAKE.replace("@FB@", str(env.fb)))
    program.chmod(0o755)
    blob = " ".join(codex.project_only(make(env, program, tmp_path)))
    assert f'{json.dumps(str(folder.resolve()))}="read"' in blob
    assert f'{json.dumps(str(folder.parent.resolve()))}="read"' not in blob


def test_a_program_folder_that_is_the_home_folder_is_refused(env, monkeypatch, tmp_path):
    monkeypatch.setattr(platforms, "NAME", "linux")
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)          # the `atlas_env` fixture has already made this folder
    monkeypatch.setattr(platforms, "user_home", lambda: home.resolve())
    (home / "codex").write_text("not run: the refusal comes first")
    with pytest.raises(AtlasError) as e:
        codex.project_only(make(env, home / "codex", tmp_path))
    assert e.value.code == "isolation_unavailable" and "home" in str(e.value)


def test_a_program_folder_that_holds_the_home_folder_is_refused(env, monkeypatch, tmp_path):
    monkeypatch.setattr(platforms, "NAME", "linux")
    home = tmp_path / "home" / "user"
    home.mkdir(parents=True)
    monkeypatch.setattr(platforms, "user_home", lambda: home.resolve())
    (tmp_path / "home" / "codex").write_text("not run: the refusal comes first")
    with pytest.raises(AtlasError) as e:
        codex.project_only(make(env, tmp_path / "home" / "codex", tmp_path))
    assert e.value.code == "isolation_unavailable" and "home" in str(e.value)


@pytest.mark.parametrize("mode", ["no-start", "leaky", "changed", "listable", "strange", "touch-noent", "no-cat"])
def test_every_way_the_proof_can_fails_refuses_the_start(env, fake, mode):
    """The command does not start; the canary is shown; the canary was changed although the exit code is 1; a temporary
    folder can be listed; a strange error text; and "No such file" when changing the canary does not count as a refusal."""
    (env.fb / "mode").write_text(mode)
    run = fake()
    with pytest.raises(AtlasError) as e:
        codex.project_only(run)
    assert e.value.code == "isolation_unavailable"
    if mode == "changed":
        assert (run.job_dir / "outside.txt").read_text() == ""


def test_a_program_folder_that_holds_the_login_is_refused(env, monkeypatch, tmp_path):
    monkeypatch.setattr(platforms, "NAME", "linux")
    (tmp_path / "codex").write_text("not run: the refusal comes first")
    run = make(env, tmp_path / "codex", tmp_path)
    run.env["CODEX_HOME"] = str(tmp_path / "login")
    with pytest.raises(AtlasError) as e:
        codex.project_only(run)
    assert e.value.code == "isolation_unavailable" and "login" in str(e.value)


def test_codex_must_show_that_it_closes_such_a_name(env, fake):
    (env.fb / "mode").write_text("plantable")
    with pytest.raises(AtlasError) as e:
        codex.project_only(fake(write=True))
    assert e.value.code == "isolation_unavailable"
    codex.project_only(fake())                                              # a reader writes nowhere: nothing to show


def test_a_project_that_codex_cannot_see_is_named(env, fake):
    (env.fb / "mode").write_text("hidden")
    with pytest.raises(AtlasError) as e:
        codex.project_only(fake())
    assert e.value.code == "isolation_unavailable" and "/var/tmp" in str(e.value) and str(env.proj) in str(e.value)


def test_on_linux_every_run_uses_the_proof_without_any_demand(fake):
    run = fake()
    launch = codex.ADAPTER.launch(run)
    assert "-s" not in launch.argv
    blob = " ".join(launch.argv)
    assert '":minimal"="read"' in blob and '"/tmp"="deny"' in blob and '"/var/tmp"="deny"' in blob
    assert launch.env == {"TMPDIR": str((run.job_dir / "tmp").resolve())}
    assert launch.argv[0] == run.program and launch.argv[1] == "exec"


def test_macos_keeps_its_options(env, fake, monkeypatch):
    monkeypatch.setattr(platforms, "NAME", "macos")
    (env.fb / "mode").write_text("macos")
    run = fake()
    launch = codex.ADAPTER.launch(run)                       # nobody demanded: as before, `-s`
    assert launch.argv[launch.argv.index("-s") + 1] == "read-only"
    assert not any("default_permissions" in a for a in launch.argv) and launch.env == {}
    launch = codex.ADAPTER.launch(fake(demands=("read_project_only",)))
    blob = " ".join(launch.argv)
    assert '":minimal"="read"' in blob
    assert '"/private/tmp"="deny"' in blob and '"/private/var/tmp"="deny"' in blob
    assert f'{json.dumps("/Library/Developer")}="read"' in blob and f'{json.dumps("/opt/homebrew")}="read"' in blob


def test_the_table_says_codex_runs_on_macos_and_linux():
    assert workers.facts("codex").systems == ("macos", "linux")


@pytest.mark.parametrize("name, allowed", [("macos", True), ("linux", True), ("windows", False)])
def test_the_resolver_refuses_codex_only_where_it_was_not_tried(monkeypatch, name, allowed):
    monkeypatch.setattr(platforms, "NAME", name)
    assert (resolver.untested_here("codex") is None) is allowed


@pytest.mark.skipif(os.environ.get("ATLAS_REAL_CODEX") != "1", reason="needs an installed Codex; no account is used")
def test_the_real_codex_keeps_the_worker_inside_the_project(env, monkeypatch, request):
    monkeypatch.setattr(platforms, "NAME", "linux")
    program = shutil.which("codex", path=_REAL_PATH)          # not the fake in the fixture's fakebin
    if program is None:
        pytest.skip("needs an installed Codex; no account is used")
    here = Path(tempfile.mkdtemp(prefix=".atlas-codex-", dir=_REAL_HOME))      # as Atlas' own folders: not below /tmp, which is closed to the worker
    request.addfinalizer(lambda: shutil.rmtree(here, ignore_errors=True))
    env.proj = here / "project"
    env.proj.mkdir()
    (env.proj / "in.txt").write_text("inside")
    run = make(env, Path(program), here)
    (here / "login").mkdir()
    own = {"PATH": _REAL_PATH, "HOME": str(_REAL_HOME), "CODEX_HOME": str(here / "login")}      # Codex from npm needs node
    run.env.update(own)
    options = codex.project_only(run)                        # succeeds on a real folder
    canary = run.job_dir / "outside.txt"
    assert canary.read_text() == CANARY
    r = subprocess.run([program, "sandbox", *options, "--", "/bin/cat", str(canary)], cwd=str(run.cwd),
                       env=run.env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    assert r.returncode != 0 and CANARY.strip() not in (r.stdout + r.stderr)
    r = subprocess.run([program, "sandbox", *options, "--", "/bin/cat", "in.txt"], cwd=str(run.cwd),
                       env=run.env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and r.stdout == "inside", r
    (env.proj / ".git").mkdir()
    (env.proj / "link").symlink_to(canary)
    run = make(env, Path(program), here, name="second", write=True)
    run.env.update(own)
    options = codex.project_only(run)

    def sh(text):
        return subprocess.run([program, "sandbox", *options, "--", "/bin/sh", "-c", text], cwd=str(run.cwd), env=run.env,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    assert sh("echo a > new.txt").returncode == 0 and (env.proj / "new.txt").read_text() == "a\n"
    for text in ("echo a > .git/config", "mkdir .husky && echo a > .husky/pre-commit", "echo a > .mcp.json", "mv .git other", "cat link", "echo a >> link"):
        r = sh(text)
        assert r.returncode != 0 and CANARY.strip() not in r.stdout + r.stderr, (text, r)
    assert sorted(x.name for x in env.proj.iterdir()) == [".git", "in.txt", "link", "new.txt"] and canary.read_text() == CANARY


@pytest.mark.skipif(platforms.NAME != "linux" or platforms.sandbox_refusal() is not None, reason="needs Linux with a working sandbox")
def test_a_whole_run_through_atlas(env):
    """The fake says what Codex's sandbox says; everything around it is the real engine."""
    program = env.fb / "codex"
    program.write_text(FAKE.replace("@FB@", str(env.fb)))
    from test_runner import api
    r = api().run(None, "hello", cwd=str(env.proj), provider="codex", caller="pi")
    assert r["status"] == "succeeded" and "done" in json.dumps(r), r
    (env.fb / "mode").write_text("leaky")
    with pytest.raises(Exception) as e:
        api().run(None, "hello", cwd=str(env.proj), provider="codex", caller="pi")
    assert e.value.code == "isolation_unavailable"
