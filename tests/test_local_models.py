"""Focused regressions for the new shared model lifecycle."""
import io
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import Mock

import pytest

from atlas_core import coordination, local_models, owned, runner


@pytest.fixture
def model(monkeypatch):
    spec = {"model": "second-model", "resource": "local-llm:127.0.0.1:18080", "job": "j_test",
            "primary_endpoint": "http://127.0.0.1:18080/v1", "endpoint": "http://127.0.0.1:18081/v1",
            "control": "/fake/control", "argv": ["/fake/server"], "files": ["/fake/model"]}
    events, state = [], {"primary": True}
    proc = Mock(pid=123, **{"poll.return_value": None})
    def control(_, action, log, timeout):
        events.append(action)
        state["primary"] = action == "start"
    monkeypatch.setattr(local_models, "files_ready", lambda s: True)
    monkeypatch.setattr(local_models, "_primary_ready", lambda s: state["primary"])
    monkeypatch.setattr(local_models, "_http", lambda *a: None)
    monkeypatch.setattr(local_models, "_control", control)
    monkeypatch.setattr(local_models, "_empty_models", lambda extra=(): events.append("empty"))
    monkeypatch.setattr(local_models, "_memory_ready", lambda v: events.append("memory"))
    monkeypatch.setattr(local_models, "_clients", lambda endpoint: [])
    monkeypatch.setattr(owned, "process_started", lambda pid: "a time")
    monkeypatch.setattr(local_models.subprocess, "Popen", lambda *a, **k: (events.append("launch"), proc)[1])
    monkeypatch.setattr(local_models, "_stop", lambda p: events.append("unload") if p else None)
    monkeypatch.setattr(local_models, "_ready", lambda s: True)
    return spec, events, state, proc


def test_guard_switch_and_restore(atlas_env, monkeypatch, model):
    spec, events, state, _ = model
    reports = []
    monkeypatch.setattr(local_models, "_closed", Mock(side_effect=[False, True]))
    assert local_models._guard(spec, io.BytesIO(), io.BytesIO(), reports.append)
    assert events == ["stop", "empty", "memory", "launch", "unload", "empty", "start"]
    assert state["primary"] and coordination.active_hold(spec["resource"]) is None
    assert reports == [{"ready": True, "pid": 123, "model": "second-model"}, {"restored": True}]


def test_guard_cancel_during_startup_restores(atlas_env, monkeypatch, model):
    spec, events, state, _ = model
    reports = []
    monkeypatch.setattr(local_models, "_closed", Mock(return_value=True))
    assert not local_models._guard(spec, io.BytesIO(), io.BytesIO(), reports.append)
    assert "launch" not in events and state["primary"]
    assert coordination.active_hold(spec["resource"]) is None
    assert reports[-1] == {"restored": True}


def test_guard_failed_restore_keeps_hold(atlas_env, monkeypatch, model):
    spec, events, state, _ = model
    reports = []
    def control(_, action, log, timeout):
        if action == "start":
            raise local_models.SwitchError("restore failed")
        state["primary"] = False
    monkeypatch.setattr(local_models, "_control", control)
    monkeypatch.setattr(local_models, "_closed", Mock(side_effect=[False, True]))
    assert not local_models._guard(spec, io.BytesIO(), io.BytesIO(), reports.append)
    assert coordination.active_hold(spec["resource"])["by"] == "j_test"
    assert reports[-1]["restored"] is False


def test_guard_honours_manual_reservation(atlas_env, monkeypatch, model):
    spec, events, state, _ = model
    coordination.hold(spec["resource"], reason="owner benchmark")
    reports = []
    assert not local_models._guard(spec, io.BytesIO(), io.BytesIO(), reports.append)
    assert not events and state["primary"]
    assert coordination.active_hold(spec["resource"])["reason"] == "owner benchmark"


# ---- the guardian as a real process, with small stand-ins for both model servers

