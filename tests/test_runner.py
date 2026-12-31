"""Resolver + runner: precedence, refusals, limits, jobs, results, redaction, load.

All provider binaries are FAKES on PATH (never real claude/codex/agy/pi), the
llama endpoint probe is stubbed (the real server is never contacted), and the
pi-local key is a dummy file in tmp. pi-local runs go through the real
/usr/bin/sandbox-exec with config/sandbox/local-worker.sb around a fake `pi`.
"""
import json
import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from atlas_core import coordination, platforms
from atlas_core.workers import codex, pi

FAKE = textwrap.dedent('''\
    #!{python}
    import json, os, signal, subprocess, sys, time
    here = os.path.dirname(os.path.abspath(__file__))
    name = os.path.basename(sys.argv[0])
    try:
        mode = json.load(open(os.path.join(here, "mode.json"))).get(name, "ok")
    except OSError:
        mode = "leak_key" if name == "pi" else "ok"
    if name == "codex" and sys.argv[1:] == ["--version"]:
        print(mode if mode.startswith("codex") else "codex-cli 0.179.0")
        sys.exit(0)
    if name == "codex" and sys.argv[-3:] == ["mcp", "list", "--json"]:      # answers like the real one: servers from a file, minus those switched off
        if mode == "no_list":
            sys.exit("unknown command")
        try:
            names = json.load(open(os.path.join(here, "codex-servers.json")))
        except OSError:
            names = []
        print(json.dumps([{{"name": n, "enabled": f"mcp_servers.{{n}}.enabled=false" not in sys.argv or n == "stubborn"}} for n in names]))
        sys.exit(0)
    if name == "codex" and sys.argv[1:2] == ["sandbox"]:        # one command in Codex's own sandbox: `leaky` lets it read outside, `leaky-write` write, `unrelated-fail` exits nonzero without denial
        if sys.argv[-1] == "/usr/bin/true" or mode == "leaky" or (mode == "leaky-write" and "/usr/bin/touch" in sys.argv):
            sys.exit(0)
        if mode == "unrelated-fail":
            print("cat: No such file or directory", file=sys.stderr)
            sys.exit(1)
        print("Operation not permitted", file=sys.stderr)
        sys.exit(1)
    data = "" if sys.stdin is None or sys.stdin.isatty() else sys.stdin.read()
    probe = {{}}
    if name == "pi":
        state = os.path.dirname(os.environ.get("PI_CODING_AGENT_DIR", "/nonexistent"))
        try:
            os.listdir(os.path.join(state, "jobs"))
            probe["state_jobs_list"] = "allowed"
        except OSError as e:
            probe["state_jobs_list"] = "denied:" + e.__class__.__name__
        try:
            open(os.path.join(os.path.dirname(state), "config", "worker-write-probe"), "w").close()
            probe["config_write"] = "allowed"
        except OSError as e:
            probe["config_write"] = "denied:" + e.__class__.__name__
    rec_dir = here
    if name == "pi":   # kernel-sandboxed: only its job-private TMPDIR is writable
        rec_dir = os.environ.get("TMPDIR", here)
    with open(os.path.join(rec_dir, "call-" + name + ".json"), "w") as fh:
        json.dump({{"argv": sys.argv, "env": dict(os.environ), "stdin": data, "cwd": os.getcwd(), "probe": probe}}, fh)
    text = "FAKE_RESULT from " + name
    if mode == "secret":
        text += " leaked ATLAS_DUMMY_SECRET_xyz789 here"
    if mode == "leak_key":
        text += " key=" + os.environ.get("ATLAS_LOCAL_LLM_KEY", "")
    if mode == "big":
        text = "A" * 10000
    if mode == "hang":
        g = subprocess.Popen([sys.executable, "-c",
            "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(300)"])
        open(os.path.join(here, "grandchild.pid"), "w").write(str(g.pid))
        time.sleep(300)
    if mode == "auth_fail":
        print("Error: 401 Unauthorized - please run login", file=sys.stderr)
        sys.exit(1)
    if name == "claude":
        print(json.dumps({{"type": "result", "subtype": "success", "is_error": False, "result": text,
                          "modelUsage": {{"claude-opus-test": {{"inputTokens": 3}}}}}}))
    elif name == "codex":
        print(json.dumps({{"type": "thread.started", "thread_id": "t"}}))
        print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": text}}}}))
        print(json.dumps({{"type": "turn.completed", "usage": {{}}}}))
    elif name == "agy":
        print(json.dumps({{"result": text, "model": "gemini-test"}}))
    elif name == "pi":
        print(json.dumps({{"type": "session", "version": 3, "id": "s"}}))
        print(json.dumps({{"type": "message_end", "message": {{"role": "assistant", "model": "example-local",
              "provider": "atlas-local", "stopReason": "stop", "content": [{{"type": "text", "text": text}}]}}}}))
        print(json.dumps({{"type": "agent_end", "messages": [], "willRetry": False}}))
        print(json.dumps({{"type": "agent_settled"}}))
''')


def api():
    from atlas_core import api as a
    return a


def runner():
    from atlas_core import runner as r
    return r


def set_yaml(path: Path, fn):
    d = yaml.safe_load(path.read_text())
    fn(d)
    path.write_text(yaml.safe_dump(d, sort_keys=False))


def set_mode(env, **modes):
    (env.fb / "mode.json").write_text(json.dumps(modes))


