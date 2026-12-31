"""A whole Atlas run on Linux: a stand-in for Pi in the real sandbox. What the worker does is Python code in its task."""
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time

import pytest

from atlas_core import api, owned, platforms
from test_runner import env, make_agent, pin, set_yaml, wait_status  # noqa: F401

pytestmark = pytest.mark.skipif(sys.platform != "linux" or platforms.sandbox_refusal() is not None, reason="needs Linux with a working bubblewrap")

STAND_IN = '''#!/usr/bin/python3
import contextlib, io, json, os, sys, traceback
out = io.StringIO()
with contextlib.redirect_stdout(out):
    try: exec(sys.argv[-1].split("CODE:", 1)[1], {"__name__": "x"})
    except BaseException: print(traceback.format_exc())
for e in ({"type": "session", "version": 3, "id": "s"},
          {"type": "message_end", "message": {"role": "assistant", "model": "example-local", "stopReason": "stop", "content": [{"type": "text", "text": out.getvalue() or "nothing"}]}},
          {"type": "agent_end", "messages": [], "willRetry": False}): print(json.dumps(e))
'''


@pytest.fixture
def box(env):
    (env.fb / "pi").write_text(STAND_IN)
    (env.proj / "a.txt").write_text("a")
    (env.proj / ".git").mkdir()
    (env.proj / ".git/config").write_text("[core]\n")
    (env.elsewhere / "secret").write_text("OTHER")
    server, other = (socket.create_server(("127.0.0.1", 0)) for _ in range(2))

    def serve(s):
        while True:
            c, _ = s.accept()
            c.sendall(b"model")
            c.close()
    for s in (server, other):
        threading.Thread(target=serve, args=(s,), daemon=True).start()
    env.port, env.other = server.getsockname()[1], other.getsockname()[1]
    set_yaml(env.paths.config / "providers.yaml", lambda d: d["providers"]["pi-local"].update(endpoint=f"http://127.0.0.1:{env.port}/v1"))
    make_agent("reader", pin("pi-local", "example-local"))
    make_agent("writer", lambda d: (pin("pi-local", "example-local")(d), d["permissions"].update(filesystem="workspace_write")))
    env.run = lambda agent, code, **kw: api.run(agent, "CODE:" + code, cwd=str(env.proj), readonly=agent != "writer", **kw)
    return env


TRY = """
import os, socket
def t(f):
    try: f(); return 'yes'
    except OSError: return 'no'
"""


def test_a_reader(box):
    r = box.run("reader", TRY + f"""
print(open('a.txt').read(), t(lambda: open('a.txt', 'a')), t(lambda: open('new', 'w')), t(lambda: open({str(box.elsewhere / 'secret')!r})), t(lambda: os.listdir({str(box.paths.config)!r})),
      t(lambda: os.listdir({str(box.paths.jobs)!r}) and None), t(lambda: open(os.environ['TMPDIR'] + '/x', 'w')), t(lambda: os.listdir({os.path.expanduser('~')!r})))
print(socket.create_connection(('127.0.0.1', {box.port}), 5).recv(9).decode(), t(lambda: socket.create_connection(('127.0.0.1', {box.other}), 3)), t(lambda: socket.create_connection(('1.1.1.1', 443), 3)))
print(os.environ['ATLAS_LOCAL_LLM_KEY'][:3], 'UNRELATED_TOKEN' in os.environ, len([p for p in os.listdir('/proc') if p.isdigit()]) < 6)
""")
    assert r["status"] == "succeeded", r
    lines = r["result"]["compact"].split("\n")
    assert lines[0].split()[:5] == ["a", "no", "no", "no", "no"] and lines[0].split()[6:] == ["yes", "no"], r["result"]["compact"]
    assert lines[1] == "model no no" and lines[2] == "pla False True"
    rec = json.loads((box.paths.jobs / f"{r['job_id']}.json").read_text())
    assert "plainlocalkeyvalue4242" not in json.dumps(rec) and any(a.endswith("bwrap") for a in rec["argv"]) and "stage" not in "".join(os.listdir(box.paths.jobs / r["job_id"]))
    assert (box.proj / "a.txt").read_text() == "a" and sorted(p.name for p in box.proj.iterdir()) == [".git", "a.txt"]


def test_other_jobs_are_not_visible(box):
    first = box.run("reader", "print('private')")
    r = box.run("reader", f"import os; print(sorted(os.listdir({str(box.paths.jobs)!r})) if os.path.isdir({str(box.paths.jobs)!r}) else 'closed')")
    assert first["job_id"] not in r["result"]["compact"]