SERVER = """
import http.server, json, socketserver, sys
class S(http.server.HTTPServer):
    server_bind = socketserver.TCPServer.server_bind       # HTTPServer also looks up this computer's name, which can take half a minute
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"data": [{"id": "second-model"}]}).encode()
        self.send_response(200); self.end_headers(); self.wfile.write(body)
    def log_message(self, *a): pass
S(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
"""
# The primary's start takes a while, as loading a model does.
CONTROL = """#!/bin/sh
if [ "$1" = stop ]; then kill "$(cat "{d}/primary.pid")"; while kill -0 "$(cat "{d}/primary.pid")" 2>/dev/null; do sleep 0.05; done; exit 0; fi
echo starting >> "{d}/control.log"
sleep 3
nohup "{py}" "{d}/server.py" {port} >/dev/null 2>&1 &
echo $! > "{d}/primary.pid"
for _ in $(seq 1 100); do curl -s -o /dev/null http://127.0.0.1:{port}/health && exit 0; sleep 0.1; done
exit 1
"""
# Stands for the program that asked for the job: it owns the slot and starts the guardian as Lease does.
CALLER = """
import json, subprocess, sys, time
from atlas_core import coordination
d, spec = sys.argv[1], json.loads(sys.argv[2])
slot = coordination.acquire(spec["resource"])
code = "import sys; from atlas_core import local_models as m; m._empty_models = lambda *a: None; m._memory_ready = lambda *a: None; sys.exit(m.main())"
g = subprocess.Popen([sys.executable, "-c", code, str(slot.fileno()), d + "/model-switch.log"], stdin=subprocess.PIPE,
                     stdout=subprocess.PIPE, start_new_session=True, pass_fds=(slot.fileno(),))
g.stdin.write((json.dumps(spec) + "\\n").encode()); g.stdin.flush()
print(g.stdout.readline().decode().strip(), flush=True)
if sys.argv[3] == "wait":
    g.stdin.close()
    print(g.wait(), g.stdout.read().decode().strip(), flush=True)
else:
    time.sleep(60)
"""


def _tree(pid: int) -> list[int]:
    """The process and all its descendants, whatever their session."""
    rows = [tuple(map(int, line.split())) for line in
            subprocess.run(["/bin/ps", "-axo", "pid=,ppid="], capture_output=True, text=True, check=True).stdout.splitlines()]
    found = [pid]
    for parent in found:
        found += [p for p, pp in rows if pp == parent]
    return found


def _signal(pids: list[int], number: int) -> None:
    for pid in pids:
        try:
            os.kill(pid, number)
        except ProcessLookupError:
            pass


def _until(check, seconds: float = 20) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.05)
    return False


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def switch(atlas_env, tmp_path):
    d = tmp_path / "switch"
    d.mkdir()
    primary, second = _free_port(), _free_port()
    (d / "server.py").write_text(SERVER)
    control = d / "control.sh"
    control.write_text(CONTROL.replace("{d}", str(d)).replace("{py}", sys.executable).replace("{port}", str(primary)))
    control.chmod(0o755)
    first = subprocess.Popen([sys.executable, str(d / "server.py"), str(primary)])
    threading.Thread(target=first.wait, daemon=True).start()        # reaped as soon as the script stops it
    (d / "primary.pid").write_text(str(first.pid))
    spec = {"model": "second-model", "resource": f"local-llm:127.0.0.1:{primary}", "job": "j_00000000000000aa",
            "primary_endpoint": f"http://127.0.0.1:{primary}/v1", "endpoint": f"http://127.0.0.1:{second}/v1",
            "control": str(control), "argv": [sys.executable, str(d / "server.py"), str(second)], "files": []}
    assert _until(lambda: local_models._primary_ready(spec))
    callers = []

    def call(mode):
        p = subprocess.Popen([sys.executable, "-c", CALLER, str(d), json.dumps(spec), mode], stdout=subprocess.PIPE, text=True,
                             env={**os.environ, "PYTHONPATH": str(Path(local_models.__file__).parents[1])})
        callers.append(p)
        assert json.loads(p.stdout.readline())["ready"]
        return p
    yield spec, d, call
    for p in callers:
        _signal(_tree(p.pid), signal.SIGKILL)
        p.wait()
        p.stdout.close()
    _until(lambda: local_models._primary_ready(spec), 8)
    _signal([int((d / "primary.pid").read_text())], signal.SIGKILL)


