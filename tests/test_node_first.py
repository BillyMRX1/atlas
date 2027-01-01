"""tests/test_node_first.py — the second half of NODE_FIRST (pipes become files), run by a real node on this system.

Each case writes NODE_FIRST to a file, runs `node --require FILE -e SCRIPT` with a TMPDIR of tmp_path and checks the
answer the script prints. The sandbox itself is not involved: this is the JavaScript contract only.
"""
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from atlas_core import vsandbox

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="needs node")


def run(tmp_path: Path, script: str, module: bool = False):
    """NODE_FIRST in a file, the script with `node --require FILE -e SCRIPT`, TMPDIR a folder of tmp_path."""
    tmp = tmp_path / "tmp"
    tmp.mkdir(exist_ok=True)
    first = tmp_path / "first.cjs"
    first.write_text(vsandbox.NODE_FIRST, encoding="utf-8")
    env = dict(os.environ)
    for key in ("TMPDIR", "TMP", "TEMP"):
        env[key] = str(tmp)
    cmd = [NODE, "--require", str(first)]
    if module:
        cmd.append("--input-type=module")
    r = subprocess.run([*cmd, "-e", script], capture_output=True, text=True, timeout=30, env=env, cwd=str(tmp_path))
    return r, tmp


def jstr(text: str) -> str:
    """The text as a JavaScript string literal."""
    return json.dumps(text)


def test_spawn_gives_stdout_stderr_and_the_exit_code_and_close_comes_last(tmp_path):
    child = 'console.error("err"); console.log("out"); process.exitCode = 3'
    script = ("const cp = require('child_process'); const order = [];"
              f"const c = cp.spawn(process.execPath, ['-e', {jstr(child)}]);"
              "c.stdout.on('data', (d) => order.push('out:' + d.toString().trim()));"
              "c.stderr.on('data', (d) => order.push('err:' + d.toString().trim()));"
              "c.on('exit', () => order.push('exit'));"
              "c.on('close', (code) => { order.push('close:' + code); console.log(JSON.stringify(order)); });")
    r, _tmp = run(tmp_path, script)
    order = json.loads(r.stdout)
    assert "out:out" in order and "err:err" in order and "close:3" in order, order
    assert order.index("exit") < order.index("close:3"), order
    assert r.returncode == 0, r.stderr


def test_three_megabytes_arrive_whole(tmp_path):
    child = 'process.stdout.write("x".repeat(3 * 1024 * 1024))'
    script = ("const cp = require('child_process');"
              f"const c = cp.spawn(process.execPath, ['-e', {jstr(child)}]);"
              "let n = 0;"
              "c.stdout.on('data', (d) => n += d.length);"
              "c.stdout.on('end', () => console.log(n));")
    r, _tmp = run(tmp_path, script)
    assert json.loads(r.stdout) == 3 * 1024 * 1024, r.stderr


def test_two_parts_300ms_apart_arrive_as_more_than_one_data_event(tmp_path):
    child = 'process.stdout.write("one"); setTimeout(() => process.stdout.write("two"), 300)'
    script = ("const cp = require('child_process');"
              f"const c = cp.spawn(process.execPath, ['-e', {jstr(child)}]);"
              "let chunks = 0, firstBeforeExit = false, seenExit = false, parts = [];"
              "c.stdout.on('data', (d) => { chunks += 1; parts.push(d.toString()); if (chunks === 1) firstBeforeExit = !seenExit; });"
              "c.on('exit', () => { seenExit = true; });"
              "c.stdout.on('end', () => console.log(JSON.stringify({ chunks, firstBeforeExit, joined: parts.join('') })));")
    r, _tmp = run(tmp_path, script)
    out = json.loads(r.stdout)
    assert out["chunks"] > 1 and out["firstBeforeExit"] and out["joined"] == "onetwo", out


def program(tmp_path: Path, name: str, text: str) -> str:
    """A command line that runs this text as a file: no shell has to read JavaScript."""
    (tmp_path / name).write_text(text)
    return f'"{NODE}" {name}'


def test_exec_and_promisified_execfile(tmp_path):
    good = program(tmp_path, "good.cjs", 'console.log("e-out"); console.error("e-err")')
    script = ("const cp = require('child_process'); const { promisify } = require('util');"
              f"cp.exec({jstr(good)}, (e, out, err) => promisify(cp.execFile)(process.execPath, ['good.cjs']).then((r) =>"
              "  console.log(JSON.stringify([e, out.trim(), err.trim(), r.stdout.trim(), r.stderr.trim()]))));")
    r, _tmp = run(tmp_path, script)
    assert json.loads(r.stdout) == [None, "e-out", "e-err", "e-out", "e-err"], r.stdout + r.stderr


