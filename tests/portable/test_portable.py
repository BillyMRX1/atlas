"""What must work on macOS, Linux and Windows, checked from outside: the installed `atlas` and `atlas-mcp` programs, run
as separate processes in throwaway folders. Needs only pytest and Atlas. It starts no model, uses no account and changes no
setting of the person running it. The verification kits (manual/) and CI run exactly this file."""
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from atlas_core import contribution, coordination, fsutil, paths as atlas_paths, platforms

WINDOWS = sys.platform == "win32"
NAMES = ["plain", "with space", "日本語 フォルダ", "Proyek Ñandú é"]


class Atlas:
    def __init__(self, base: Path, name: str = "home dir ä日本"):
        self.base, self.home, self.user = base, base / name, base / "user"
        self.user.mkdir(parents=True, exist_ok=True)
        self.env = {**{k: v for k, v in os.environ.items() if not k.startswith("ATLAS_")}, "ATLAS_HOME": str(self.home),
                    "ATLAS_TARGET_HOME": str(self.user), "ATLAS_COORDINATION_DIR": str(base / "coordination"), "PYTHONDONTWRITEBYTECODE": "1"}

    def argv(self, *args):
        return [sys.executable, "-P", "-c", "from atlas_core.entry import cli; cli()", *args]

    def __call__(self, *args, ok=True, stdin=None, js=False):
        r = subprocess.run(self.argv(*(["--json"] if js else []), *map(str, args)), env=self.env, cwd=self.base, input=stdin, capture_output=True,
                           text=True, encoding="utf-8", timeout=120)
        assert "Traceback" not in r.stderr, r.stderr[-2000:]
        assert (r.returncode == 0) is ok, f"{args}: exit {r.returncode}\n{r.stdout[-1500:]}\n{r.stderr[-1500:]}"
        return json.loads(r.stdout) if js else r.stdout + r.stderr


    def project(self, pid: str, folder: Path):
        """Registering a folder needs a person at a terminal, so a throwaway home gets it in its settings file."""
        folder.mkdir(parents=True, exist_ok=True)
        (self.home / "config" / "projects.yaml").write_text(json.dumps({"schema_version": 1, "projects": [{"id": pid, "path": str(folder), "access": "read_only"}]}), encoding="utf-8")


@pytest.fixture
def atlas(tmp_path):
    a = Atlas(tmp_path)
    a("init")
    return a


# ------------------------------------------------------------------ the program

def test_programs_are_installed_next_to_python():
    for name in ("atlas", "atlas-mcp"):
        program = Path(sys.executable).parent / (name + (".exe" if WINDOWS else ""))
        r = subprocess.run([program, "--help"], capture_output=True, text=True, encoding="utf-8", timeout=60)
        assert r.returncode == 0 and "usage" in r.stdout


@pytest.mark.parametrize("name", NAMES)
def test_a_home_may_have_any_name(tmp_path, name):
    a = Atlas(tmp_path, name)
    a("init")
    assert a.home.name in a("status")
    assert "already" in a("init", ok=False)


def test_output_to_a_file_or_program_is_utf8_whatever_the_system_prefers(atlas):
    env = {**atlas.env, "PYTHONIOENCODING": "cp1252", "PYTHONUTF8": "0"}         # what a Windows program gets by default
    folder = atlas.base / "日本 ä"
    folder.mkdir()
    (atlas.home / "config" / "projects.yaml").write_text(json.dumps({"schema_version": 1, "projects": [{"id": "demo", "path": str(folder), "access": "read_only"}]}), encoding="utf-8")
    for args in (["projects", "list"], ["--json", "projects", "list"]):
        r = subprocess.run(atlas.argv(*args), env=env, cwd=atlas.base, capture_output=True, timeout=60)
        assert r.returncode == 0 and "demo" in r.stdout.decode("utf-8"), r.stderr[-600:]
    r = subprocess.run(atlas.argv("status"), env={**env, "ATLAS_HOME": str(folder)}, cwd=atlas.base, capture_output=True, timeout=60)
    assert "日本 ä" in (r.stdout + r.stderr).decode("utf-8"), r


