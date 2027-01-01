"""tests/test_windows_worker.py — the Windows worker (script_of, boxed, Pi.launch on AppContainer) judged by its contract.

The first part runs on every system with folders in tmp_path and the sandbox answer patched; the real runs need Windows.
"""
import json
import os
import signal
import shutil
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from atlas_core import api, config, owned, paths, platforms, vsandbox, winfence
from atlas_core.errors import AtlasError
from atlas_core.workers import contract, pi
from test_runner import env, make_agent, pin, wait_status  # noqa: F401

PI_CMD = '@ECHO off\r\nSETLOCAL\r\n"%dp0%\\node.exe" "%dp0%\\node_modules\\@x\\pi\\dist\\cli.js" %*\r\n'
PI_CMD_TILDE = PI_CMD.replace("%dp0%", "%~dp0%")
WIN = pytest.mark.skipif(sys.platform != "win32" or platforms.sandbox_refusal() is not None,
                         reason="needs Windows with a working sandbox")
KEY = "plainlocalkeyvalue4242"


def sleep_js(ms):
    return f"const _t=Date.now();while(Date.now()-_t<{ms});"


CHILD = "setInterval(()=>{require('fs').appendFileSync('late','x')},100)"
STAY = ("const cp=require('child_process');cp.spawn(process.execPath,['-e'," + json.dumps(CHILD) + "],"
        "{detached:true,stdio:'ignore'}).unref();")

CLI_JS = r"""
let buf = "";
process.stdin.setEncoding("utf8");
process.stdin.on("data", (c) => { buf += c; });
process.stdin.on("end", async () => {
  const out = { t: "", write(s) { this.t += String(s); }, log(s) { this.t += String(s) + "\n"; } };
  try {
    const code = buf.split("CODE:")[1] || "";
    const r = new Function("require", "process", "out", code)(require, process, out);
    if (r && typeof r.then === "function") await r;
  } catch (e) { out.write(e && e.stack ? e.stack : e); }
  const say = (o) => process.stdout.write(JSON.stringify(o) + "\n");
  say({ type: "session", version: 3, id: "s" });
  say({ type: "message_end", message: { role: "assistant", model: "example-local", stopReason: "stop",
        content: [{ type: "text", text: out.t || "nothing" }] } });
  say({ type: "agent_end", messages: [], willRetry: false });
});
"""


