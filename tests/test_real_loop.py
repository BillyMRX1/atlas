"""tests/test_real_loop.py — worker, check, correction and scheduler together, in the real sandbox of this system.

A stand-in Pi writes calc.py; a registered verification profile checks it in the sandbox; a failed check
comes back to the worker as a repair task; the same worker also runs as a scheduled agent step.
"""
import json
import socket
import sys
import threading
import time

import pytest
import yaml

from atlas_core import api, owned, platforms
from atlas_core.sched import records, service
from sched_env import LOCAL, activate, agent, due, sched, wait_for  # noqa: F401
from test_runner import env, make_agent, pin, set_yaml, wait_status  # noqa: F401

pytestmark = pytest.mark.skipif(platforms.NAME == "macos" or platforms.sandbox_refusal() is not None,
                                reason="needs Linux or Windows with a working sandbox")

PY = "python" if platforms.WINDOWS else "python3"
OUT = "STAND-IN wrote calc.py; add(2, 3) is 5 now."
TEXT = json.dumps(OUT)
TASK = ("Write calc.py defining add(a, b). The registered check imports calc and asserts calc.add(2, 3) == 5; "
        "a wrong body ends the check with AssertionError. When this task carries the failed check's "
        "AssertionError, make add return a + b.")

# The repair task Atlas sends echoes the original task and adds the failed check's diagnostics; the
# stand-in decides only by the text it is given.
REPAIR_PY = 'if "Repair attempt" in task and "AssertionError" in task:\n    body = "a + b"'
REPAIR_JS = 'if (task.includes("Repair attempt") && task.includes("AssertionError")) body = "a + b";'

PI_CMD = '@ECHO off\r\nSETLOCAL\r\n"%dp0%\\node.exe" "%dp0%\\node_modules\\@x\\pi\\dist\\cli.js" %*\r\n'

PY_STANDIN = '''#!/usr/bin/python3
import json, sys, time
task = sys.argv[-1]
body = "a - b"
%(rule)s
open("calc.py", "w").write("def add(a, b):\\n    return " + body + "\\n")
%(sleep)s
for e in ({"type": "session", "version": 3, "id": "s"},
          {"type": "message_end", "message": {"role": "assistant", "model": "example-local", "stopReason": "stop", "content": [{"type": "text", "text": %(text)s}]}},
          {"type": "agent_end", "messages": [], "willRetry": False}):
    print(json.dumps(e))
'''

JS_STANDIN = '''let buf = "";
process.stdin.setEncoding("utf8");
process.stdin.on("data", (c) => { buf += c; });
process.stdin.on("end", () => {
  const task = buf;
  let body = "a - b";
  %(rule)s
  require("fs").writeFileSync("calc.py", "def add(a, b):\\n    return " + body + "\\n");
  %(sleep)s
  const say = (o) => process.stdout.write(JSON.stringify(o) + "\\n");
  say({ type: "session", version: 3, id: "s" });
  say({ type: "message_end", message: { role: "assistant", model: "example-local", stopReason: "stop", content: [{ type: "text", text: %(text)s }] } });
  say({ type: "agent_end", messages: [], willRetry: false });
});
'''


def _standin(fb, repair, sleep):
    """Put the stand-in Pi where the runner finds it: a program on Linux, a boxed node shim on Windows."""
    if platforms.WINDOWS:
        (fb / "pi").unlink(missing_ok=True)
        (fb / "pi.cmd").write_text(PI_CMD)
        dist = fb / "node_modules" / "@x" / "pi" / "dist"
        dist.mkdir(parents=True, exist_ok=True)
        (dist / "cli.js").write_text(JS_STANDIN % {"rule": REPAIR_JS if repair else "",
                                                   "sleep": "const _t = Date.now(); while (Date.now() - _t < 60000);" if sleep else "",
                                                   "text": TEXT})
    else:
        (fb / "pi").write_text(PY_STANDIN % {"rule": REPAIR_PY if repair else "pass",
                                             "sleep": "time.sleep(60)" if sleep else "pass",
                                             "text": TEXT})


def _serve(server):
    while True:
        c, _ = server.accept()
        c.sendall(b"model")
        c.close()


PROFILE = {"schema_version": 1, "profiles": {"calc": {
    "description": "the calc check of these tests",
    "sandbox": "python",
    "extend": {"toolchains": [] if sys.base_prefix == "/usr" else [str(sys.base_prefix)]},      # /usr is open anyway, and too broad to name
    "steps": [{"id": "check", "argv": [PY, "-B", "-c", "import calc; assert calc.add(2, 3) == 5"], "parser": "exit_code"}]}}}


def _grant(env):
    """The owner's yes to the extra tool folder. A profile without one is as closed as Atlas' own and needs no yes."""
    if PROFILE["profiles"]["calc"]["extend"]["toolchains"]:
        plan = api.stage_verification_grant("calc", cwd=str(env.proj))
        api.apply_change(plan["id"], channel="gui", reviewed_id=plan["id"])