def test_which_project_paths_are_complete():
    from atlas_core import config
    good, bad = ["~", "~/x"], ["", "x", "./x", "../x", "~x"]
    good, bad = (good + [r"C:\x", "C:/x", r"\\srv\share\x", r"~\x"], bad + [r"\x", "C:x", "/x"]) if WINDOWS else (good + ["/x"], bad + [r"C:\x"])
    assert ([p for p in good if not config.project_path_ok(p)], [p for p in bad if config.project_path_ok(p)]) == ([], [])


def test_doctor_tells_this_system_and_an_honest_sandbox_state(atlas):
    rows = {r["check"]: r for r in atlas("doctor", "--system", js=True)}
    assert platforms.NAME in rows["platform"]["detail"]
    state = platforms.sandbox()["state"]
    tried = (platforms.VERIFIED, platforms.UNVERIFIED, platforms.MISCONFIGURED, platforms.UNAVAILABLE)          # as the trial turned out here
    assert state in {"macos": (platforms.VERIFIED,), "linux": tried, "windows": tried}.get(platforms.NAME, (platforms.UNSUPPORTED,))
    assert (rows["sandbox"]["state"] == "ok") is (state == platforms.VERIFIED)
    assert rows["code_mode_runtime"]["state"] == "ok", rows["code_mode_runtime"]


def test_agents_can_be_added_loaded_and_changes_are_noticed(atlas):
    atlas("starter", "add", "code-reviewer", "--yes")
    assert "review" in atlas("agents", "load", "code-reviewer").lower()
    role = atlas.home / "agents" / "code-reviewer" / "AGENT.md"
    role.write_bytes(role.read_bytes().replace(b"\n", b"\r\n"))
    row = next(a for a in atlas("agents", "list", js=True) if a["slug"] == "code-reviewer")
    assert row["status"] == "modified" and not row["invokable"] and "line endings" in row["reason"]
    role.write_bytes(role.read_bytes().replace(b"\r\n", b"\n") + b"More.\n")
    row = next(a for a in atlas("agents", "list", js=True) if a["slug"] == "code-reviewer")
    assert row["status"] == "modified" and "line endings" not in row["reason"]


def test_skills_can_be_imported(atlas):
    d = atlas.base / "skill é" / "tidy-notes"
    d.mkdir(parents=True)
    (d / "SKILL.md").write_bytes("---\nname: tidy-notes\ndescription: Use when notes need tidying, in 日本語 too.\n---\n\n# Tidy\n".encode())
    atlas("skills", "import", d, "--yes")
    assert "tidy-notes" in atlas("skills", "list")


