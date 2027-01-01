"""Nothing that a run started may outlive it, however the run ends, and nothing else may be touched.
Workers are stand-in programs in the real kernel sandbox. Every fixture stops by itself after 90 seconds."""
import json
import os
import re
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from atlas_core import owned, policy, runner as r, vsandbox
from atlas_core.workers import pi
from test_runner import alive, api, env, make_agent, set_yaml, wait_status  # noqa: F401

CORE = Path(__file__).resolve().parents[1] / "core"
# forks twice, leaves the session and the group, clears its environment, and keeps changing a file of the project
STAY = '''
import os, sys, time
def stay(beat, seconds=90):
    if os.fork() == 0:
        os.setsid()
        if os.fork() == 0:
            for n in (0, 1, 2): os.dup2(os.open(os.devnull, os.O_RDWR), n)
            os.execve("/bin/sh", ["/bin/sh", "-c", "i=0; while [ $i -lt %d ]; do echo $$ >> '%s'; sleep 0.1; i=$((i+1)); done" % (seconds * 10, beat)], {"PATH": "/usr/bin:/bin"})
        os._exit(0)
    os.wait()
'''
DONE = 'print(\'{"type":"message_end","message":{"role":"assistant","model":"example-local","stopReason":"stop","content":[{"type":"text","text":"ANSWER"}]}}\'); print(\'{"type":"agent_end","messages":[],"willRetry":false}\', flush=True)\n'


@pytest.fixture
def box(env):
    make_agent("writer", lambda p: (p["permissions"].update(filesystem="workspace_write"), p["execution"].update(max_concurrency=2)))
    env.beat = env.proj / "beat.txt"
    yield env
    for pid in pids(env.beat):                    # only after a failed test
        if alive(pid) and "sleep 0.1" in subprocess.run(["/bin/ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True).stdout:
            os.kill(pid, signal.SIGKILL)


def pids(beat):
    return {int(x) for x in beat.read_text().split()} if beat.exists() else set()


def worker(env, name, end, stay=True):
    """A worker program that leaves a process behind and then ends as told."""
    f = env.fb / name
    extra = 'if sys.argv[1:] == ["--version"]: print("codex-cli 0.179.0"); sys.exit(0)\nif sys.argv[-3:] == ["mcp", "list", "--json"]: print("[]"); sys.exit(0)\nsys.stdin.read()\n' if name == "codex" else ""
    f.write_text(f"#!{'/usr/bin/python3' if name == 'pi' else sys.executable}\nimport sys, time\n{extra}{STAY}\n" + (f"stay({str(env.beat)!r}); time.sleep(1.5)\n" if stay else "") + end)
    f.chmod(0o755)


def cloud(env, leader_exits=False):
    """A cloud harness that starts a detached shell; `leader_exits`: through a command line that ends at once, like `nohup x &`."""
    loop = f"while :; do echo $$ >> '{env.beat}'; sleep 0.1; done"
    argv = ["/bin/sh", "-c", f'nohup /bin/sh -c "$1" & sleep 0.3', "x", loop] if leader_exits else ["/bin/sh", "-c", loop]
    worker(env, "codex", f"""import subprocess
subprocess.Popen({argv!r}, start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); time.sleep(1.5)
print('{{"type":"item.completed","item":{{"type":"agent_message","text":"done"}}}}')""", stay=False)


def go(env, provider="pi-local", **kw):
    more = {"model": "example-local"} if provider == "pi-local" else {}
    return api().run("writer", "x", cwd=str(env.proj), provider=provider, readonly=False, **more, **kw)


def still(beat):
    """Nothing writes any more, and none of the writers runs."""
    size = beat.stat().st_size
    time.sleep(0.5)
    return beat.stat().st_size == size and not any(alive(p) for p in pids(beat))


def until(f, seconds=15):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if v := f():
            return v
        time.sleep(0.05)
    raise AssertionError("did not happen in time")


def record(env, j):
    return json.loads((env.paths.jobs / f"{j['job_id']}.json").read_text())


@pytest.mark.parametrize("end,status", [(DONE, "succeeded"), ("sys.exit(3)", "failed"), ("time.sleep(80)", "timeout")], ids=["normal end", "failure", "timeout"])
def test_a_detached_process_ends_with_its_worker(box, end, status):
    worker(box, "pi", end)
    j = go(box, timeout=12 if status == "timeout" else 40)      # a slow computer needs more than 4 s to start the worker; the worker itself stays 80
    assert j["status"] == status and pids(box.beat) and still(box.beat), j
    assert any(re.match(r"the worker left \d process", n) for n in j["notes"])


def test_cancelling_ends_a_detached_process(box):
    worker(box, "pi", "time.sleep(80)")
    j = go(box, wait=False)
    until(lambda: pids(box.beat))
    assert api().cancel(j["job_id"])["status"] == "cancelled" and still(box.beat)


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGKILL])
def test_a_killed_supervisor_takes_its_run_with_it(box, sig):
    worker(box, "pi", "time.sleep(80)")
    j = go(box, wait=False)
    until(lambda: pids(box.beat))
    rec = record(box, j)
    os.kill(rec["supervisor_pid"], sig)
    assert wait_status(j["job_id"], ("lost",), timeout=15)["status"] == "lost"        # nobody has to ask for the clean-up; this only waits
    assert not alive(rec["pgid"]) and still(box.beat) and not alive(rec["keeper_pid"])