def test_guardian_finishes_when_its_caller_ends_normally(switch):
    spec, d, call = switch
    p = call("wait")
    assert p.stdout.read().strip() == '0 {"restored": true}'
    assert local_models._primary_ready(spec) and coordination.active_hold(spec["resource"]) is None


def test_guardian_restores_after_the_callers_whole_process_tree_is_killed(switch):
    """As tools do that stop a command: SIGTERM to every descendant, then SIGKILL while the primary is still starting."""
    spec, d, call = switch
    p = call("stay")
    tree = _tree(p.pid)
    assert len(tree) > 1
    _signal(tree, signal.SIGTERM)
    assert _until((d / "control.log").exists)
    _signal(tree, signal.SIGKILL)
    slot = [r for r in coordination.status() if r["resource"] == spec["resource"]][0]
    assert slot["hold"] and slot["in_use"]                  # nobody else may use the server meanwhile
    assert _until(lambda: coordination.active_hold(spec["resource"]) is None)
    assert local_models._primary_ready(spec)
    assert (d / "model-switch.log").read_text().splitlines()[-1] == 'atlas: {"restored": true}'
    assert _until(lambda: not [r for r in coordination.status() if r["in_use"]])


def test_repeated_signals_do_not_interrupt_the_restoration(switch):
    spec, d, call = switch
    call("stay")
    out = subprocess.run(["/bin/ps", "-axo", "pid=,args="], capture_output=True, text=True, check=True).stdout
    guardians = [int(line.split()[0]) for line in out.splitlines() if str(d / "model-switch.log") in line]
    _signal(guardians, signal.SIGTERM)
    assert _until((d / "control.log").exists)
    for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        _signal(guardians, number)
    assert _until(lambda: coordination.active_hold(spec["resource"]) is None)
    assert local_models._primary_ready(spec)


def test_stopping_a_server_that_is_just_ending_is_no_failure(monkeypatch):
    """macOS answers EPERM, not ESRCH, for a process group whose members have ended but were not yet reaped."""
    proc = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)

    def refused(*_):
        raise PermissionError(1, "Operation not permitted")
    monkeypatch.setattr(local_models.os, "killpg", refused)
    local_models._stop(proc)
    assert proc.returncode == 0


def test_a_refusal_explains_a_hold_left_by_an_ended_job(atlas_env):
    resource, job_id = "local-llm:127.0.0.1:18080", "j_00000000000000aa"
    hold = coordination.hold(resource, reason="on-demand model", by=job_id)
    assert runner._hold_note(atlas_env, hold) == ""         # a job of another home: nothing is known about it
    record = atlas_env.jobs / f"{job_id}.json"
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(json.dumps({"job_id": job_id, "status": "running", "launcher_pid": os.getpid(),
                                  "launcher_start_time": owned.process_started(os.getpid())}))
    assert runner._hold_note(atlas_env, hold) == ""         # still at work
    record.write_text(json.dumps({"job_id": job_id, "status": "lost"}))
    assert atlas_env.command(f"resources recover {resource}") in runner._hold_note(atlas_env, hold)
    assert "--queue 60" in runner._hold_note(atlas_env, hold) and "--queue" not in runner._hold_note(atlas_env, {**hold, "phase": "failed"})
    assert coordination.active_hold(resource)["by"] == job_id      # a hint only: never released by itself
    assert runner._hold_note(atlas_env, coordination.hold("gpu", reason="benchmark", by="owner")) == ""


