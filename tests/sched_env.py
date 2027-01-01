"""Shared set-up for scheduler process tests: a disposable home, fake harness programs, a tiny fake model server and
registered commands that leave countable traces. Hosts are real processes; nothing contacts a real model."""
import http.server
import json
import os
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from test_runner import alive, env, make_agent, set_yaml  # noqa: F401

CORE = Path(__file__).resolve().parents[1] / "core"
LOCAL = {"mode": "fixed", "routes": [{"harness": "pi", "provider": "pi-local", "model": "example-local"}]}
CODEX = {"mode": "fixed", "routes": [{"harness": "codex", "provider": "codex", "model": "example-cloud"}]}


class _Health(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(self.server.answer)
        self.end_headers()

    def log_message(self, *a):
        pass


MARK = "import pathlib, sys, time; pathlib.Path(sys.argv[1], 'ran.txt').write_text('ran'); time.sleep(int(sys.argv[2])); sys.exit(int(sys.argv[3]))"
STUBBORN = ("import os, pathlib, subprocess, sys, time; p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(600)']); "
            "pathlib.Path(sys.argv[1], 'pid.txt').write_text(str(p.pid)); time.sleep(600)")


class Room:
    """A resource gate that always has room, unless told otherwise."""
    why = None

    def check(self, cls, now, wants=None):
        return self.why


@pytest.fixture
def sched(env, tmp_path):  # noqa: F811
    from atlas_core import owned, runner
    from atlas_core.sched import daemon, host
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Health)
    srv.answer = 200
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def prov(d):
        d["providers"]["pi-local"]["endpoint"] = f"http://127.0.0.1:{srv.server_port}/v1"
    set_yaml(env.paths.config / "providers.yaml", prov)
    (env.paths.config / "scheduler.yaml").write_text(yaml.safe_dump({"schema_version": 1, "max_running": 4, "unattended_cloud": ["codex"], "resources": {
        "min_free_disk_gb": 1, "min_memory_free_percent": {"light": 0, "local_llm": 0, "build": 0, "gpu_exclusive": 0},
        "max_load_per_core": {"light": 100, "local_llm": 100, "build": 100, "gpu_exclusive": 100}, "steady_seconds": 0, "idle_seconds": 0}}))
    (env.paths.config / "commands.yaml").write_text(yaml.safe_dump({"schema_version": 1, "commands": {
        "mark": {"description": "leave a trace", "argv": ["sh", "-c", "echo ran > \"$1/ran.txt\"; sleep \"$2\"; exit \"$3\"", "x", "{output}", "{seconds}", "{code}"], "sandbox": "generic",
                 "params": {"seconds": {"type": "integer", "minimum": 0, "maximum": 300, "default": 0}, "code": {"type": "integer", "minimum": 0, "maximum": 9, "default": 0}}},
        "stubborn": {"description": "a child that ignores SIGTERM", "argv": ["sh", "-c", "(trap '' TERM; echo $$ > \"$1/pid.txt\"; while :; do sleep 1; done) & trap '' TERM; while :; do sleep 1; done", "x", "{output}"], "sandbox": "generic"}}}))
    if sys.platform == "win32":               # the same two commands, for a system without sh
        def spell(d):
            own = {"sandbox": "python", "extend": {"toolchains": [str(sys.base_prefix)]}}
            d["commands"]["mark"].update(own, argv=["python", "-c", MARK, "{output}", "{seconds}", "{code}"])
            d["commands"]["stubborn"].update(own, argv=["python", "-c", STUBBORN, "{output}"])
        set_yaml(env.paths.config / "commands.yaml", spell)
    make_agent("reader", lambda p: p["permissions"].update(filesystem="read_only"))
    make_agent("writer", lambda p: p["permissions"].update(filesystem="workspace_write"))
    s = SimpleNamespace(**vars(env), server=srv, room=Room(), seen=[], hosts=[])
    s.store = host.open_store(env.paths)

    def spawn(paths, xid, fence):
        p = daemon.spawn_host(paths, xid, fence)
        s.hosts.append(p)
        return p
    s.new_daemon = lambda **kw: daemon.Daemon(env.paths, **{"gate": s.room, "spawn": spawn, "show": s.seen.append, **kw})
    s.daemon = s.new_daemon()
    yield s
    for p in s.hosts:
        if p.poll() is None:
            p.kill()
        p.wait()
    for e in s.store.executions(limit=500):                 # children outlive their hosts on purpose
        for a in s.store.attempts(e["id"]):
            if a["child_pgid"] and alive(a["child_pgid"]):
                owned.kill_group(a["child_pgid"], grace=25)
    for f in env.paths.jobs.glob("j_*.json"):
        pg = json.loads(f.read_text()).get("pgid")
        if pg and alive(pg):
            owned.signal_group(pg, owned.KILL)
    srv.shutdown()