def test_a_failing_command(tmp_path):
    script = ("const cp = require('child_process');"
              f"cp.exec({jstr(program(tmp_path, 'bad.cjs', 'process.exit(3)'))}, (e, out) => console.log(JSON.stringify([e.code, out])));")
    r, _tmp = run(tmp_path, script)
    assert json.loads(r.stdout) == [3, ""], r.stdout + r.stderr


def test_a_missing_program_gives_error_with_enoent(tmp_path):
    script = ("const cp = require('child_process');"
              "const c = cp.spawn('atlas-no-such-program-xyz');"
              "let code = null;"
              "c.on('error', (e) => { code = e.code; });"
              "c.on('close', () => console.log(JSON.stringify({ code })));"
              "c.stdout.resume(); c.stderr.resume();")
    r, _tmp = run(tmp_path, script)
    assert json.loads(r.stdout) == {"code": "ENOENT"}, r.stdout + r.stderr


def test_spawn_sync_with_input(tmp_path):
    read = "let d = ''; process.stdin.on('data', (c) => d += c); process.stdin.on('end', () => process.stdout.write(d));"
    script = ("const cp = require('child_process');"
              f"const a = ['-e', {jstr(read)}];"
              "const r1 = cp.spawnSync(process.execPath, a, { input: 'hello input' });"
              "const r2 = cp.spawnSync(process.execPath, a, { input: Buffer.from('typed'), encoding: 'utf8' });"
              "const r3 = cp.spawnSync(process.execPath, a, { input: 'y', stdio: ['pipe', 'pipe', 'ignore'] });"
              "console.log(JSON.stringify([Buffer.isBuffer(r1.stdout), r1.stdout.toString(), r1.status, Buffer.isBuffer(r1.output[1]),"
              " typeof r2.stdout, r2.stdout, r3.stdout.toString(), r3.stderr, r3.output[2]]));")
    r, _tmp = run(tmp_path, script)
    assert json.loads(r.stdout) == [True, "hello input", 0, True, "string", "typed", "y", None, None], r.stdout + r.stderr


def test_exec_sync_returns_text_and_throws_with_status(tmp_path):
    good = jstr(program(tmp_path, "good.cjs", "console.log('s-out')"))
    bad = jstr(program(tmp_path, "bad.cjs", "process.exit(3)"))
    script = ("const cp = require('child_process');"
              f"const out = cp.execSync({good}, {{ encoding: 'utf8' }});"
              "let thrown = null;"
              f"try {{ cp.execSync({bad}, {{ encoding: 'utf8' }}); }}"
              "catch (e) { thrown = { msg: e.message.split('\\n')[0], status: e.status,"
              " stdout: 'stdout' in e, stderr: 'stderr' in e, output: 'output' in e, pid: 'pid' in e }; }"
              "console.log(JSON.stringify([typeof out, out.trim(), thrown]));")
    r, _tmp = run(tmp_path, script)
    kind, out, thrown = json.loads(r.stdout)
    assert kind == "string" and out == "s-out", (kind, out)
    assert thrown["msg"].startswith("Command failed:") and thrown["status"] == 3, thrown
    assert thrown["stdout"] and thrown["stderr"] and thrown["output"] and thrown["pid"], thrown


def test_readline_on_child_stdout_sees_every_line(tmp_path):
    child = 'for (let i = 0; i < 50; i++) console.log("line" + i)'
    script = ("const cp = require('child_process'), readline = require('readline');"
              f"const c = cp.spawn(process.execPath, ['-e', {jstr(child)}]);"
              "const rl = readline.createInterface({ input: c.stdout });"
              "const lines = [];"
              "rl.on('line', (l) => lines.push(l));"
              "rl.on('close', () => console.log(JSON.stringify([lines.length, lines[0], lines[49]])));")
    r, _tmp = run(tmp_path, script)
    assert json.loads(r.stdout) == [50, "line0", "line49"], r.stdout + r.stderr


def test_an_es_module_gets_the_new_spawn(tmp_path):
    script = ("import { spawn } from 'node:child_process';"
              f"const c = spawn(process.execPath, ['-e', {jstr('console.log(\"m-out\")')}]);"
              "let s = '';"
              "c.stdout.on('data', (d) => s += d);"
              "c.stdout.on('end', () => console.log(JSON.stringify({ s: s.trim(), handle: '_handle' in c.stdout })));")
    r, _tmp = run(tmp_path, script, module=True)
    assert json.loads(r.stdout) == {"s": "m-out", "handle": False}, r.stdout + r.stderr