def test_a_switch_cut_off_by_a_power_failure_is_finished_by_the_next_run(switch, monkeypatch):
    """Everything dies at once, the guardian too. Nothing ran the cleanup, so the hold stays and the main server is down."""
    spec, d, call = switch
    call("stay")
    everyone = [int(line.split()[0]) for line in subprocess.run(["/bin/ps", "-axo", "pid=,args="], capture_output=True, text=True).stdout.splitlines()
                if str(d) in line and int(line.split()[0]) != os.getpid()]
    _signal(everyone, signal.SIGKILL)
    assert _until(lambda: coordination.claim(spec["resource"]) is not None)
    assert coordination.active_hold(spec["resource"])["phase"] == "on-demand model in use" and not local_models._primary_ready(spec)
    monkeypatch.setattr(local_models, "_empty_models", lambda *a: None)
    prov = {"endpoint": spec["primary_endpoint"], "model_switch_control": spec["control"], "models": [{"id": "second-model", "on_demand": {"endpoint": spec["endpoint"]}}]}
    fh = coordination.wait(spec["resource"], seconds=20, on_switch=lambda: runner._finish_switch(prov, spec["resource"]))
    assert fh is not None and local_models._primary_ready(spec) and coordination.active_hold(spec["resource"]) is None
    coordination.release(fh)


def test_recovery_ends_the_server_that_outlived_its_guardian_and_no_other(switch, monkeypatch):
    """Only the guardian and the job are killed. The on-demand server goes on, holding its memory."""
    spec, d, call = switch
    call("stay")
    hold = coordination.active_hold(spec["resource"])
    server = hold["server_pid"]
    others = [int(line.split()[0]) for line in subprocess.run(["/bin/ps", "-axo", "pid=,args="], capture_output=True, text=True).stdout.splitlines()
              if str(d) in line and int(line.split()[0]) not in (os.getpid(), server)]
    guardians = [int(line.split()[0]) for line in subprocess.run(["/bin/ps", "-axo", "pid=,args="], capture_output=True, text=True).stdout.splitlines()
                 if "atlas_core.local_models" in line and str(d) in line]
    _signal([*guardians, *others], signal.SIGKILL)
    assert _until(lambda: (s := coordination.claim(spec["resource"])) is not None and [coordination.release(f) for f in s])
    assert local_models._http(spec["endpoint"], "/v1/models") is not None
    monkeypatch.setattr(local_models, "_empty_models", lambda *a: None)
    prov = {"endpoint": spec["primary_endpoint"], "model_switch_control": spec["control"], "models": [{"id": "second-model", "on_demand": {"endpoint": spec["endpoint"]}}]}

    coordination.note(spec["resource"], spec["job"], server_started="Mon Jan 1 00:00:00 2024")      # the number belongs to another process now
    with pytest.raises(local_models.SwitchError, match="still runs"):
        local_models.recover(prov, spec["resource"])
    assert owned.process_started(server) == hold["server_started"]

    coordination.note(spec["resource"], spec["job"], server_started=hold["server_started"])
    with pytest.raises(local_models.SwitchError, match="still runs"):
        local_models.recover(prov, spec["resource"], start=False)       # who only looks ends nothing
    import socket
    port = int(spec["endpoint"].split(":")[2].split("/")[0])
    with socket.create_connection(("127.0.0.1", port)):                 # its worker outlived the job and still asks it
        with pytest.raises(local_models.SwitchError, match="still uses"):
            local_models.recover(prov, spec["resource"])
        assert owned.process_started(server) == hold["server_started"]
    assert local_models.recover(prov, spec["resource"]) is True
    assert local_models._http(spec["endpoint"], "/v1/models") is None and local_models._primary_ready(spec)
    assert coordination.active_hold(spec["resource"]) is None


def test_model_servers_do_not_get_atlas_packages(switch):
    """Installed as a package, Atlas's folder holds other packages too; a server with another Python version fails on them."""
    spec, d, call = switch
    seen = d / "seen"
    real = spec["argv"]
    spec["argv"] = ["/bin/sh", "-c", f'printf "%s" "[$PYTHONPATH]" > "{seen}"; exec "$@"', "sh", *real]
    p = call("stay")
    assert seen.read_text() == "[]"
    p.terminate()