@pytest.mark.parametrize("name", NAMES)
def test_projects_and_handoffs(atlas, name):
    project = atlas.base / "projects" / name
    project.mkdir(parents=True)
    said = atlas("projects", "set", "demo", "--path", project, "--access", "read_only", "--reason", "portable test", "--yes", ok=False)
    assert "approval_required" in said                          # --yes never stands in for the owner
    atlas.project("demo", project)
    assert "demo" in atlas("projects", "list")
    done = subprocess.run(atlas.argv("handoff", "show"), env=atlas.env, cwd=project, capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert "Traceback" not in done.stderr and not list(project.iterdir())


def test_a_worker_is_never_started_without_a_sandbox(atlas):
    (atlas.home / "config" / "providers.yaml").write_text(
        "schema_version: 1\nproviders:\n  pi-local:\n    delegation_authorized: true\n    endpoint: http://127.0.0.1:9/v1\n"
        "    model_allowlist: [m]\n    default_model: m\n    models: [{id: m, status: verified}]\n", encoding="utf-8")
    # even the loosest policy an owner could approve must not make up for a missing sandbox
    atlas("starter", "add", "code-reviewer", "--yes")
    project = atlas.base / "p"
    atlas.project("p", project)
    said = atlas("run", "code-reviewer", "--task", "say hi", "--provider", "pi-local", "--model", "m", "--cwd", project, ok=False)
    if platforms.sandbox()["state"] != platforms.VERIFIED:
        assert "isolation_unavailable" in said and "so Atlas does not start workers" in said
    assert not [j for j in atlas("jobs", js=True) if j.get("status") in ("running", "succeeded")]


def test_a_schedule_definition_is_understood(atlas):
    assert ZoneInfo("Asia/Tokyo").key == "Asia/Tokyo"           # Windows has no time zone files of its own
    assert "not running" in atlas("scheduler", "status")


def test_the_scheduler_runs_in_the_foreground_and_stops_when_asked(atlas):
    p = subprocess.Popen(atlas.argv("scheduler", "start"), env=atlas.env, cwd=atlas.base, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        until = time.monotonic() + 40
        while "running (pid" not in (seen := atlas("scheduler", "status")) or "pid None" in seen:
            assert p.poll() is None and time.monotonic() < until, seen
            time.sleep(0.3)
        second = subprocess.run(atlas.argv("scheduler", "start"), env=atlas.env, cwd=atlas.base, capture_output=True, text=True, encoding="utf-8", timeout=60)
        assert "already running" in second.stderr
        atlas("scheduler", "stop")
        assert p.wait(60) == 0
        assert "not running" in atlas("scheduler", "status")
    finally:
        if p.poll() is None:
            p.kill()
        p.stderr.close()


def test_the_web_page_opens_for_its_owner_only(atlas):
    """`atlas gui` wants a terminal; the server behind it is started here without one."""
    import http.cookiejar
    import re
    import urllib.error
    import urllib.request
    p = subprocess.Popen([sys.executable, "-P", "-u", "-c", "from atlas_core import gui_server; gui_server.serve(port=None, open_browser=False)"], env=atlas.env, cwd=atlas.base,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8")
    try:
        watch = threading.Timer(60, p.kill); watch.start()
        seen, url = "", None
        while url is None and (line := p.stdout.readline()):
            seen += line
            url = (m := re.search(r"http://127\.0\.0\.1:\d+/login\?token=\S+", line)) and m[0]
        assert url, seen
        base = url.split("/login")[0]
        with pytest.raises(urllib.error.HTTPError) as stranger:
            urllib.request.urlopen(base + "/api/status", timeout=20)
        assert stranger.value.code in (401, 403)
        owner = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        assert "Atlas" in owner.open(url, timeout=20).read().decode("utf-8")
        assert owner.open(base + "/api/status", timeout=20).status == 200
    finally:
        watch.cancel(); p.kill(); p.wait(20); p.stdout.close()


def test_a_review_of_a_diff_names_files_in_any_language(atlas):
    repo = atlas.base / "repo 日本"
    repo.mkdir()
    git = lambda *a: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-C", str(repo), *a], check=True, capture_output=True)
    git("init", "-q")
    (repo / "メモ ä.py").write_text("x = 1\n", encoding="utf-8")
    git("add", "-A"); git("commit", "-qm", "one")
    (repo / "メモ ä.py").write_text("x = 2\n", encoding="utf-8")
    assert [f["path"] for f in atlas("review", repo, js=True)["files"]] == ["メモ ä.py"]


def test_the_mcp_server_answers_over_stdio(atlas):
    atlas("starter", "add", "code-reviewer", "--yes")
    messages = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"}, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}]
    p = subprocess.Popen([sys.executable, "-P", "-c", "from atlas_core.entry import mcp; mcp()", "--caller", "generic-shell", "--mode", "direct"], env=atlas.env,
                         cwd=atlas.base, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    got, found = [], threading.Event()

    def read():
        for line in p.stdout:
            got.append(line)
            if json.loads(line).get("id") == 2:
                found.set()
    threading.Thread(target=read, daemon=True).start()
    try:
        for m in messages:
            p.stdin.write(json.dumps(m).encode() + b"\n")
            p.stdin.flush()
        assert found.wait(60), got
        assert json.loads(got[-1])["result"]["tools"]
        # one message on each line and nothing else. The MCP library ends lines with \r\n on Windows; to JSON that is a space
        assert all(line.count(b"\r") == line.endswith(b"\r\n") and "jsonrpc" in json.loads(line) for line in got)
        p.stdin.close()
        p.wait(30)                                              # it ends with its client
    finally:
        if p.poll() is None:
            p.kill()


def test_the_ledger_keeps_every_event_of_several_programs(atlas):
    def record(i):
        atlas("contribution", "record", "p", "-", stdin=json.dumps({"event_type": "attempt_recorded", "task_id": f"t{i}", "attempt_id": f"a{i}", "local": True, "process_status": "succeeded"}))
    threads = [threading.Thread(target=record, args=(i,)) for i in range(6)]
    [t.start() for t in threads]; [t.join() for t in threads]
    assert atlas("contribution", "summary", "p", js=True)["execution"]["processes_succeeded"] == 6


# ------------------------------------------------------------------ the parts under it

HOLD = "import sys, time\nfrom atlas_core import platforms\nf = open(sys.argv[1], 'a+')\nplatforms.lock(f, shared=len(sys.argv) > 2)\nprint('held', flush=True)\ntime.sleep(60)\n"


def _holder(file, *more):
    p = subprocess.Popen([sys.executable, "-P", "-c", HOLD, str(file), *more], stdout=subprocess.PIPE, text=True)
    assert p.stdout.readline().strip() == "held"
    return p


def test_a_lock_keeps_other_processes_out_and_ends_with_its_holder(tmp_path):
    f = tmp_path / "ロック.lock"
    f.write_text("readable\n")
    p = _holder(f)
    with open(f, "a+") as fh:
        with pytest.raises(OSError):
            platforms.lock(fh, blocking=False)
        assert f.read_text() == "readable\n"                    # a held lock does not stop others from reading
        assert platforms.alive(p.pid) and platforms.started(p.pid)
        p.kill(); p.wait()
        until = time.monotonic() + 10
        while True:
            try:
                platforms.lock(fh, blocking=False)
                break
            except OSError:
                assert time.monotonic() < until
                time.sleep(0.05)
        platforms.unlock(fh)
    p.stdout.close()
    assert not platforms.alive(p.pid)


def test_shared_locks_go_together_and_keep_writers_out(tmp_path):
    f = tmp_path / "x"
    p = _holder(f, "shared")
    try:
        with open(f, "a+") as fh:
            platforms.lock(fh, shared=True, blocking=False)
            platforms.unlock(fh)
            with pytest.raises(OSError):
                platforms.lock(fh, blocking=False)
    finally:
        p.kill(); p.wait(); p.stdout.close()


def test_one_writer_per_project_and_none_inside_it(tmp_path, monkeypatch):
    monkeypatch.setenv("ATLAS_COORDINATION_DIR", str(tmp_path / "c"))
    (tmp_path / "p" / "inner").mkdir(parents=True)
    held = coordination.lock_project(tmp_path / "p")
    assert held and coordination.lock_project(tmp_path / "p") is None and coordination.lock_project(tmp_path / "p" / "inner") is None
    coordination.unlock_project(held)
    again = coordination.lock_project(tmp_path / "p" / "inner")
    assert again
    coordination.unlock_project(again)


def test_files_are_replaced_whole(tmp_path):
    f = tmp_path / "設定.json"
    for i in range(20):
        fsutil.write_json(f, {"n": i, "text": "é日本\n"})
    assert fsutil.read_json(f) == {"n": 19, "text": "é日本\n"} and b"\r" not in f.read_bytes()
    assert [p.name for p in tmp_path.iterdir()] == ["設定.json"]


def _link(at, to):
    try:
        platforms.make_link(at, str(to))
    except OSError as e:
        pytest.skip(f"this account may not create links: {e}")


def test_a_link_out_of_a_folder_is_refused(tmp_path):
    (tmp_path / "in").mkdir(); (tmp_path / "out").mkdir()
    (tmp_path / "out" / "secret").write_text("x")
    _link(tmp_path / "in" / "way", tmp_path / "out")            # a junction on Windows
    assert platforms.is_link(tmp_path / "in" / "way") and Path(platforms.read_link(tmp_path / "in" / "way")) == tmp_path / "out"
    with pytest.raises(atlas_paths.PathError):
        atlas_paths.safe_join(tmp_path / "in", "way/secret")
    for bad in ("../out/secret", str(tmp_path / "out"), "", *(["C:\\x", "\\x", "..\\out", "c:x"] if WINDOWS else [])):
        with pytest.raises(atlas_paths.PathError):
            atlas_paths.safe_join(tmp_path / "in", bad)


def test_a_linked_ledger_is_refused(tmp_path):
    (tmp_path / "elsewhere").mkdir()
    _link(tmp_path / "contribution", tmp_path / "elsewhere")
    with pytest.raises(contribution.ContributionError):
        contribution.append_event(tmp_path, "p", {"event_type": "attempt_recorded", "task_id": "t"})


def test_letter_case_does_not_hide_a_folder(tmp_path):
    (tmp_path / "Private").mkdir()
    if not (tmp_path / "private").exists():
        pytest.skip("this file system tells upper from lower case")
    assert atlas_paths.canonical(tmp_path / "PRIVATE" / "x").parent.name == "Private"


def test_a_folder_digest_is_the_same_on_every_system(tmp_path):
    for name, text in (("AGENT.md", "one\n"), ("a.md", "two\n"), ("B/ä.md", "three\n")):
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_bytes(text.encode())
    assert fsutil.sha256_tree(tmp_path) == "75e2ff736b12f1bed7b1923fa29d7d7c4def5a774aba9136b18adf31403bbe9a"


def test_a_very_long_path(tmp_path):
    d = tmp_path
    for _ in range(12):
        d = d / ("long-folder-name-" + "x" * 12)
    try:
        d.mkdir(parents=True)
        fsutil.write_json(d / "file.json", {"a": 1})
    except OSError as e:
        pytest.skip(f"long paths are switched off on this computer: {e}")
    assert fsutil.read_json(d / "file.json") == {"a": 1}


def test_network_paths_are_recognised():
    assert [platforms.is_network_path(p) for p in (r"\\srv\share", "//srv/share", r"\\?\UNC\srv\s", r"\\?\C:\x", r"C:\x", "/home/x")] == [True, True, True, False, False, False]


@pytest.mark.skipif(WINDOWS, reason="mode bits are a Unix matter")
def test_the_home_is_private(atlas):
    assert (atlas.home.stat().st_mode & 0o077, (atlas.home / "state").stat().st_mode & 0o077) == (0, 0)
    assert platforms.private_home(atlas.home)["state"] == platforms.VERIFIED
    atlas.home.chmod(0o755)
    assert platforms.private_home(atlas.home)["state"] == platforms.MISCONFIGURED


def test_the_content_of_a_file_is_only_trusted_if_the_system_names_it(tmp_path):
    """What a worker left behind is read by the file that is really open; a system that cannot tell must not answer `nothing there`."""
    from atlas_core import verify_loop
    inside, outside = tmp_path / "project", tmp_path / "secret.txt"
    inside.mkdir()
    (inside / "a.txt").write_text("a", encoding="utf-8")
    outside.write_text("s", encoding="utf-8")
    if WINDOWS:                 # a file link needs rights there, a folder link does not
        away = tmp_path / "away"
        away.mkdir()
        outside.rename(away / "secret.txt")
        platforms.make_link(inside / "link", str(away))
        try:
            assert (inside / "link" / "secret.txt").is_file()
        except OSError as e:    # Windows itself follows no such link in a session over SSH: then there is nothing to read, and nothing may break
            assert e.winerror == 448, e
        assert verify_loop.snapshot(str(inside), ["*.txt", "link/*.txt"]) == {"a.txt": "a"}
        return
    (inside / "link.txt").symlink_to(outside)
    assert verify_loop.snapshot(str(inside), ["*.txt"]) == {"a.txt": "a"}