def command_lines() -> str:
    """The command line of every process this user may ask, from Windows itself: its management service answers no ordinary user over SSH."""
    import ctypes
    from ctypes import wintypes as W
    k, n = ctypes.WinDLL("kernel32", use_last_error=True), ctypes.WinDLL("ntdll")
    k.OpenProcess.restype, k.CloseHandle.argtypes = W.HANDLE, [W.HANDLE]
    n.NtQueryInformationProcess.argtypes = [W.HANDLE, ctypes.c_int, ctypes.c_void_p, W.ULONG, ctypes.c_void_p]
    pids, got, found = (W.DWORD * 8192)(), W.DWORD(), []
    assert k.K32EnumProcesses(pids, ctypes.sizeof(pids), ctypes.byref(got))
    for pid in pids[:got.value // 4]:
        h = k.OpenProcess(0x1000, False, pid)              # limited information, no more
        if not h:
            continue
        b = ctypes.create_string_buffer(70000)
        if n.NtQueryInformationProcess(h, 60, b, len(b), None) == 0:
            size, at = int.from_bytes(b.raw[:2], "little"), int.from_bytes(b.raw[8:16], "little")
            found.append(ctypes.string_at(at, size).decode("utf-16-le", "replace"))
        k.CloseHandle(h)
    return "\n".join(found)


# ------------------------------------------------------------------ script_of, on every system

def test_script_of_reads_the_npm_shim(tmp_path):
    (tmp_path / "node_modules" / "@x" / "pi" / "dist").mkdir(parents=True)
    (tmp_path / "pi.cmd").write_text(PI_CMD)
    (tmp_path / "node.exe").write_bytes(b"MZ")
    assert pi.script_of(tmp_path / "pi.cmd") == [tmp_path / "node.exe", tmp_path / "node_modules/@x/pi/dist/cli.js"]


def test_script_of_reads_the_tilde_spelling(tmp_path):
    (tmp_path / "node_modules" / "@x" / "pi" / "dist").mkdir(parents=True)
    (tmp_path / "pi.cmd").write_text(PI_CMD_TILDE)
    (tmp_path / "node.exe").write_bytes(b"MZ")
    assert pi.script_of(tmp_path / "pi.cmd") == [tmp_path / "node.exe", tmp_path / "node_modules/@x/pi/dist/cli.js"]


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
@pytest.mark.parametrize("code", ["EPERM", "EIO"])
def test_a_name_that_windows_does_not_show_stays_as_it_is(tmp_path, code):
    """Only the refusal of the container is passed over; a missing file and any other error stay errors."""
    deny = ("const no = () => { throw Object.assign(new Error('no'), {code: '" + code + "'}); };"
            "require('fs').realpathSync = no; require('fs').promises.realpath = async () => no();")
    (tmp_path / "first.cjs").write_text(deny + vsandbox.NODE_FIRST.replace("'use strict';", ""))
    (tmp_path / "ask.mjs").write_text(
        "import {realpath} from 'node:fs/promises'; import {realpathSync, realpath as old} from 'node:fs';"
        "const out = []; for (const f of [() => realpath('.'), async () => realpathSync('.'), async () => realpathSync.native('.'),"
        " () => new Promise((y, n) => old('.', (e, r) => e ? n(e) : y(r))), () => realpath('./nope')])"
        " { try { out.push(await f() === process.cwd()); } catch (e) { out.push(e.code); } } console.log(JSON.stringify(out));")
    r = subprocess.run(["node", "--preserve-symlinks", "--preserve-symlinks-main", "--require", str(tmp_path / "first.cjs"), str(tmp_path / "ask.mjs")],
                       capture_output=True, text=True, cwd=tmp_path)
    assert json.loads(r.stdout) == ([True] * 4 + ["ENOENT"] if code == "EPERM" else [code] * 5), r.stderr


def test_a_worker_is_offered_only_the_search_that_works():
    """Without rg or fd, Pi's grep or find would fail in the middle of the work."""
    def tools(**kw):
        a = pi.options("pi", model="m", fs="project", **kw)
        return a[a.index("--tools") + 1].split(",")
    assert tools(write=False) == ["read", "grep", "find", "ls"] and tools(write=True) == ["read", "grep", "find", "ls", "edit", "write"]
    assert tools(write=False, search=()) == ["read", "ls"] and tools(write=True, search=()) == ["read", "ls", "edit", "write"]


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
def test_node_starts_programs_with_any_output_and_only_fork_is_refused(tmp_path):
    (tmp_path / "first.cjs").write_text(vsandbox.NODE_FIRST)
    (tmp_path / "ask.mjs").write_text(
        "import {spawn, spawnSync, execFileSync, execSync, execFile, fork} from 'node:child_process';"
        "const me = process.execPath, a = ['-e', 'process.exit(3)'], out = [spawnSync(me, a).status, spawnSync(me, a, {stdio: 'inherit'}).status,"
        " spawnSync(me, a, {stdio: ['ignore', 'pipe', 'inherit']}).status];"
        "for (const f of [() => execFileSync(me, a), () => execSync('exit 3')]) { try { f(); out.push('ran'); } catch (e) { out.push(e.status); } }"
        "for (const f of [() => fork('x.js'), () => spawn(me, a, {stdio: ['ignore', 'pipe', 'pipe', 'ipc']})]) { try { f(); out.push('ran'); } catch (e) { out.push(e.code); } }"
        "execFile(me, a, (e) => { out.push(e.code); spawn(me, a, {stdio: 'ignore'}).on('exit', (c) => console.log(JSON.stringify([...out, c]))); });")
    r = subprocess.run(["node", "--require", str(tmp_path / "first.cjs"), str(tmp_path / "ask.mjs")], capture_output=True, text=True, timeout=30)
    assert json.loads(r.stdout) == [3, 3, 3, 3, 3, "EACCES", "EACCES", 3, 3], r.stderr


def test_script_of_a_plain_program_is_itself(tmp_path):
    program = tmp_path / "pi.exe"
    program.write_bytes(b"MZ")
    assert pi.script_of(program) == [program]


def test_script_of_without_node_is_a_refusal(tmp_path, monkeypatch):
    (tmp_path / "node_modules" / "@x" / "pi" / "dist").mkdir(parents=True)
    (tmp_path / "pi.cmd").write_text(PI_CMD)
    import shutil
    monkeypatch.setattr(shutil, "which", lambda *a, **k: None)
    with pytest.raises(AtlasError) as e:
        pi.script_of(tmp_path / "pi.cmd")
    assert e.value.code == "provider_unavailable"
    found = tmp_path / "elsewhere" / "node"
    monkeypatch.setattr(shutil, "which", lambda *a, **k: str(found))
    assert pi.script_of(tmp_path / "pi.cmd") == [found, tmp_path / "node_modules/@x/pi/dist/cli.js"]


def test_script_of_a_shim_that_names_no_script_is_a_refusal(tmp_path):
    (tmp_path / "pi.cmd").write_text("@ECHO off\r\nnode other.js %*\r\n")
    (tmp_path / "node.exe").write_bytes(b"MZ")
    with pytest.raises(AtlasError) as e:
        pi.script_of(tmp_path / "pi.cmd")
    assert e.value.code == "provider_unavailable"


# ------------------------------------------------------------------ boxed and Pi.launch, on every system

@pytest.fixture
def win(tmp_path, env, monkeypatch):
    monkeypatch.setattr(platforms, "sandbox",
                        lambda: {"state": platforms.VERIFIED, "mechanism": "AppContainer", "detail": ""})
    npm = paths.canonical(tmp_path / "npm")
    (npm / "node_modules" / "@x" / "pi" / "dist").mkdir(parents=True)
    (npm / "node_modules" / "@x" / "pi" / "dist" / "cli.js").write_text("// stand-in\n")
    (npm / "pi.cmd").write_text(PI_CMD)
    (npm / "node.exe").write_bytes(b"MZ")
    pyroot = paths.canonical(tmp_path / "pyroot")
    (pyroot / "Lib").mkdir(parents=True)
    (pyroot / "python.exe").write_bytes(b"MZ")
    (pyroot / "Lib" / "os.py").write_text("import os\n")
    monkeypatch.setattr(sys, "base_prefix", str(pyroot))
    prov = config.providers(env.paths)["pi-local"]
    ns = SimpleNamespace(proj=paths.canonical(env.proj), count=0, last=None)

    def launch(write, task):
        ns.count += 1
        job = paths.canonical(tmp_path / f"job{ns.count}")
        job.mkdir()
        (job / "work").mkdir()
        (job / "tmp").mkdir()
        ns.last = job
        return pi.ADAPTER.launch(contract.Run(
            program=str(npm / "pi.cmd"), model="example-local", task=task, instructions="",
            write=write, filesystem="workspace_write" if write else "read_only",
            cwd=ns.proj, job_dir=job, paths=env.paths, provider=prov, env={"PATH": str(npm)},
            mark="atlas.run." + "ab" * 16))

    ns.launch = launch
    return ns


def test_boxed_a_writer_gets_a_manifest_and_a_reader_none(win):
    lw = win.launch(True, "write task")
    assert lw.stage == win.last / "stage.json" and lw.stage.is_file()
    assert (win.last / "stage" / "project").is_dir()
    lr = win.launch(False, "read task")
    assert lr.stage is None                                        # nothing is brought into the project
    assert (win.last / "stage" / "project").is_dir()               # it reads a copy


def test_boxed_the_prompt_names_the_copy_not_the_project(win):
    l = win.launch(False, f"read {win.proj}/a.txt")
    assert str(win.proj) not in l.prompt
    assert str(win.last / "stage" / "project") in l.prompt


def test_boxed_models_json_holds_the_inside_port(win):
    win.launch(True, "x")
    spec = json.loads((win.last / "box.json").read_text())
    models = json.loads((win.last / "agent" / "models.json").read_text())
    port = urlsplit(models["providers"]["atlas-local"]["baseUrl"]).port
    assert isinstance(spec["inside_port"], int) and port == spec["inside_port"]


def test_boxed_the_launch_carries_no_prompt_and_starts_at_the_box(win):
    l = win.launch(True, "the prompt text never travels in argv")
    assert l.stdin is True and l.cwd == win.last
    assert l.argv[-1] == "--" and "the prompt text never travels in argv" not in " ".join(l.argv)
    assert any(a.endswith("cli.js") for a in l.argv) and any("box" in a for a in l.argv)


def test_boxed_a_refusal_leaves_no_stage(win, monkeypatch):
    def refuse(*a, **k):
        raise owned.SandboxUnavailable("no box for you")
    monkeypatch.setattr(winfence, "prepare", refuse)
    with pytest.raises(AtlasError) as e:
        win.launch(True, "x")
    assert e.value.code == "isolation_unavailable"
    assert not (win.last / "stage").exists() and not (win.last / "box").exists()


# ------------------------------------------------------------------ the runner's side of the contract

def test_env_keep_names_the_windows_variables():
    from atlas_core import runner
    base = ("PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "USER", "LOGNAME", "SHELL", "TMPDIR", "TZ")
    extra = ("SystemRoot", "ComSpec", "PATHEXT", "LOCALAPPDATA", "USERPROFILE", "TEMP", "TMP")
    assert runner.ENV_KEEP == base + (extra if platforms.WINDOWS else ())


def test_child_env_keeps_only_what_the_system_allows(env, monkeypatch):
    from atlas_core import runner
    monkeypatch.setenv("SystemRoot", "C:\\Windows")
    monkeypatch.setenv("TEMP", "C:\\Temp")
    e = runner._child_env("pi", 0, "j_0")
    assert ("SystemRoot" in e) == platforms.WINDOWS and e["ATLAS_JOB_ID"] == "j_0" and e["ATLAS_DELEGATION_DEPTH"] == "0"


# ------------------------------------------------------------------ a whole run on Windows

@pytest.fixture
def box(env, monkeypatch):
    (env.fb / "pi").unlink(missing_ok=True)
    dist = env.fb / "node_modules" / "@x" / "pi" / "dist"
    dist.mkdir(parents=True)
    (dist / "cli.js").write_text(CLI_JS)
    (env.fb / "pi.cmd").write_text(PI_CMD)
    (env.proj / "a.txt").write_text("a")
    (env.proj / ".git").mkdir()
    (env.proj / ".git/config").write_text("[core]\n")
    (env.elsewhere / "secret").write_text("OTHER")
    make_agent("reader", pin("pi-local", "example-local"))
    make_agent("writer", lambda d: (pin("pi-local", "example-local")(d), d["permissions"].update(filesystem="workspace_write")))
    env.run = lambda agent, code, **kw: api.run(agent, "CODE:" + code, cwd=str(env.proj), readonly=agent != "writer", **kw)
    return env


@WIN
def test_real_a_reader(box):
    r = box.run("reader", "const fs=require('fs');out.write(fs.readFileSync('a.txt','utf8'));"
                          "try{fs.appendFileSync('a.txt','x');out.write('WROTE')}catch(e){out.write('RO')};"
                          "try{fs.writeFileSync('fresh','n');out.write('NEW')}catch(e){out.write('NONW')};"
                          "out.write(process.cwd().includes('stage')?'COPY':'REAL')")
    assert r["status"] == "succeeded", r
    assert r["result"]["compact"].startswith("aRONONW") and r["result"]["compact"].endswith("COPY"), r


@WIN
def test_real_other_jobs_are_not_visible(box):
    first = box.run("reader", "out.write('private')")
    r = box.run("reader", "try{out.write(require('fs').readdirSync(" + json.dumps(str(box.paths.jobs)) +
                          ").join(','))}catch(e){out.write('closed')}")
    assert first["job_id"] not in r["result"]["compact"]


@WIN
def test_real_a_writer_changes_the_project_but_not_its_guarded_folders(box):
    r = box.run("writer", "const fs=require('fs');"
                          "fs.writeFileSync('a.txt','changed');fs.mkdirSync('d/e',{recursive:true});fs.writeFileSync('d/e/new','n');"
                          "try{fs.mkdirSync('.git/hooks',{recursive:true});fs.writeFileSync('.git/hooks/pre-commit','evil')}catch(e){}"
                          "try{fs.mkdirSync('d/.GIT/hooks',{recursive:true});fs.writeFileSync('d/.GIT/hooks/x','evil')}catch(e){}"
                          "fs.writeFileSync('.mcp.json','{}');out.write(fs.readFileSync('a.txt','utf8'))")
    assert r["status"] == "succeeded" and r["result"]["compact"].strip() == "changed", r
    assert (box.proj / "a.txt").read_text() == "changed" and (box.proj / "d/e/new").read_text() == "n"
    assert [p.name for p in (box.proj / ".git").iterdir()] == ["config"]
    assert sorted(p.name for p in box.proj.iterdir()) == [".git", "a.txt", "d"] and not (box.proj / "d/.GIT").exists()
    note = " ".join(json.loads((box.paths.jobs / f"{r['job_id']}.json").read_text())["notes"])
    assert "change(s)" in note and ".git/hooks/pre-commit" in note
    assert not (box.paths.jobs / r["job_id"] / "stage").exists()


@WIN
def test_real_a_change_made_meanwhile_is_never_overwritten(box):
    threading.Timer(1, lambda: (box.proj / "a.txt").write_text("mine")).start()
    r = box.run("writer", "require('fs').writeFileSync('a.txt','worker');" + sleep_js(2200) +
                "require('fs').writeFileSync('b.txt','b')")
    assert r["status"] == "failed" and r["error_category"] == "workspace_conflict" and "a.txt" in r["error"]
    assert (box.proj / "a.txt").read_text() == "mine" and (box.proj / "b.txt").read_text() == "b"
    assert (box.paths.jobs / r["job_id"] / "stage/project/a.txt").read_text() == "worker"


@WIN
def test_real_a_failed_or_stopped_worker_changes_nothing(box):
    r = box.run("writer", "require('fs').writeFileSync('a.txt','half');process.exit(3)")
    assert r["status"] == "failed" and (box.proj / "a.txt").read_text() == "a"
    r = box.run("writer", "require('fs').writeFileSync('a.txt','half');" + sleep_js(12000), timeout=4)
    assert r["status"] == "timeout" and (box.proj / "a.txt").read_text() == "a"


@WIN
def test_real_what_a_worker_leaves_behind_is_ended_first(box):
    # what it writes while the worker runs is the worker's change; what it writes afterwards never arrives
    child = ("const fs=require('fs');fs.writeFileSync('began','x');setInterval(()=>{try{process.kill(" "PARENT" ",0)}catch(e){"
             "setTimeout(()=>fs.appendFileSync('late','x'),300)}},50)")
    r = box.run("writer", "const cp=require('child_process'),fs=require('fs');cp.spawn(process.execPath,['-e'," + json.dumps(child) +
                ".replace('PARENT',process.pid)],{detached:true,stdio:'ignore'}).unref();"
                "while(!fs.existsSync('began'));out.write('done')")
    assert r["status"] == "succeeded" and (box.proj / "began").is_file() and (box.proj / "began").read_text() == "x", r          # the control: it did run
    mark = json.loads((box.paths.jobs / f"{r['job_id']}.json").read_text())["mark"]
    assert not owned.Marked(mark).pids()
    assert "late" not in [p.name for p in box.proj.iterdir()] and (box.proj / "a.txt").read_text() == "a"


@WIN
def test_real_a_killed_supervisor_takes_its_worker_along(box):
    j = box.run("writer", STAY + sleep_js(15000), wait=False)
    rec = wait_status(j["job_id"], ("running",), 60)
    full = json.loads((box.paths.jobs / f"{j['job_id']}.json").read_text())
    m = owned.Marked(full["mark"])
    end = time.monotonic() + 30
    while not m.pids() and time.monotonic() < end:
        time.sleep(0.1)
    os.kill(full["supervisor_pid"], signal.SIGTERM)       # TerminateProcess on Windows
    end = time.monotonic() + 30
    while m.pids() and time.monotonic() < end:
        time.sleep(0.1)
    assert rec and not m.pids() and "late" not in [p.name for p in box.proj.iterdir()]


@WIN
def test_real_the_key_is_not_in_any_command_line(box):
    j = box.run("reader", sleep_js(6000), wait=False)
    wait_status(j["job_id"], ("running",), 60)
    seen = command_lines()
    assert "cage" in seen and KEY not in seen
    wait_status(j["job_id"], ("succeeded",), 60)


@WIN
def test_real_cancel_of_a_run_in_the_background(box):
    j = box.run("writer", "require('fs').writeFileSync('a.txt','half');" + sleep_js(12000), wait=False)
    wait_status(j["job_id"], ("running",), 60)
    api.cancel(j["job_id"])
    assert wait_status(j["job_id"], ("cancelled",), 60)
    assert (box.proj / "a.txt").read_text() == "a"


@pytest.mark.parametrize("end", ["finish", "close"])
def test_the_program_copies_of_a_run_are_deleted_with_its_end(env, end):
    """Each run on Windows kept its own Python, Node and Pi: 136 MB and more, for ever."""
    from atlas_core import runner
    job = "j_" + "a" * 16
    (env.paths.jobs / job / "box" / "port").mkdir(parents=True)
    (env.paths.jobs / job / "box" / "port" / "python.exe").write_text("x")
    (env.paths.jobs / job / "box" / "port" / "python.exe").chmod(0o400)
    (env.paths.jobs / job / "work").mkdir()
    (env.paths.jobs / f"{job}.json").write_text(json.dumps({"job_id": job, "status": "running"}))
    if end == "close":
        runner._close_job(env.paths, job, "lost", "lost", "gone")
    else:
        runner._drop_programs(env.paths, job)
    assert sorted(p.name for p in (env.paths.jobs / job).iterdir()) == ["work"]


@pytest.mark.skipif(sys.platform == "win32" or platforms.sandbox_refusal() is not None, reason="its stand-in for Pi is a shell script, and it needs a sandbox")
def test_the_result_is_stored_before_the_copies_are_deleted(env, monkeypatch):
    """Deleting the real Pi takes seconds; nobody should wait for it, least of all after a cancel."""
    from atlas_core import runner
    order, kept, drop = [], runner._finish, runner._drop_programs
    monkeypatch.setattr(runner, "_finish", lambda *a, **k: (kept(*a, **k), order.append("stored"))[0])
    monkeypatch.setattr(runner, "_drop_programs", lambda *a: (order.append("deleted"), drop(*a))[1])
    make_agent("reader", pin("pi-local", "example-local"))
    assert api.run("reader", "hello", cwd=str(env.proj), readonly=True)["status"] == "succeeded"
    assert order == ["stored", "deleted"]


def test_a_file_that_cannot_be_replaced_is_named(tmp_path, monkeypatch):
    from atlas_core import runner, staging
    (tmp_path / "stage" / "project").mkdir(parents=True)
    monkeypatch.setattr(staging, "apply", lambda m: (_ for _ in ()).throw(PermissionError(13, "Access is denied", "C:\\p\\.a.txt.1.tmp", 5, "C:\\p\\a.txt")))
    category, error, _ = runner._bring_back({"stage": str(tmp_path / "stage.json")}, clean=True, gone=True)
    assert category == "workspace_conflict" and "C:\\p\\a.txt" in error and ".tmp" not in error and "may already be there" in error
    assert (tmp_path / "stage" / "project").is_dir()