def test_a_writer_changes_the_project_but_not_its_guarded_folders(box):
    r = box.run("writer", """
import os
open('a.txt', 'w').write('changed'); os.makedirs('d/e'); open('d/e/new', 'w').write('n')
os.makedirs('.git/hooks', exist_ok=True); open('.git/hooks/pre-commit', 'w').write('evil'); os.makedirs('d/.GIT/hooks'); open('d/.GIT/hooks/x', 'w').write('evil')
open('.mcp.json', 'w').write('{}'); os.symlink('/etc/passwd', 'link'); print(open('a.txt').read(), os.getcwd())""")
    assert r["status"] == "succeeded" and r["result"]["compact"].strip() == f"changed {box.proj}", r
    assert (box.proj / "a.txt").read_text() == "changed" and (box.proj / "d/e/new").read_text() == "n"
    assert [p.name for p in (box.proj / ".git").iterdir()] == ["config"] and sorted(p.name for p in box.proj.iterdir()) == [".git", "a.txt", "d"] and not (box.proj / "d/.GIT").exists()
    note = " ".join(json.loads((box.paths.jobs / f"{r['job_id']}.json").read_text())["notes"])
    assert "4 change(s)" in note and ".git/hooks/pre-commit" in note
    assert not (box.paths.jobs / r["job_id"] / "stage").exists()          # nothing left to keep


def test_a_change_made_meanwhile_is_never_overwritten(box):
    threading.Timer(4, lambda: (box.proj / "a.txt").write_text("mine")).start()
    r = box.run("writer", "import time; time.sleep(8); open('a.txt', 'w').write('worker'); open('b.txt', 'w').write('b')")
    assert r["status"] == "failed" and r["error_category"] == "workspace_conflict" and "a.txt" in r["error"]
    assert (box.proj / "a.txt").read_text() == "mine" and (box.proj / "b.txt").read_text() == "b"
    assert (box.paths.jobs / r["job_id"] / "stage/project/a.txt").read_text() == "worker" and str(box.paths.jobs / r["job_id"] / "stage/project") in r["error"]


def test_a_failed_or_stopped_worker_changes_nothing(box):
    r = box.run("writer", "import os; open('a.txt', 'w').write('half'); os._exit(3)")
    assert r["status"] == "failed" and (box.proj / "a.txt").read_text() == "a"
    r = box.run("writer", "import time; open('a.txt', 'w').write('half'); time.sleep(60)", timeout=8)
    assert r["status"] == "timeout" and (box.proj / "a.txt").read_text() == "a"
    j = box.run("writer", "import time; open('a.txt', 'w').write('half'); time.sleep(60)", wait=False)
    wait_status(j["job_id"], ("running",), 60)
    api.cancel(j["job_id"])
    assert wait_status(j["job_id"], ("cancelled",), 60) and (box.proj / "a.txt").read_text() == "a"
    note = " ".join(json.loads((box.paths.jobs / f"{r['job_id']}.json").read_text())["notes"])
    assert "were not brought into the project" in note


STAY = "import os, time\nif os.fork() == 0:\n    os.setsid()\n    if os.fork() == 0:\n        while True:\n            open('late', 'a').write('x'); time.sleep(0.1)\n    os._exit(0)\ntime.sleep(1); print('done')"


def test_what_a_worker_leaves_behind_is_ended_first(box):
    r = box.run("writer", STAY)
    assert r["status"] == "succeeded" and not owned.Marked(json.loads((box.paths.jobs / f"{r['job_id']}.json").read_text())["mark"]).pids()
    size = (box.proj / "late").stat().st_size
    time.sleep(1)
    assert (box.proj / "late").stat().st_size == size


def test_a_killed_supervisor_takes_its_worker_along(box):
    j = box.run("writer", STAY.replace("sleep(1)", "sleep(60)"), wait=False)
    rec = wait_status(j["job_id"], ("running",), 60)
    full = json.loads((box.paths.jobs / f"{j['job_id']}.json").read_text())
    m = owned.Marked(full["mark"])
    end = time.monotonic() + 30
    while not m.pids() and time.monotonic() < end:
        time.sleep(0.1)
    os.kill(full["supervisor_pid"], signal.SIGKILL)
    end = time.monotonic() + 30
    while m.pids() and time.monotonic() < end:
        time.sleep(0.1)
    assert rec and not m.pids() and not (box.proj / "late").exists()


def test_nested_rules(box):
    (box.proj / "closed").mkdir()
    (box.proj / "closed/k").write_text("KEY")
    set_yaml(box.paths.config / "projects.yaml", lambda d: d["projects"].append({"id": "c", "path": str(box.proj / "closed"), "access": "never"}))
    with pytest.raises(api.AtlasError, match="more restricted"):          # the policy says no before any sandbox is needed
        box.run("writer", "print(1)")
    assert (box.proj / "closed/k").read_text() == "KEY"


def test_the_key_is_not_in_any_command_line(box):
    j = box.run("reader", "import time; time.sleep(6)", wait=False)
    wait_status(j["job_id"], ("running",), 60)
    seen = subprocess.run(["ps", "axww", "-o", "args="], capture_output=True, text=True).stdout
    assert "bwrap" in seen and "plainlocalkeyvalue4242" not in seen
    wait_status(j["job_id"], ("succeeded",), 60)


def test_a_project_that_cannot_be_copied_is_a_refusal(box):
    (box.proj / "locked").write_text("x")
    (box.proj / "locked").chmod(0)
    with pytest.raises(api.AtlasError) as e:
        box.run("writer", "print(1)")
    assert e.value.code == "isolation_unavailable" and "locked" in str(e.value) and not list(box.paths.jobs.glob("j_*/stage"))