def last_call(env, name):
    if name == "pi":
        recs = sorted(env.paths.jobs.glob("j_*/tmp/call-pi.json"), key=lambda f: f.stat().st_mtime)
        return json.loads(recs[-1].read_text())
    return json.loads((env.fb / f"call-{name}.json").read_text())


def code_of(excinfo):
    return excinfo.value.code


@pytest.fixture
def env(atlas_env, tmp_path, monkeypatch):
    from atlas_core import resolver, runner as r
    fb = tmp_path / "fakebin"
    fb.mkdir()
    for n in ("claude", "codex", "agy", "pi"):
        f = fb / n
        f.write_text(FAKE.format(python="/usr/bin/python3" if n == "pi" else sys.executable))
        f.chmod(0o755)
    monkeypatch.setenv("PATH", os.pathsep.join([str(fb), *([os.environ["PATH"]] if os.name == "nt" else ["/usr/bin", "/bin", "/usr/sbin", "/sbin"])]))
    monkeypatch.delenv("CLAUDECODE", raising=False)
    monkeypatch.setenv("UNRELATED_TOKEN", "ATLAS_DUMMY_SECRET_parentenv")
    dirs = {k: (tmp_path / k) for k in ("proj", "ro", "nev", "elsewhere")}
    for d in dirs.values():
        d.mkdir()
    set_yaml(atlas_env.config / "projects.yaml", lambda d: d.update(projects=[
        {"id": "proj", "path": str(dirs["proj"]), "access": "write"},
        {"id": "ro", "path": str(dirs["ro"]), "access": "read_only"},
        {"id": "nev", "path": str(dirs["nev"]), "access": "never"}]))

    key = tmp_path / "dummy.key"
    key.write_text("plainlocalkeyvalue4242\n")

    def prov(d):
        d["providers"]["codex"]["delegation_authorized"] = True
        d["providers"]["claude"]["delegation_authorized"] = True
        d["providers"]["pi-local"]["api_key_ref"] = f"file:{key}"   # dummy secret, disposable path
    set_yaml(atlas_env.config / "providers.yaml", prov)
    monkeypatch.setattr(r.owned, "GRACE", 0.5)
    monkeypatch.setattr(resolver, "probe_endpoint",
                        lambda e, path="/health": {"url": "http://stub/health", "reachable": True, "http_status": 200})
    return SimpleNamespace(paths=atlas_env, fb=fb, tmp=tmp_path, **dirs)


def make_agent(slug, mutate=None, activate=True):
    a = api()
    a.create_draft(slug, description="A synthetic test specialist.")
    if mutate:
        f = a.P().staging / "agents" / slug / "profile.yaml"
        d = yaml.safe_load(f.read_text())
        mutate(d)
        f.write_text(yaml.safe_dump(d))
    plan = a.stage_agent(slug, activate=activate)
    a.apply_change(plan["id"], channel="gui")


def pin(provider, model, **ex):
    def f(d):
        d["execution"].update(provider=provider, model=model, **ex)
    return f


def wait_status(job_id, statuses, timeout=15):
    deadline = time.time() + timeout
    while time.time() < deadline:
        j = api().job(job_id)
        if j["status"] in statuses:
            return j
        time.sleep(0.1)
    raise AssertionError(f"job {job_id} never reached {statuses}: {api().job(job_id)}")