def _home(env, repair, sleep):
    """A home with the stand-in, a writing agent, the registered profile and its owner grant."""
    _standin(env.fb, repair, sleep)
    server = socket.create_server(("127.0.0.1", 0))
    threading.Thread(target=_serve, args=(server,), daemon=True).start()
    set_yaml(env.paths.config / "providers.yaml",
             lambda d: d["providers"]["pi-local"].update(endpoint=f"http://127.0.0.1:{server.getsockname()[1]}/v1"))
    make_agent("writer", lambda d: (pin("pi-local", "example-local")(d), d["permissions"].update(filesystem="workspace_write")))
    (env.paths.config / "verify_profiles.yaml").write_text(yaml.safe_dump(PROFILE))
    _grant(env)
    return env


@pytest.fixture
def loop(env):
    yield _home(env, repair=True, sleep=False)


@pytest.fixture
def never(env):
    yield _home(env, repair=False, sleep=False)


def _job_of(s, xid, timeout=60):
    """The job id of the execution's first attempt, once the host has started it."""
    end = time.time() + timeout
    while time.time() < end:
        s.daemon.tick()
        ats = s.store.attempts(xid)
        if ats and ats[0].get("job_id"):
            return ats[0]["job_id"]
        time.sleep(0.1)
    raise AssertionError(f"no job was started for {xid}: {s.store.execution(xid)}; {s.store.attempts(xid)}")


def test_real_a_failed_check_is_corrected(loop):
    r = api.run_verified("writer", TASK, cwd=str(loop.proj), profile_id="calc", max_repairs=2)
    assert r["stop_reason"] == "passed", r
    assert len(r["attempts"]) == 2, r
    assert r["attempts"][0]["verify"]["status"] == "failed", r
    assert r["attempts"][1]["verify"]["status"] == "passed", r
    assert "a + b" in (loop.proj / "calc.py").read_text(encoding="utf-8"), r


def test_real_a_check_that_never_passes_stops(never):
    r = api.run_verified("writer", TASK, cwd=str(never.proj), profile_id="calc", max_repairs=1)
    assert len(r["attempts"]) == 2, r
    assert r["stop_reason"] != "passed", r


def test_real_a_scheduled_worker(sched):
    _standin(sched.fb, repair=True, sleep=False)
    activate(sched, agent("job", name="writer", step={"write": True}))
    e = wait_for(sched, due(sched, "job"), "completed_unverified")
    a = sched.store.attempts(e["id"])[0]
    assert e["state"] == "completed_unverified", e
    assert a["route"]["provider"] == "pi-local", e
    assert "result.txt" in [x["name"] for x in records.artifacts(sched.store._db, a["id"])], e
    text = (sched.paths.scheduler / "runs" / e["id"] / a["id"] / "out" / "result.txt").read_text(encoding="utf-8")
    assert OUT in text, e


def test_real_a_schedule_corrects_until_the_check_passes_and_a_check_alone(sched):
    _standin(sched.fb, repair=True, sleep=False)
    (sched.paths.config / "verify_profiles.yaml").write_text(yaml.safe_dump(PROFILE))
    _grant(sched)
    base = agent("job")
    activate(sched, {**base, "work": [{"id": "fix", "kind": "agent_verified", "agent": "writer", "task": TASK, "profile": "calc",
                                       "execution": LOCAL, "max_repairs": 2}]})
    activate(sched, {**agent("look"), "work": [{"id": "look", "kind": "verify", "profile": "calc"}]})
    end = ("succeeded", "failed", "completed_unverified", "interrupted")
    e = wait_for(sched, due(sched, "look"), *end, timeout=90)
    assert e["state"] == "failed", (e, sched.store.attempts(e["id"]))                       # there is no calc.py yet
    e = wait_for(sched, due(sched, "job"), *end, timeout=180)
    a = sched.store.attempts(e["id"])[0]
    assert e["state"] == "succeeded" and a["verification"]["repairs"] == 1, (e, a)
    assert "a + b" in (sched.proj / "calc.py").read_text(encoding="utf-8")
    e = wait_for(sched, due(sched, "look"), *end, timeout=90)
    assert e["state"] == "succeeded", (e, sched.store.attempts(e["id"]))


def test_real_a_scheduled_worker_is_cancelled(sched):
    _standin(sched.fb, repair=True, sleep=True)
    activate(sched, agent("job", name="writer", step={"write": True}))
    xid = due(sched, "job")
    jid = _job_of(sched, xid)
    wait_status(jid, ("running",), 60)
    service.cancel(xid)                                    # the function `atlas schedule` uses
    e = wait_for(sched, xid, "cancelled", timeout=40)
    assert e["state"] == "cancelled", e
    mark = json.loads((sched.paths.jobs / f"{jid}.json").read_text(encoding="utf-8"))["mark"]
    end = time.time() + 15
    while owned.Marked(mark).pids() and time.time() < end:
        time.sleep(0.1)
    assert not owned.Marked(mark).pids(), e