def command(sid="job", params=None, **top):
    return {"schema_version": 1, "id": sid, "name": f"Job {sid}", "trigger": {"type": "interval", "every_seconds": 3600}, "project": "proj",
            "work": [{"id": "one", "kind": "command", "command": "mark", **({"params": params} if params else {})}], **top}


def agent(sid="job", execution=LOCAL, name="reader", step=None, **top):
    return {**command(sid), "work": [{"id": "one", "kind": "agent", "agent": name, "task": "look around", "execution": execution, **(step or {})}], **top}


def activate(s, data):
    from atlas_core import changes
    from atlas_core.sched import definitions
    plan = definitions.stage_save(s.paths, data, activate=True)
    changes.apply(s.paths, plan["id"], channel="gui")
    s.daemon.sync()
    return data["id"]


def due(s, sid, key=None):
    """One due time now, as the daemon would record it."""
    from atlas_core.sched import daemon
    d = s.daemon.defs[sid]
    now = int(time.time())
    return s.store.fire(sid, key or f"utc:{time.time_ns()}", digest=d.digest, definition=daemon.frozen(s.paths, d), scheduled_for=now, advance=False)


def wait_for(s, xid, *states, timeout=40, tick=True):
    end = time.time() + timeout
    while time.time() < end:
        if tick:
            s.daemon.tick()
        e = s.store.execution(xid)
        if e["state"] in states:
            return e
        time.sleep(0.1)
    raise AssertionError(f"{xid} never reached {states}: {e['state']} ({e['reason']}); {s.store.attempts(xid)}; "
                         f"{(s.paths.scheduler / 'hosts.log').read_text()[-1500:] if (s.paths.scheduler / 'hosts.log').exists() else ''}")


def traces(s, xid, name="ran.txt"):
    """How often the command of an execution really ran."""
    return len(list((s.paths.scheduler / "runs" / xid).glob(f"*/out/{name}")))


def host_with(s, xid, patch, fence=None, timeout=60):
    """Run one host in its own process after applying a patch, usually one that kills it at a chosen point."""
    code = textwrap.dedent('''\
        import os, signal, sys
        from atlas_core import owned, runner
        from atlas_core.paths import AtlasPaths
        from atlas_core.sched import host
        from atlas_core.sched.store import Store
        die = lambda *a, **k: os.kill(os.getpid(), signal.SIGKILL)
        def after(obj, name, when=lambda *a, **k: True):
            old = getattr(obj, name)
            def new(*a, **k):
                r = old(*a, **k)
                if when(*a, **k): die()
                return r
            setattr(obj, name, new)
        def before(obj, name, when=lambda *a, **k: True):
            old = getattr(obj, name)
            setattr(obj, name, lambda *a, **k: die() if when(*a, **k) else old(*a, **k))
        %s
        host.main(sys.argv[1:])
    ''') % patch
    from atlas_core.sched.host import child_env
    return subprocess.run([sys.executable, "-c", code, xid, *([str(fence)] if fence is not None else [])], env={**child_env(s.paths), "PYTHONPATH": str(CORE)},
                          cwd=str(s.paths.root), capture_output=True, text=True, timeout=timeout)