def alive(pid):
    if platforms.WINDOWS:
        return platforms.alive(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # a reaped-later zombie counts as dead
    out = subprocess.run(["/bin/ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(out) and not out.startswith("Z")


# ----------------------------------------------------------------- models

def test_list_models_has_no_default_and_live_facts(env):
    set_yaml(env.paths.config / "providers.yaml", lambda d: d["providers"]["pi-local"]["models"][0].update(status="inferred"))
    rows = api().list_models()
    assert rows and all(r["global_default_model"] is None for r in rows)
    pi = [r for r in rows if r["provider"] == "pi-local"]
    assert [r["model"] for r in pi] == ["example-local"]          # no 'inherit' row for pi-local
    assert pi[0]["live"]["endpoint_reachable"] is True and pi[0]["status"] == "inferred"
    assert all(r["live"]["binary_present"] for r in rows)  # fakes on PATH
    codex = {r["model"]: r for r in rows if r["provider"] == "codex"}
    assert codex["inherit"]["status"] == "unverified" and codex["inherit"]["delegation_authorized"] is True


# ------------------------------------------------------------- precedence

def test_explicit_override_beats_pin_and_caller(env):
    make_agent("fixture-pin", pin("codex", "example-cloud"))
    r = api().resolve(agent="fixture-pin", provider="claude", model="opus", caller="codex")
    assert r["ok"] and (r["provider"], r["model"]) == ("claude", "opus")
    assert r["provider_source"] == r["model_source"] == "explicit"
    r = api().resolve(agent="fixture-pin", caller="claude")
    assert (r["provider"], r["model"], r["provider_source"]) == ("codex", "example-cloud", "agent_pin")
    r = api().resolve(caller="codex")
    assert (r["provider"], r["model"], r["model_source"]) == ("codex", "inherit", "inherit")


def test_agent_forbids_override(env):
    make_agent("fixture-lock", pin("codex", "example-cloud", allow_provider_override=False, allow_model_override=False))
    r = api().resolve(agent="fixture-lock", provider="claude", caller="codex")
    assert not r["ok"] and r["errors"][0]["code"] == "override_forbidden"
    r = api().resolve(agent="fixture-lock", model="other", caller="codex")
    assert not r["ok"] and r["errors"][0]["code"] == "override_forbidden"
    assert api().resolve(agent="fixture-lock", provider="codex", model="example-cloud")["ok"]


def test_unknown_provider_model_and_allowlist_refused(env):
    assert api().resolve(provider="nope")["errors"][0]["code"] == "unknown_provider"
    assert api().resolve(provider="codex", model="gpt-0")["errors"][0]["code"] == "unknown_model"
    assert api().resolve(provider="pi-local", model="llama-other")["errors"][0]["code"] == "unknown_model"
    r = api().resolve(provider="pi-local", model="local-alias")      # alias -> canonical id
    assert r["ok"] and r["model"] == "example-local"


def test_caller_unknown_and_pi_inherit_requires_model(env):
    r = api().resolve()
    assert not r["ok"] and r["errors"][0]["code"] == "caller_unknown"
    assert api().resolve(caller="opencode")["errors"][0]["code"] == "caller_unknown"
    with pytest.raises(Exception) as ei:
        api().run(None, "do x", cwd=str(env.proj))
    assert code_of(ei) == "caller_unknown"
    r = api().resolve(caller="pi")
    assert not r["ok"] and r["errors"][0]["code"] == "model_required" and "own default provider" in r["errors"][0]["message"]
    r = api().resolve(caller="pi", model="example-local")
    assert r["ok"] and (r["provider"], r["model"]) == ("pi-local", "example-local")


def test_capability_checks(env):
    make_agent("fixture-local", lambda d: d.update(requirements=["local_only"]))
    r = api().resolve(agent="fixture-local", caller="codex")
    assert r["errors"][0]["code"] == "capability_mismatch"
    make_agent("fixture-vis", lambda d: d.update(requirements=["vision"]))
    r = api().resolve(agent="fixture-vis", caller="codex")
    assert r["ok"] and any(c["status"] == "unverified" for c in r["checks"])


# ------------------------------------------------------------------- run

def test_inherit_passes_no_model_flag_and_minimal_env(env):
    res = api().run(None, "summarise TASKMARK_inherit", cwd=str(env.proj), caller="codex")
    assert res["status"] == "succeeded", res
    call = last_call(env, "codex")
    assert "-m" not in call["argv"] and "--model" not in call["argv"]
    assert call["argv"][call["argv"].index("-s") + 1] == "read-only"
    assert "--dangerously-bypass-approvals-and-sandbox" not in call["argv"] and "danger-full-access" not in call["argv"]
    assert "TASKMARK_inherit" in call["stdin"] and "READ-ONLY TASK" in call["stdin"]
    assert call["env"]["ATLAS_DELEGATION_DEPTH"] == "1"
    assert "UNRELATED_TOKEN" not in call["env"]
    assert res["requested_model"] == "inherit" and res["observed_model"] is None
    assert res["model_verification"].startswith("unverified (inherited")
    assert res["result"]["compact"] == "FAKE_RESULT from codex" and not res["result"]["truncated"]
    res = api().run(None, "x", cwd=str(env.proj), caller="codex", model="example-cloud")
    call = last_call(env, "codex")
    assert call["argv"][call["argv"].index("-m") + 1] == "example-cloud"
    assert res["model_verification"] == "unverified (cli omits model id; requested example-cloud)"


def test_unauthorized_provider_refused(env):
    set_yaml(env.paths.config / "providers.yaml",
             lambda d: d["providers"]["codex"].update(delegation_authorized=False))
    with pytest.raises(Exception) as ei:
        api().run(None, "x", cwd=str(env.proj), provider="codex")
    assert code_of(ei) == "delegation_unauthorized"
    assert not (env.fb / "call-codex.json").exists()


@pytest.mark.parametrize("allowed", [True, False])
@pytest.mark.parametrize("pid", ["claude", "codex", "antigravity", "pi-local"])
def test_what_doctor_and_resolve_say_is_what_a_run_does(env, pid, allowed, monkeypatch):
    from atlas_core import config, resolver
    from atlas_core import api as front
    set_yaml(env.paths.config / "providers.yaml", lambda d: d["providers"][pid].update(delegation_authorized=allowed))
    prov = config.providers(env.paths)[pid]
    model = (prov.get("models") or [{}])[0].get("id")
    said = front.resolve(provider=pid, model=model, cwd=str(env.proj))["delegation"]
    row = next(m for m in front.list_models() if m["provider"] == pid)["delegation"]
    doctor = {c["check"]: c for c in front.system_checks()}
    listed = doctor["providers"]["detail"].partition("may run delegated work: ")[2].split(", ")
    try:
        code = front.run(None, "x", cwd=str(env.proj), provider=pid, model=model)["status"]
    except front.AtlasError as e:
        code = e.code
    refusals = {"delegation_unauthorized", "isolation_unavailable", "provider_unavailable"}
    assert said["eligible"] == row["eligible"] == (pid in listed) == (code not in refusals), (said, row, listed, code)
    if not said["eligible"]:
        assert code in {b["code"] for b in said["blockers"]} and all(b["reason"] for b in said["blockers"])
    if allowed and not said["eligible"]:
        assert "delegated runs are refused" in doctor[f"provider {pid}"]["detail"]


def test_an_old_codex_is_not_called_ready(env, monkeypatch):
    from atlas_core import api as front
    old = env.tmp / "old"
    old.mkdir()
    (old / "codex").write_text("#!/bin/sh\necho codex-cli 0.168.2\n")
    (old / "codex").chmod(0o755)
    monkeypatch.setenv("PATH", f"{old}:{os.environ['PATH']}")
    said = front.resolve(provider="codex", cwd=str(env.proj))["delegation"]
    assert said["blockers"][0]["code"] == "isolation_unavailable" and "0.168.2" in said["blockers"][0]["reason"]
    assert "0.168.2" in {c["check"]: c["detail"] for c in front.system_checks()}["provider codex"]


def test_resolve_names_an_error_as_the_reason_against_a_run(env):
    r = api().resolve(provider="codex", model="no-such-model", cwd=str(env.proj))
    assert r["ok"] is False and r["delegation"]["eligible"] is False and r["delegation"]["blockers"]
    assert "delegation" not in api().resolve(provider="codex", cwd=str(env.proj), mode="load")


def test_isolation_refusal_and_owner_override(env):
    with pytest.raises(Exception) as ei:
        api().run(None, "x", cwd=str(env.proj), caller="claude")
    assert code_of(ei) == "isolation_unavailable"
    set_yaml(env.paths.config / "policy.yaml", lambda d: d.update(allow_unsandboxed_cloud_runs=True))
    with pytest.raises(Exception) as ei:                       # looser than shipped: ignored until approved
        api().run(None, "x", cwd=str(env.proj), caller="claude")
    assert code_of(ei) == "isolation_unavailable"
    plan = api().stage_policy_approval()
    with pytest.raises(Exception) as ei:
        api().apply_change(plan["id"], channel="mcp", reviewed_id=plan["id"])
    assert code_of(ei) == "approval_required"
    api().apply_change(plan["id"], channel="gui", reviewed_id=plan["id"])
    res = api().run(None, "x", cwd=str(env.proj), caller="claude")
    assert res["status"] == "succeeded" and res["observed_model"] == "claude-opus-test"
    argv = last_call(env, "claude")["argv"]
    assert "--dangerously-skip-permissions" not in argv and "bypassPermissions" not in argv
    assert argv[argv.index("--permission-mode") + 1] == "dontAsk"
    assert argv[argv.index("--tools") + 1] == ""          # ad-hoc profile: no tools
    assert "--model" not in argv and "--strict-mcp-config" in argv


def test_workspace_authorization(env):
    for cwd, code in ((env.elsewhere, "workspace_unauthorized"), (env.nev, "workspace_unauthorized")):
        with pytest.raises(Exception) as ei:
            api().run(None, "x", cwd=str(cwd), caller="codex")
        assert code_of(ei) == code
    prot = env.paths.home / ".ssh"
    prot.mkdir()
    with pytest.raises(Exception) as ei:
        api().run(None, "x", cwd=str(prot), caller="codex")
    assert "protected" in str(ei.value)
    make_agent("fixture-w", lambda d: d.update(permissions={**d["permissions"], "filesystem": "workspace_write"},
                                               requirements=["filesystem_write"]))
    with pytest.raises(Exception) as ei:
        api().run("fixture-w", "x", cwd=str(env.ro), caller="codex", readonly=False)
    assert code_of(ei) == "workspace_unauthorized"
    assert api().run("fixture-w", "x", cwd=str(env.ro), caller="codex", readonly=True)["status"] == "succeeded"
    res = api().run("fixture-w", "x", cwd=str(env.proj), caller="codex", readonly=False)
    argv = last_call(env, "codex")["argv"]
    assert res["write"] is True and argv[argv.index("-s") + 1] == "workspace-write"


def test_depth_limit(env, monkeypatch):
    monkeypatch.setenv("ATLAS_DELEGATION_DEPTH", "1")
    with pytest.raises(Exception) as ei:
        api().run(None, "x", cwd=str(env.proj), caller="codex")
    assert code_of(ei) == "depth_exceeded"


def test_timeout_kills_process_group_including_grandchild(env):
    set_mode(env, codex="hang")
    t0 = time.time()
    res = api().run(None, "x", cwd=str(env.proj), caller="codex", timeout=1)
    assert res["status"] == "timeout" and res["error_category"] == "timeout"
    assert time.time() - t0 < 10
    gpid = int((env.fb / "grandchild.pid").read_text())
    time.sleep(0.3)
    assert not alive(gpid), "grandchild (ignores SIGTERM) must be SIGKILLed with the group"


def test_concurrency_cap_and_cancel_owned_job(env):
    set_mode(env, codex="hang")
    first = api().run(None, "x", cwd=str(env.proj), caller="codex", wait=False)
    j = wait_status(first["job_id"], ("running",))
    for _ in range(50):
        if j.get("pgid") and (env.fb / "grandchild.pid").exists():
            break
        time.sleep(0.1)
        j = api().job(first["job_id"])
    assert j.get("pgid") and (env.fb / "grandchild.pid").exists(), "hang fixture did not spawn grandchild in time"
    with pytest.raises(Exception) as ei:
        api().run(None, "y", cwd=str(env.proj), caller="codex")
    assert code_of(ei) == "concurrency_limit"
    c = api().cancel(first["job_id"])
    assert c["cancelled"] and c["not_cancelled"] == []
    final = wait_status(first["job_id"], ("cancelled",))
    assert final["error_category"] == "cancelled"
    assert not alive(j["pgid"])
    gpid = int((env.fb / "grandchild.pid").read_text())
    time.sleep(0.3)
    assert not alive(gpid)
    set_mode(env, codex="ok")
    assert api().run(None, "z", cwd=str(env.proj), caller="codex")["status"] == "succeeded"   # slot released
    assert api().cancel(first["job_id"])["cancelled"] is False                                  # already finished


def test_cancel_refuses_when_start_time_does_not_match(env):
    from atlas_core.fsutil import write_json
    p = subprocess.Popen(["/bin/sleep", "60"], start_new_session=True)
    try:
        jid = "j_" + "a" * 16
        write_json(env.paths.jobs / f"{jid}.json", {"job_id": jid, "status": "running", "pid": p.pid,
                                                   "pgid": p.pid, "start_time": "Thu Jan  1 00:00:00 1970",
                                                   "created_at": "2026-01-01T00:00:00+00:00"})
        c = api().cancel(jid)
        assert c["cancelled"] is False and "start time" in c["not_cancelled"][0]["reason"]
        assert p.poll() is None, "a process Atlas cannot prove it owns must not be signalled"
    finally:
        p.kill()
        p.wait()


def test_result_handles_traversal_and_ttl(env):
    set_mode(env, codex="big")
    res = api().run(None, "x", cwd=str(env.proj), caller="codex")
    r = res["result"]
    assert r["truncated"] and len(r["compact"]) == 4000 and r["bytes"] == 10000
    got = api().result(r["handle"], offset=9000, limit=5000)
    assert got["returned_bytes"] == 1000 and got["eof"] and got["next_offset"] is None
    for bad in ("../../etc/passwd", "r_../x", "r_" + "g" * 32, "", "r_" + "0" * 31):
        with pytest.raises(Exception) as ei:
            api().result(bad)
        assert code_of(ei) == "invalid_handle"
    with pytest.raises(Exception) as ei:
        api().result("r_" + "0" * 32)
    assert code_of(ei) == "not_found"
    meta = env.paths.results / f"{r['handle']}.json"
    d = json.loads(meta.read_text())
    d["expires_at"] = "2000-01-01T00:00:00+00:00"
    meta.write_text(json.dumps(d))
    with pytest.raises(Exception) as ei:
        api().result(r["handle"])
    assert code_of(ei) == "expired"
    assert not list(env.paths.results.glob(f"{r['handle']}*"))
    assert oct((env.paths.results).stat().st_mode & 0o777) == "0o700"


def test_redaction_and_task_text_never_logged(env):
    set_mode(env, codex="secret")
    res = api().run(None, "please handle TASKMARK_93817 carefully", cwd=str(env.proj), caller="codex")
    assert "ATLAS_DUMMY_SECRET" not in json.dumps(res) and "[REDACTED]" in res["result"]["compact"]
    for f in env.paths.results.iterdir():
        assert "ATLAS_DUMMY_SECRET_xyz789" not in f.read_text()
        assert oct(f.stat().st_mode & 0o777) == "0o600"
    logs = "".join(f.read_text() for f in env.paths.logs.glob("*.ndjson"))
    assert "TASKMARK_93817" not in logs and "FAKE_RESULT" not in logs and "ATLAS_DUMMY_SECRET" not in logs
    ev = [json.loads(l) for l in logs.splitlines() if '"run.finished"' in l][-1]
    assert ev["requested_model"] == "inherit" and ev["account_mode"] == "subscription (native CLI login)"
    assert ev["status"] == "succeeded" and "duration_s" in ev
    rec = json.loads((env.paths.jobs / f"{res['job_id']}.json").read_text())
    assert "TASKMARK_93817" not in json.dumps(rec["argv"])


def test_auth_failure_is_an_error_not_a_fallback(env):
    set_mode(env, codex="auth_fail")
    res = api().run(None, "x", cwd=str(env.proj), caller="codex")
    assert res["status"] == "failed" and res["error_category"] == "auth" and res["provider"] == "codex"


def test_pi_local_runs_in_kernel_sandbox_with_key_only_in_env(env):
    set_mode(env, pi="leak_key")
    res = api().run(None, "inspect TASKMARK_pi", cwd=str(env.proj), provider="pi-local", model="example-local")
    assert res["status"] == "succeeded", res
    call = last_call(env, "pi")
    argv = call["argv"]
    assert argv[argv.index("--provider") + 1] == "atlas-local" and argv[argv.index("--model") + 1] == "example-local"
    assert "--no-tools" in argv and "--tools" not in argv          # ad-hoc profile: no tools
    assert "--no-session" in argv and "--offline" in argv and argv[-1].endswith("TASKMARK_pi")
    assert call["env"]["ATLAS_LOCAL_LLM_KEY"] == "plainlocalkeyvalue4242"
    assert call["env"]["PI_CODING_AGENT_DIR"].endswith("state/pi-agent")
    assert call["probe"]["state_jobs_list"].startswith("denied"), call["probe"]
    assert call["probe"]["config_write"].startswith("denied"), call["probe"]
    rec = json.loads((env.paths.jobs / f"{res['job_id']}.json").read_text())
    assert rec["argv"][0] == "/usr/bin/sandbox-exec" and "TASKMARK_pi" not in json.dumps(rec["argv"])
    assert res["observed_model"] == "example-local" and res["account_mode"] == "local"
    everything = json.dumps(res) + json.dumps(rec) + "".join(
        f.read_text() for d in (env.paths.results, env.paths.logs) for f in d.iterdir() if f.is_file())
    assert "plainlocalkeyvalue4242" not in everything
    models = json.loads((env.paths.state / "pi-agent" / "models.json").read_text())
    assert models["providers"]["atlas-local"]["apiKey"] == "$ATLAS_LOCAL_LLM_KEY"
    with pytest.raises(Exception) as ei:
        api().run(None, "x", cwd=str(env.proj), provider="pi-local", model="other")
    assert code_of(ei) == "unknown_model"


def test_pi_local_endpoint_down_is_refused(env, monkeypatch):
    from atlas_core import resolver
    monkeypatch.setattr(resolver, "probe_endpoint", lambda e, path="/health": {"url": "http://stub/health", "reachable": False})
    with pytest.raises(Exception) as ei:
        api().run(None, "x", cwd=str(env.proj), provider="pi-local", model="example-local")
    assert code_of(ei) == "provider_unavailable"


# ------------------------------------------------------------------ load

def test_load_active_vs_draft_vs_modified(env):
    from conftest import write_skill
    write_skill(env.paths.global_skills, "fixture-skill", "Helps with fixtures.")
    make_agent("fixture-load", lambda d: d.update(skills=["fixture-skill"]))
    out = api().load_agent("fixture-load")
    assert out["mode"] == "load" and "no second model call" in out["note"]
    assert out["instructions"].strip()
    sk = out["skills"][0]
    assert sk["name"] == "fixture-skill" and sk["description"] == "Helps with fixtures." and "content" not in sk
    assert sk["path"].endswith("SKILL.md")
    assert out["permissions"]["filesystem"] == "read_only"
    api().create_draft("fixture-draft", description="draft only")
    with pytest.raises(Exception) as ei:
        api().load_agent("fixture-draft")
    assert code_of(ei) == "not_invokable"
    (env.paths.agents / "fixture-load" / "AGENT.md").write_text("tampered\n")
    with pytest.raises(Exception) as ei:
        api().load_agent("fixture-load")
    assert code_of(ei) == "not_invokable"
    with pytest.raises(Exception) as ei:
        api().run("fixture-load", "x", cwd=str(env.proj), caller="codex")
    assert code_of(ei) == "not_invokable"
    kinds = [json.loads(l)["kind"] for f in env.paths.logs.glob("*.ndjson") for l in f.read_text().splitlines()]
    assert "agent.load" in kinds


def test_agent_run_passes_instructions_and_pinned_model(env):
    make_agent("fixture-run", pin("codex", "example-cloud"))
    res = api().run("fixture-run", "TASKMARK_agent", cwd=str(env.proj), caller="claude")
    assert res["status"] == "succeeded" and res["provider"] == "codex" and res["requested_model"] == "example-cloud"
    call = last_call(env, "codex")
    agent_md = (env.paths.agents / "fixture-run" / "AGENT.md").read_text().strip()
    assert agent_md.splitlines()[0] in call["stdin"] and "TASKMARK_agent" in call["stdin"]
    assert call["argv"][call["argv"].index("-m") + 1] == "example-cloud"
    jobs = api().list_jobs()
    assert jobs[0]["job_id"] == res["job_id"] and "argv" not in jobs[0]


def test_load_event_records_caller_and_project_for_attribution(env, tmp_path):
    make_agent("fixture-attr")
    out = api().load_agent("fixture-attr", caller="codex", cwd=str(env.proj))
    assert out["mode"] == "load" and out["instructions"].strip()          # return shape unchanged
    api().load_agent("fixture-attr")                                       # legacy call still works
    api().load_agent("fixture-attr", caller="pi", cwd=str(tmp_path))         # outside any project
    ev = [json.loads(l) for f in env.paths.logs.glob("*.ndjson") for l in f.read_text().splitlines()]
    loads = [e for e in ev if e["kind"] == "agent.load" and e.get("agent") == "fixture-attr"]
    assert loads[0]["caller"] == "codex" and loads[0]["project"]
    assert loads[1]["caller"] is None and loads[1]["project"] is None
    assert loads[2]["caller"] == "pi" and loads[2]["project"] is None


def test_codex_model_identity_and_omission_status(env):
    from atlas_core import workers
    p1 = workers.adapter("codex").parse('{"type":"thread.started","model":"example-cloud"}\n{"type":"item.completed","item":{"type":"agent_message","text":"ok"}}\n')
    assert p1["observed_model"] == "example-cloud" and p1["model_verification"] == "reported in codex JSONL"
    p2 = workers.adapter("codex").parse('{"type":"item.completed","item":{"type":"agent_message","text":"ok"}}\n')
    assert p2["observed_model"] is None and p2["model_verification"] is None
    res = api().run(None, "hello", cwd=str(env.proj), caller="codex")
    assert res["observed_model"] is None
    assert "cli omits model id" in res["model_verification"]


def test_two_concurrent_readonly_jobs_succeed_when_agent_allows(env):
    set_mode(env, codex="hang")
    def _mut(p):
        pin("codex", "example-cloud")(p)
        p["execution"]["max_concurrency"] = 2
    make_agent("fixture-par", _mut)
    j1 = api().run("fixture-par", "one", cwd=str(env.proj), caller="codex", wait=False)
    j2 = api().run("fixture-par", "two", cwd=str(env.proj), caller="codex", wait=False)
    try:
        wait_status(j1["job_id"], ("running",))
        wait_status(j2["job_id"], ("running",))
        with pytest.raises(Exception) as ei:
            api().run("fixture-par", "three", cwd=str(env.proj), caller="codex")
        assert code_of(ei) == "concurrency_limit"
    finally:
        api().cancel(j1["job_id"])
        api().cancel(j2["job_id"])


# ---- the model server is shared by every Atlas home on this Mac

def test_local_model_slot_is_shared_between_homes(env, tmp_path):
    import dataclasses
    from atlas_core import config, coordination
    other = dataclasses.replace(env.paths, root=tmp_path / "second-home")        # another home, same model server
    prov = config.providers(env.paths)["pi-local"]
    fh, _ = runner()._acquire_worker(other, "pi-local", {**prov, "endpoint": prov["endpoint"].replace("127.0.0.1", "localhost")}, 1)
    run = dict(cwd=str(env.proj), provider="pi-local", model="example-local")
    with pytest.raises(Exception) as ei:
        api().run(None, "x", **run)
    assert code_of(ei) == "concurrency_limit"
    assert coordination.status()[0]["in_use"][0]["owner"] == str(other.root)
    coordination.release(fh)
    assert api().run(None, "x", **run)["status"] == "succeeded"
    assert coordination.status()[0]["in_use"] == []


def test_owner_hold_keeps_local_runs_away(env):
    name = coordination.local_resource("http://127.0.0.1:9/v1")
    assert name == coordination.local_resource("http://localhost:9/v1") == "local-llm:127.0.0.1:9"
    api().hold_resource(name, reason="benchmark", hours=1)
    with pytest.raises(Exception) as ei:
        api().run(None, "x", cwd=str(env.proj), provider="pi-local", model="example-local")
    assert code_of(ei) == "resource_held" and "benchmark" in str(ei.value)
    api().release_resource(name)
    assert api().run(None, "x", cwd=str(env.proj), provider="pi-local", model="example-local")["status"] == "succeeded"


def test_workers_cannot_lift_a_hold(env, monkeypatch):
    api().hold_resource("gpu", reason="benchmark")
    monkeypatch.setenv("ATLAS_DELEGATION_DEPTH", "1")
    with pytest.raises(Exception) as ei:
        api().release_resource("gpu")
    assert code_of(ei) == "forbidden"


def test_private_group_trace_retains_result_without_raw_stream(env):
    from atlas_core import runner
    job = runner.start(env.paths, task="Synthetic private input", cwd=str(env.proj),
                       caller="codex", retain_raw_trace=False)
    assert job["status"] == "succeeded"
    handle = job["result"]["handle"]
    assert "FAKE_RESULT" in runner.result(env.paths, handle)["content"]
    assert (env.paths.results / f"{handle}.stdout.txt").read_text() == ""
    assert (env.paths.results / f"{handle}.stderr.txt").read_text() == ""


def test_pi_narrowing_isolated_agent_dir_and_no_tools(env, tmp_path):
    from atlas_core.workers import pi
    prov = {
        "endpoint": "http://127.0.0.1:18080/v1",
        "models": [
            {"id": "example-second", "context_window": 98304, "max_output_tokens": 32768,
             "thinking_levels": {"off": "none", "low": "75", "high": "75"}},
            {"id": "example-local", "context_window": 65536, "max_output_tokens": 16384,
             "thinking_levels": {"off": "none", "low": "low"}},
        ],
    }
    narrowed = pi.models_file(prov, target_model="example-second",
                             max_output_tokens=4096, reasoning_effort_override="25")
    ds = next(m for m in narrowed["providers"]["atlas-local"]["models"] if m["id"] == "example-second")
    qw = next(m for m in narrowed["providers"]["atlas-local"]["models"] if m["id"] == "example-local")
    assert ds["maxTokens"] == 4096 and ds["thinkingLevelMap"]["low"] == "25"
    assert qw["maxTokens"] == 16384 and qw["thinkingLevelMap"]["low"] == "low"
    # Never widen above configured effort or max_output_tokens.
    assert pi.narrow_effort("25", "50") == "25"
    assert pi.narrow_effort("none", "25") == "none"
    widened = pi.models_file(prov, target_model="example-second",
                            max_output_tokens=99999, reasoning_effort_override="50")
    ds2 = next(m for m in widened["providers"]["atlas-local"]["models"] if m["id"] == "example-second")
    assert ds2["maxTokens"] == 32768 and ds2["thinkingLevelMap"]["low"] == "50"
    # Writes narrowed models.json inside job_dir/agent without touching shared state/pi-agent.
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    ad = pi.agent_dir_for(env.paths, prov, job_dir=job_dir, target_model="example-second",
                          max_output_tokens=4096, reasoning_effort_override="25")
    assert ad == job_dir / "agent"
    assert not (env.paths.state / "pi-agent" / "models.json").exists()
    stored = json.loads((ad / "models.json").read_text())
    assert stored["providers"]["atlas-local"]["models"][0]["thinkingLevelMap"]["low"] == "25"
    argv = pi.build("/usr/bin/true", model="example-second", write=False, fs="read",
                           job_dir=job_dir, cwd=env.proj, paths=env.paths,
                           agent_dir=ad, endpoint=prov["endpoint"], no_tools=True)
    assert "--no-tools" in argv and "--tools" not in argv


def test_pi_installed_with_npm_can_read_its_own_package_only(env):
    """Node package managers put Pi below a home folder. Its package is readable in the sandbox; its neighbours are not."""
    modules = env.tmp / "node" / "lib" / "node_modules"
    pkg = modules / "@example" / "pi"
    (pkg / "dist").mkdir(parents=True)
    (modules / "other").mkdir()
    (pkg / "own.txt").write_text("own")
    (modules / "other" / "private.txt").write_text("other")
    cli = pkg / "dist" / "cli"
    extra = f"""text = open({str(pkg / 'own.txt')!r}).read()
try:
    text += open({str(modules / 'other' / 'private.txt')!r}).read()
except OSError:
    text += " neighbour-denied"
"""
    cli.write_text((env.fb / "pi").read_text().replace('text = "FAKE_RESULT from " + name\n', extra))
    cli.chmod(0o755)
    (env.fb / "pi").unlink()
    (env.fb / "pi").symlink_to(cli)
    res = api().run(None, "x", cwd=str(env.proj), provider="pi-local", model="example-local")
    assert res["status"] == "succeeded" and "own neighbour-denied" in json.dumps(res["result"]), (res["error"], res["result"])


@pytest.mark.parametrize("program,folder", [
    ("/n/lib/node_modules/@scope/pi/dist/cli.js", "/n/lib/node_modules/@scope/pi"), ("/n/lib/node_modules/pi/cli.js", "/n/lib/node_modules/pi"),
    ("/p/agent/bin/pi", "/p/agent/install"), ("/n/node_modules/pi", "/n/install")])
def test_pi_install_folder(program, folder):
    assert pi.install_folder(Path(program)) == Path(folder)


def test_a_codex_worker_gets_none_of_the_users_mcp_servers(env):
    """Codex hides the worker's environment from its MCP servers, so the Atlas gateway there would serve a worker as if it were the user."""
    go = lambda: api().run(None, "x", cwd=str(env.proj), caller="codex")
    given = lambda: (lambda argv: [argv[i + 1] for i, a in enumerate(argv) if a == "-c"])(last_call(env, "codex")["argv"])
    extras = ["features.plugins=false", "features.apps=false"]
    go()
    assert given() == extras
    (env.fb / "codex-servers.json").write_text('["atlas", "my-issues"]')
    go()
    assert given() == [*extras, "mcp_servers.atlas.enabled=false", "mcp_servers.my-issues.enabled=false"]
    jobs = len(list(env.paths.jobs.glob("j_*")))
    (env.fb / "call-codex.json").unlink()
    (env.fb / "codex-servers.json").write_text('["atlas", "stubborn"]')
    with pytest.raises(Exception) as e:
        go()
    assert code_of(e) == "isolation_unavailable" and "stubborn" in str(e.value)
    set_mode(env, codex="no_list")
    with pytest.raises(Exception) as e:
        go()
    assert code_of(e) == "isolation_unavailable" and "unknown command" in str(e.value)
    assert not (env.fb / "call-codex.json").exists() and len(list(env.paths.jobs.glob("j_*"))) == jobs


def test_a_codex_that_does_not_answer_is_stopped_with_its_children(env, monkeypatch):
    monkeypatch.setattr(codex, "ANSWER_SECONDS", 2)
    (env.fb / "codex").write_text(f"#!/bin/sh\nsleep 300 &\necho $! > '{env.fb}/child.pid'\nwait\n")
    with pytest.raises(Exception) as e:
        api().run(None, "x", cwd=str(env.proj), caller="codex")
    assert code_of(e) == "provider_unavailable"          # a schedule waits and tries again
    pid = int((env.fb / "child.pid").read_text())
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.1)
    raise AssertionError("the child of the stopped program is still running")


@pytest.mark.parametrize("answer,ok", [
    ("codex-cli 0.179.0", True), ("codex-cli 0.169.0", True), ("codex-cli 0.169.1-alpha.2", True), ("codex-cli 1.0.0", True), ("codex 0.170.0+build", True),
    ("codex-cli 0.168.0", False), ("codex-cli 0.169.0-alpha.9", False), ("codex-cli 0.99.0", False), ("codex-cli 0.0.0", False), ("codex-cli", False),
    ("", False), ("codex-cli 0.179", False), ("codex-cli 0.179.0\nnotice", False)])
def test_which_codex_versions_may_be_workers(answer, ok):
    why = codex.version_refusal(answer + "\n")
    assert why is None if ok else "0.169.0 or later" in why


def test_an_old_codex_is_refused_as_a_worker_only(env):
    set_mode(env, codex="codex-cli 0.168.0")
    (env.fb / "call-codex.json").unlink(missing_ok=True)
    for write in (False, True):
        with pytest.raises(Exception) as e:
            api().run(None, "x", cwd=str(env.proj), caller="codex", readonly=not write)
        assert code_of(e) == "isolation_unavailable" and "0.168.0" in str(e.value) and "Update Codex" in str(e.value)
    assert not (env.fb / "call-codex.json").exists() and not list(env.paths.jobs.glob("j_*"))
    make_agent("fixture-load")
    assert "instructions" in api().load_agent("fixture-load", caller="codex")
    assert api().run(None, "x", cwd=str(env.proj), provider="pi-local", model="example-local", caller="codex")["status"] == "succeeded"