def test_a_killed_foreground_caller_takes_its_run_with_it(box):
    worker(box, "pi", "time.sleep(80)")
    code = f"from atlas_core import runner as r, api; from atlas_core import resolver\nresolver.probe_endpoint = lambda e, path='/health': {{'url': 'x', 'reachable': True, 'http_status': 200}}\n" \
           f"api.run('writer', 'x', cwd={str(box.proj)!r}, provider='pi-local', model='example-local', readonly=False)"
    p = subprocess.Popen([sys.executable, "-c", code], env={**os.environ, "PYTHONPATH": str(CORE)}, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    until(lambda: pids(box.beat) or p.poll() is not None and pytest.fail(p.stderr.read().decode()[-500:]))
    p.kill()
    p.wait()
    until(lambda: not any(alive(x) for x in pids(box.beat)))
    assert still(box.beat)


def test_recovery_when_supervisor_and_keeper_are_both_gone(box):
    worker(box, "pi", "time.sleep(80)")
    j = go(box, wait=False)
    until(lambda: pids(box.beat))
    rec = record(box, j)
    for k in ("keeper_pid", "supervisor_pid"):
        os.kill(rec[k], signal.SIGKILL)
    until(lambda: not alive(rec["supervisor_pid"]) and not alive(rec["keeper_pid"]))
    assert wait_status(j["job_id"], ("lost",), timeout=15)["status"] == "lost"
    assert not alive(rec["pgid"]) and still(box.beat)


def test_the_run_ends_cleanly_when_only_the_keeper_was_killed(box):
    worker(box, "pi", "time.sleep(2)\n" + DONE)
    j = go(box, wait=False)
    until(lambda: pids(box.beat))
    os.kill(record(box, j)["keeper_pid"], signal.SIGKILL)
    assert wait_status(j["job_id"], ("succeeded",), timeout=15)["status"] == "succeeded" and still(box.beat)


def test_other_processes_are_never_touched(box, tmp_path):
    """The owner's own programs, a server, programs in other sandboxes and other runs, some of which look very similar."""
    open_mark, shut = owned.new_mark("run"), owned.new_mark("verify")
    boxed = lambda text: ["/usr/bin/sandbox-exec", "-p", text]
    nap = ["/bin/sleep", "60"]
    others = {
        "plain": nap, "server": [sys.executable, "-m", "http.server", "0", "--bind", "127.0.0.1"],
        "open sandbox": [*boxed("(version 1)(allow default)"), *nap],
        "another worker": [*boxed(f'(version 1)(allow default)(deny mach-lookup (global-name "{open_mark}"))'), *nap],
        "no services at all": [*boxed("(version 1)(allow default)(deny mach-lookup)"), *nap],
        "another check": [*boxed(f'(version 1)(deny default)(allow process*)(allow file-read*)(allow sysctl-read)(allow mach-lookup (global-name "{shut}"))'), *nap]}
    started = {k: subprocess.Popen(v, cwd=box.proj, start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   env={**os.environ, "ATLAS_JOB_ID": "j_0123456789abcdef"}) for k, v in others.items()}
    try:
        time.sleep(0.5)
        worker(box, "pi", DONE)
        assert go(box)["status"] == "succeeded" and still(box.beat)
        box.beat.unlink()
        cloud(box)
        assert go(box, "codex")["status"] == "succeeded" and still(box.beat)
        assert {k: p.poll() for k, p in started.items()} == dict.fromkeys(others)
        assert started["another worker"].pid in owned.Marked(open_mark).pids() and started["another check"].pid in owned.Marked(shut).pids()
        assert len(owned.Marked(open_mark).pids()) == len(owned.Marked(shut).pids()) == 1, "a mark names its own run only"
    finally:
        for p in started.values():
            p.kill()
            p.wait()


def test_unconfirmed_cleanup_is_a_failed_job(box, monkeypatch):
    worker(box, "pi", DONE, stay=False)
    monkeypatch.setattr(owned.Keeper, "end", lambda self: (self.dismiss(), {"ended": 1, "gone": False, "spared": 0})[1])
    j = go(box)
    assert (j["status"], j["error_category"]) == ("failed", "cleanup_failed")


# ---- harnesses with a sandbox of their own: best effort

@pytest.mark.parametrize("leader_exits", [False, True])
def test_a_cloud_harness_leaves_no_child_that_was_seen(box, leader_exits):
    cloud(box, leader_exits)
    j = go(box, "codex")
    assert j["status"] == "succeeded" and pids(box.beat) and still(box.beat) and any("behind" in n for n in j["notes"]), j


def test_a_killed_supervisor_takes_a_cloud_run_with_it(box):
    cloud(box, True)
    (box.fb / "codex").write_text((box.fb / "codex").read_text().replace("time.sleep(1.5)", "time.sleep(60)"))
    j = go(box, "codex", wait=False)
    until(lambda: pids(box.beat))
    time.sleep(0.5)
    os.kill(record(box, j)["supervisor_pid"], signal.SIGKILL)
    assert wait_status(j["job_id"], ("lost",), timeout=15)["status"] == "lost" and still(box.beat)


def test_a_slow_process_list_does_not_stop_the_clean_up(monkeypatch):
    p = subprocess.Popen(["/bin/sleep", "60"], start_new_session=True)
    real, calls = subprocess.run, []

    def slow(*a, **k):
        calls.append(a)
        if len(calls) % 2:
            raise subprocess.TimeoutExpired("ps", 10)
        return real(*a, **k)
    monkeypatch.setattr(owned.subprocess, "run", slow)
    assert owned.Followed(p.pid, owned._table()[p.pid][2]).kill() == (1, True) and p.wait(5) == -signal.SIGKILL


def test_the_background_service_of_a_harness_and_nested_runs_are_spared(tmp_path):
    f = tmp_path / "harness"
    f.symlink_to("/bin/sleep")
    svc = subprocess.run(["/bin/sh", "-c", f"set -m; {f} 60 >/dev/null 2>&1 & echo $!"], capture_output=True, text=True, start_new_session=True)
    svc = int(svc.stdout)
    root, nested = (subprocess.Popen(["/bin/sleep", "60"], start_new_session=True) for _ in range(2))
    try:
        start = owned._table()
        w = owned.Followed(root.pid, start[root.pid][2], harness=str(f), others=lambda: {nested.pid})
        w.seen.update({p: start[p][2] for p in (svc, nested.pid)})
        n, gone = w.kill()
        assert (n, gone, w.spared) == (1, True, {svc}) and root.wait(5) and nested.poll() is None and alive(svc)
        w.seen = {nested.pid: "Thu Jan 1 00:00:00 1970"}                         # the number was reused by another program
        w.others = lambda: set()
        assert w.kill() == (0, True) and nested.poll() is None
    finally:
        for p in (root, nested):
            p.kill()
            p.wait()
        os.kill(svc, signal.SIGKILL)


# ---- commands and checks

def test_a_killed_host_takes_the_command_with_it(box, tmp_path):
    (tmp_path / "ev").mkdir()
    beat = tmp_path / "ev" / "beat.txt"
    (box.proj / "t.py").write_text(STAY + f"stay({str(beat)!r}); time.sleep(80)\n")
    code = textwrap.dedent(f'''\
        from pathlib import Path
        from atlas_core import vsandbox
        cap = vsandbox.capability(vsandbox.load_capabilities(Path({str(box.paths.sandbox)!r})), "python")
        vsandbox.run(["python3", "-B", "t.py"], cap=cap, project_root={str(box.proj)!r}, evidence_dir=Path({str(tmp_path / "ev")!r}))''')
    p = subprocess.Popen([sys.executable, "-c", code], env={**os.environ, "PYTHONPATH": str(CORE)}, stderr=subprocess.PIPE)
    until(lambda: pids(beat) or p.poll() is not None and pytest.fail(p.stderr.read().decode()[-500:]))
    p.kill()
    p.wait()
    until(lambda: not any(alive(x) for x in pids(beat)))
    assert still(beat)


# ---- projects inside projects: the kernel knows the same rules as the refusal

def test_the_worker_sandbox_closes_nested_projects_by_itself(env, tmp_path):
    """The rules without the refusal that comes first: a fault in one must not open the other."""
    for d in ("never", "ro/sub", "agents", "policy", "mine", "deep/er/ro"):
        (env.proj / d).mkdir(parents=True)
        (env.proj / d / "f.txt").write_text("original")
    entry = lambda d, **k: {"id": d.replace("/", "-"), "path": str(env.proj / d), **{"access": "write", **k}}
    set_yaml(env.paths.config / "projects.yaml", lambda x: x.update(projects=[{"id": "outer", "path": str(env.proj), "access": "write"}, entry("never", access="never"), entry("ro", access="read_only"), entry("agents", agents=["other"]),
             entry("policy", worker_policy={"mode": "fixed_worker", "provider": "codex"}), entry("mine", agents=["writer"]), entry("deep/er/ro", access="read_only")]))
    ask = dict(agent="writer", provider="pi-local", model="example-local")
    inside = policy.worker_closed_inside(env.paths, env.proj, **ask)
    assert {k: {p.name for p in v} for k, v in inside.items()} == {"closed": {"never", "agents", "policy"}, "read_only": {"ro"}}
    assert policy.nested_refusal(env.paths, env.proj, **ask, need_write=True, sandboxed=True)
    job, ad = tmp_path / "job", tmp_path / "ad"
    job.mkdir(); ad.mkdir()
    argv = pi.build("/bin/sh", model="m", write=True, fs="workspace_write", job_dir=job, cwd=env.proj, paths=env.paths, agent_dir=ad,
                          endpoint="http://127.0.0.1:9/v1", child_path="/usr/bin:/bin", inside=inside)
    sh = lambda c: subprocess.run([*argv[:argv.index("/bin/sh")], "/bin/sh", "-c", c], cwd=env.proj, capture_output=True, text=True, timeout=20)
    can = lambda c: sh(c).returncode == 0
    assert can("echo x > ok.txt") and can("echo x > mine/f.txt") and can("cat mine/f.txt") and can("cat ro/sub/f.txt") and can("cat deep/er/ro/f.txt")
    for d in ("never", "agents", "policy"):
        assert not can(f"cat {d}/f.txt") and not can(f"cat {d.upper()}/f.txt") and not can(f"echo x > {d}/new.txt") and not can(f"mv {d} moved")
    for d in ("ro/sub", "deep/er/ro"):
        assert not can(f"echo x > {d}/f.txt") and not can(f"rm {d}/f.txt") and not can(f"echo x > {d.upper()}/new.txt")
    for c in ("mv ro moved", "mv deep moved", "mv deep/er moved", "ln -s ro/sub way && echo x > way/f.txt", "ln ro/sub/f.txt hard && echo x > hard"):
        assert not can(c), c
    assert all((env.proj / d / "f.txt").read_text() == "original" for d in ("never", "ro/sub", "agents", "policy", "deep/er/ro"))


def test_protected_places_inside_the_project_cannot_be_read(env, tmp_path, monkeypatch):
    """Checked with the shipped profile alone, for a project that contains the owner's home and the Atlas home."""
    home = env.proj / "home"
    atl = env.paths.root
    monkeypatch.setattr(Path, "home", lambda: home)
    set_yaml(env.paths.config / "policy.yaml", lambda d: d.update(protected_paths=[str(env.proj / "guarded")]))
    job, ad = atl / "state/jobs/j_1", atl / "state/pi-agent"
    shut = [home / x for x in (".ssh/id", ".aws/credentials", ".netrc", ".claude/.credentials.json", ".codex/auth.json", "Library/Keychains/x")]
    shut += [env.proj / "guarded/x", atl / "state/other", atl / "logs/x", atl / "backups/x"]
    ok = [env.proj / "src/x", job / "x", ad / "x"]
    for f in shut + ok:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("synthetic")
    argv = pi.build("/bin/sh", model="m", write=False, fs="read_only", job_dir=job, cwd=os.path.commonpath([env.proj, atl]), paths=env.paths, agent_dir=ad,
                          endpoint="http://127.0.0.1:9/v1", child_path="/usr/bin:/bin")
    reads = lambda f: subprocess.run([*argv[:argv.index("/bin/sh")], "/bin/cat", str(f)], capture_output=True, timeout=20).returncode == 0
    assert [f for f in shut if reads(f)] == [] and [f for f in ok if not reads(f)] == []


@pytest.mark.parametrize("inner,write,reason", [({"access": "never"}, False, "access is never"), ({"access": "read_only"}, True, "access is read_only"), ({"access": "read_only"}, False, None),
                                                ({"access": "write", "agents": ["other"]}, False, "agents list"), ({"access": "write"}, True, None)])
def test_a_local_worker_gets_the_same_refusal_as_a_cloud_worker(box, inner, write, reason):
    (box.proj / "inner").mkdir()
    set_yaml(box.paths.config / "projects.yaml", lambda d: d.update(projects=[{"id": "outer", "path": str(box.proj), "access": "write"}, {"id": "inner", "path": str(box.proj / "inner"), **inner}]))
    worker(box, "pi", DONE, stay=False)
    worker(box, "codex", 'print(\'{"type":"item.completed","item":{"type":"agent_message","text":"done"}}\')', stay=False)
    for provider in ("pi-local", "codex"):
        more = {"model": "example-local"} if provider == "pi-local" else {}
        run = lambda: api().run("writer", "x", cwd=str(box.proj), provider=provider, readonly=not write, **more)
        if reason is None:
            assert run()["status"] == "succeeded"
            continue
        with pytest.raises(api().AtlasError) as e:
            run()
        assert e.value.code == "workspace_unauthorized" and reason in str(e.value)