def test_ipc_and_a_pipe_past_the_third_are_refused(tmp_path):
    script = ("const cp = require('child_process'); const out = [];"
              "for (const stdio of [['ignore', 'pipe', 'pipe', 'ipc'], ['ignore', 'pipe', 'pipe', 'pipe']])"
              " { try { cp.spawn(process.execPath, [], { stdio }); out.push('ran'); } catch (e) { out.push(e.code); } }"
              "console.log(JSON.stringify(out));")
    r, _tmp = run(tmp_path, script)
    assert json.loads(r.stdout) == ["EACCES", "EACCES"], r.stdout + r.stderr


def test_kill_ends_a_long_child_and_close_still_arrives(tmp_path):
    child = 'setInterval(() => {}, 100)'
    script = ("const cp = require('child_process');"
              f"const c = cp.spawn(process.execPath, ['-e', {jstr(child)}]);"
              "c.on('close', (code, signal) => console.log(JSON.stringify({ code, signal })));"
              "c.kill();")
    r, _tmp = run(tmp_path, script)
    out = json.loads(r.stdout)
    assert out["signal"] == "SIGTERM" or out["code"] == 1, out


def test_stdin_end_with_data_does_not_crash(tmp_path):
    child = 'setTimeout(() => console.log("done"), 100)'
    script = ("const cp = require('child_process');"
              f"const c = cp.spawn(process.execPath, ['-e', {jstr(child)}]);"
              "c.stdin.on('error', (e) => console.log(JSON.stringify({ code: e.code, ok: true })));"
              "c.stdin.end('data');")
    r, _tmp = run(tmp_path, script)
    assert json.loads(r.stdout) == {"code": "EPIPE", "ok": True}, r.stdout + r.stderr
    assert r.returncode == 0, r.stderr


def test_no_file_is_left_in_tmpdir(tmp_path):
    script = ("const cp = require('child_process');"
              f"const c = cp.spawn(process.execPath, ['-e', {jstr('console.log(\"x\")')}]);"
              "c.stdout.resume();"
              "c.on('close', () => console.log('done'));")
    r, tmp = run(tmp_path, script)
    assert "done" in r.stdout, r.stderr
    assert list(tmp.iterdir()) == [], list(tmp.iterdir())


def test_ignored_output_never_reaches_the_null_device(tmp_path):
    """A Windows container may not open it. So neither 'ignore' nor 'pipe' may reach Node's own functions."""
    (tmp_path / "spy.cjs").write_text(
        "const cp = require('child_process'), real = cp.ChildProcess.prototype.spawn, sync = cp.spawnSync; global.seen = [];"
        "cp.ChildProcess.prototype.spawn = function (o) { seen.push(...o.stdio); return real.call(this, o); };"
        "cp.spawnSync = (f, a, o) => { seen.push(...o.stdio); return sync(f, a, o); };")
    script = ("const cp = require('child_process'), me = process.execPath, a = ['-e', 'console.log(1); process.exit(4)'];"
              "const s = cp.spawnSync(me, a, {stdio: ['ignore', 'pipe', 'ignore']});"
              "const c = cp.spawn(me, a, {stdio: 'ignore'});"
              "c.on('close', (code) => console.log(JSON.stringify([s.status, String(s.stdout).trim(), s.stderr, code, c.stdin, c.stdout, c.stdio,"
              " seen.length, seen.every((x) => typeof x === 'number')])));")
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    (tmp_path / "first.cjs").write_text(vsandbox.NODE_FIRST)
    r = subprocess.run([NODE, "--require", str(tmp_path / "spy.cjs"), "--require", str(tmp_path / "first.cjs"), "-e", script],
                       capture_output=True, text=True, timeout=30, env={**os.environ, "TMPDIR": str(tmp), "TMP": str(tmp), "TEMP": str(tmp)})
    assert json.loads(r.stdout) == [4, "1", None, 4, None, None, [None] * 3, 6, True], r.stdout + r.stderr
    assert not list(tmp.iterdir())


def test_a_child_that_lives_on_does_not_hold_its_parent(tmp_path):
    child = "setTimeout(() => require('fs').writeFileSync('later.txt', 'x'), 1500)"
    start = time.monotonic()
    r, _tmp = run(tmp_path, f"require('child_process').spawn(process.execPath, ['-e', {jstr(child)}], {{detached: true, stdio: 'ignore'}}).unref();")
    assert r.returncode == 0 and time.monotonic() - start < 1.4 and not (tmp_path / "later.txt").exists(), r.stderr
    until = time.monotonic() + 20
    while not (tmp_path / "later.txt").exists() and time.monotonic() < until:
        time.sleep(0.05)
    assert (tmp_path / "later.txt").exists()          # the control: it did start
