"""Crash safety of launches: a caller that dies at any moment can find out, through its own reference,
whether a worker ran. Workers are fake binaries; every crash is a real SIGKILL of a real process."""
import json
import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from test_runner import alive, api, code_of, env, runner, set_mode, set_yaml, wait_status  # noqa: F401

CORE = Path(__file__).resolve().parents[1] / "core"


def counting_codex(env, seconds=0.0):
    """A fake codex that leaves one line per real start."""
    f = env.fb / "codex"
    f.write_text(textwrap.dedent(f'''\
        #!{sys.executable}
        import json, os, sys, time
        if sys.argv[1:] == ["--version"]: print("codex-cli 0.179.0"); sys.exit(0)
        if sys.argv[-3:] == ["mcp", "list", "--json"]:      # a question about settings, not a start
            print("[]"); sys.exit(0)
        sys.stdin.read()
        open({str(env.tmp / "starts")!r}, "a").write(str(os.getpid()) + "\\n")
        time.sleep({seconds})
        print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": "done"}}}}))
    '''))
    f.chmod(0o755)


def starts(env):
    f = env.tmp / "starts"
    return [int(x) for x in f.read_text().split()] if f.exists() else []


def crash(env, patch, write=False, ref="a_1"):
    """Start a job from a separate process that kills itself at the patched point."""
    code = textwrap.dedent(f'''\
        import os, signal, subprocess
        from atlas_core import runner as r
        from atlas_core.paths import AtlasPaths
        die = lambda *a, **k: os.kill(os.getpid(), signal.SIGKILL)
        {patch}
        r.start(AtlasPaths.from_env(), task="x", cwd={str(env.proj)!r}, provider="codex", wait=False,
                readonly={not write}, client_ref={ref!r})
    ''')
    p = subprocess.run([sys.executable, "-c", code], env={**os.environ, "PYTHONPATH": str(CORE)}, capture_output=True, text=True, timeout=60)
    return p


POINTS = {
    "before the reference is bound": ("r._claim_ref = die", False, 0),
    "reference bound, no job record": ("old = r._claim_ref; r._claim_ref = lambda *a: (old(*a), die())", False, 0),
    "job recorded, no supervisor": ("r._spawn_supervisor = die", True, 0),
    "supervisor started, not recorded": ("r._update_job = die", True, 0),
    "supervisor recorded, no instructions sent": ("old = r._update_job; r._update_job = lambda *a, **k: (old(*a, **k), die())", True, 0),
    "everything handed over": ("old = r._spawn_supervisor; r._spawn_supervisor = lambda *a: (old(*a), die())", True, 1),
}


@pytest.mark.parametrize("point", POINTS)
def test_a_crash_while_launching_never_loses_or_hides_a_job(env, point):
    patch, recorded, ran = POINTS[point]
    counting_codex(env)
    p = crash(env, patch)
    assert p.returncode == -signal.SIGKILL, p.stderr
    found = runner().find_job(env.paths, "a_1")
    assert (found is not None) == recorded
    if found:
        j = wait_status(found["job_id"], ("succeeded", "lost"), timeout=20)
        assert j["status"] == ("succeeded" if ran else "lost") and j["client_ref"] == "a_1"
    time.sleep(0.5)
    assert len(starts(env)) == ran
    assert api().run(None, "again", cwd=str(env.proj), provider="codex")["status"] == "succeeded"      # no slot or lock left behind


def test_a_reference_is_used_once(env):
    counting_codex(env)
    run = lambda: runner().start(env.paths, task="x", cwd=str(env.proj), provider="codex", client_ref="a_7")
    assert run()["status"] == "succeeded"
    with pytest.raises(Exception) as ei:
        run()
    assert code_of(ei) == "duplicate_ref" and len(starts(env)) == 1
    for bad in ("../x", "", "a/b", ".hidden"):
        with pytest.raises(Exception):
            runner().start(env.paths, task="x", cwd=str(env.proj), provider="codex", client_ref=bad)
    assert runner().find_job(env.paths, "a_8") is None


def test_a_refused_launch_does_not_use_up_the_reference(env):
    with pytest.raises(Exception):
        runner().start(env.paths, task="x", cwd=str(env.nev), provider="codex", client_ref="a_9")
    counting_codex(env)
    assert runner().start(env.paths, task="x", cwd=str(env.proj), provider="codex", client_ref="a_9")["status"] == "succeeded"


def test_foreground_job_of_a_dead_caller_is_lost_not_running_forever(env):
    counting_codex(env)
    crash(env, "r._supervise = die; old = r.start; r.start = lambda *a, **k: old(*a, **{**k, 'wait': True})")
    assert runner().find_job(env.paths, "a_1")["status"] == "lost"


def test_a_worker_whose_supervisor_was_killed_keeps_the_project_locked_until_cancelled(env):
    make_writer(env)
    counting_codex(env, seconds=60)
    j = api().run("writer", "x", cwd=str(env.proj), provider="codex", readonly=False, wait=False)
    for _ in range(100):
        if starts(env):
            break
        time.sleep(0.1)
    rec = json.loads((env.paths.jobs / f"{j['job_id']}.json").read_text())
    assert api().job(j["job_id"])["supervised"] is True
    os.kill(rec["supervisor_pid"], signal.SIGKILL)
    for _ in range(50):
        if not alive(rec["supervisor_pid"]):
            break
        time.sleep(0.1)
    now = api().job(j["job_id"])
    assert now["status"] == "running" and now["supervised"] is False
    with pytest.raises(Exception) as ei:
        api().run("writer", "y", cwd=str(env.proj), provider="codex", readonly=False)
    assert code_of(ei) == "project_busy"
    assert api().cancel(j["job_id"])["status"] == "cancelled" and not alive(starts(env)[0])
    counting_codex(env)
    assert api().run("writer", "y", cwd=str(env.proj), provider="codex", readonly=False)["status"] == "succeeded"


def make_writer(env):
    from test_runner import make_agent
    make_agent("writer", lambda p: (p["permissions"].update(filesystem="workspace_write"), p["execution"].update(max_concurrency=2)))


def test_a_finished_result_is_never_overwritten_by_lost(env):
    r = runner()
    from atlas_core.fsutil import read_json, write_json
    f = env.paths.jobs / ("j_" + "b" * 16 + ".json")
    stale = {"job_id": f.stem, "status": "running", "pgid": 999999, "start_time": "x", "launcher_pid": 999999, "launcher_start_time": "x"}
    write_json(f, {**stale, "status": "succeeded"})               # finished between reading the record and checking processes
    assert r._liveness(env.paths, stale)["status"] == "succeeded" and read_json(f)["status"] == "succeeded"


def test_process_identity_does_not_depend_on_timezone_or_language(env, monkeypatch):
    a = runner()._proc_start_time(os.getpid())
    monkeypatch.setenv("TZ", "America/New_York")
    monkeypatch.setenv("LC_ALL", "ja_JP.UTF-8")
    assert a and runner()._proc_start_time(os.getpid()) == a
    assert runner().same_process(os.getpid(), a) and not runner().same_process(os.getpid(), None) and not runner().same_process(None, None)


# ---- one writer per project

def test_write_lock_covers_parent_and_nested_folders_but_not_siblings(env, tmp_path):
    from atlas_core import coordination as c
    for d in ("w/a/inner", "w/b"):
        (tmp_path / d).mkdir(parents=True)
    w = tmp_path / "w"
    held = c.lock_project(w / "a")
    assert held and c.lock_project(w / "a") is None and c.lock_project(w) is None and c.lock_project(w / "a" / "inner") is None
    (tmp_path / "link").symlink_to(w / "a")
    assert c.lock_project(tmp_path / "link") is None
    if (tmp_path / "W").exists():                                 # a volume that ignores letter case
        assert c.lock_project(tmp_path / "W" / "A") is None
    b = c.lock_project(w / "b")
    assert b
    c.unlock_project(held)
    c.unlock_project(b)
    top = c.lock_project(w)
    assert top and c.lock_project(w / "b") is None
    c.unlock_project(top)


def test_readers_are_not_blocked_by_a_writer(env):
    from atlas_core import coordination as c
    counting_codex(env)
    held = c.lock_project(env.proj)
    assert api().run(None, "read", cwd=str(env.proj), provider="codex")["status"] == "succeeded"
    c.unlock_project(held)


def test_verified_run_uses_the_chosen_route_and_one_lock_for_all_repairs(env, monkeypatch):
    from atlas_core import coordination as c, verify_loop, vsandbox
    import atlas_core.api as a
    make_writer(env)
    counting_codex(env)
    monkeypatch.setattr(a, "_verification", lambda *x, **k: ({"id": "proj", "root": str(env.proj)}, {"steps": []}, {}, None))
    monkeypatch.setattr(vsandbox, "effective", lambda *x: {})
    monkeypatch.setattr(vsandbox, "require_grant", lambda *x: None)
    seen = []

    def verify(profile, root, evidence, **k):
        seen.append(c.lock_project(env.proj))
        return {"status": "failed" if len(seen) == 1 else "passed", "steps": [{"id": "t", "status": "passed"}]}
    monkeypatch.setattr(verify_loop, "run_profile", verify)
    r = api().run_verified("writer", "x", cwd=str(env.proj), profile_id="p", provider="codex", client_ref="a_5")
    assert r["stop_reason"] == "passed" and [x["provider"] for x in r["attempts"]] == ["codex", "codex"]
    assert seen == [None, None], "the project must stay locked while its result is being verified"
    assert runner().find_job(env.paths, "a_5.1")["provider"] == "codex" and runner().find_job(env.paths, "a_5.2") is None
    free = c.lock_project(env.proj)
    assert free
    c.unlock_project(free)


# ---- long answers (whole runs; tests/test_capture.py covers the collector itself)

PI = '''\
#!/usr/bin/python3
import json, sys
o = sys.stdout.buffer
w = lambda t, **k: o.write(json.dumps({"type": t, **k}, separators=(",", ":")).encode() + b"\\n")
msg = lambda text, stop: w("message_end", message={"role": "assistant", "model": "example-local", "stopReason": stop, "content": [{"type": "text", "text": text}]})
'''


def fake_pi(env, body, end='w("agent_end", messages=[], willRetry=False)\nw("agent_settled")\n'):
    f = env.fb / "pi"
    f.write_text(PI + textwrap.dedent(body).strip() + "\n" + end)
    f.chmod(0o755)
    r = api().run(None, "x", cwd=str(env.proj), provider="pi-local", model="example-local")
    o = r["output"]
    assert o["received_bytes"] == o["stored_bytes"] + o["repeated_progress_bytes"] + o["missing_bytes"]
    return r


def test_answer_after_60_mb_of_progress_events(env):
    r = fake_pi(env, '''
        for n in range(10):
            w("message_start", message={})
            for i in range(25000):
                w("message_update", usage={"a": i}, assistantMessageEvent={"type": "text_delta", "delta": "word " * 30})
            msg("THE END" if n == 9 else "more", "stop" if n == 9 else "toolUse")
    ''')
    assert r["status"] == "succeeded" and r["result"]["compact"] == "THE END"
    assert r["output"]["received_bytes"] > 50_000_000 and r["output"]["stored_bytes"] < 10_000 and r["output"]["missing_bytes"] == 0


def test_answer_after_100_mb_of_tool_results_and_the_gap_is_reported(env):
    """A log can be filled by tool results as well as by progress events; the answer must survive both."""
    r = fake_pi(env, '''
        msg("Let me look at the files.", "toolUse")
        for i in range(100):
            w("tool_execution_end", n=i, result="y" * 1_000_000)
        msg("THE END", "stop")
    ''')
    assert r["status"] == "succeeded" and r["result"]["compact"] == "THE END"
    assert r["output"]["missing_bytes"] > 70_000_000 and "middle of the worker's log" in r["notes"][0]
    log = (env.paths.results / (r["result"]["handle"] + ".stdout.txt")).read_text()
    assert log.count('"type":"atlas_gap"') == 1 and len(log) < 25_200_000 and all(json.loads(x) for x in log.splitlines())


@pytest.mark.parametrize("stop,word", [("toolUse", "before its final answer"), ("length", "output limit"), ("aborted", "before its final answer")])
def test_an_interim_remark_is_never_reported_as_the_answer(env, stop, word):
    """A remark before the end is never reported as the answer."""
    r = fake_pi(env, f'msg("Let me look at the files.", "{stop}")')
    assert r["status"] == "failed" and r["error_category"] == "incomplete_output" and word in r["error"]
    assert r["result"]["compact"] == "Let me look at the files.", "what there is stays available"


def test_remark_before_a_gap_is_not_the_answer(env):
    r = fake_pi(env, '''
        msg("Interim.", "stop")
        for i in range(60):
            w("tool_execution_end", n=i, result="y" * 1_000_000)
    ''')
    assert r["status"] == "failed" and r["error_category"] == "incomplete_output"


def test_an_empty_final_message_is_never_a_success(env):
    """The run ended normally, so this is not 'incomplete' - but there is no answer either."""
    r = fake_pi(env, 'msg("Edited two files.", "toolUse"); msg("  ", "stop")')
    assert (r["status"], r["error_category"]) == ("failed", "empty_answer") and "earlier remark" in r["error"]
    assert r["result"]["compact"] == "Edited two files."
    r = fake_pi(env, 'msg("", "stop")')
    assert (r["status"], r["error_category"]) == ("failed", "empty_answer") and "earlier remark" not in r["error"]


@pytest.mark.parametrize("name,body,end", [
    ("no end event", 'msg("ANSWER", "stop")', ""),
    ("will retry", 'msg("ANSWER", "stop")', 'w("agent_end", messages=[], willRetry=True)'),
    ("new message began", 'msg("ANSWER", "stop"); w("agent_settled"); w("message_start", message={"role": "assistant"})', ""),
    ("last event cut in the middle", 'msg("Looking.", "toolUse"); o.write(b\'{"type":"message_end","message":{"role":"assistant","content":[{"type":"text","te\')', ""),
    ("damaged answer, then a normal end", 'msg("Interim.", "stop"); o.write(b\'{"type":"message_end","message":{"role":"assistant","content":[{"type":"text","text":"x" y"}]}}\\n\')',
     'w("agent_end", messages=[], willRetry=False); w("agent_settled")'),
])
def test_no_proof_of_the_end_is_incomplete_not_success(env, name, body, end):
    r = fake_pi(env, body, end)
    assert (r["status"], r["error_category"]) == ("failed", "incomplete_output"), (name, r["error"])


def test_answer_repeated_by_the_end_event_repairs_a_damaged_one(env):
    m = '{"role": "assistant", "model": "example-local", "stopReason": "stop", "content": [{"type": "text", "text": "ANSWER"}]}'
    r = fake_pi(env, 'o.write(b\'{"type":"message_end","message":{"role":"assistant" broken}\\n\')', f'w("agent_end", messages=[{m}], willRetry=False)')
    assert r["status"] == "succeeded" and r["result"]["compact"] == "ANSWER"


@pytest.mark.parametrize("answer", ['use f("api_key=abcdef12345") here', 'curl -H "Authorization: Bearer abcdefghijkl" x', 'line\u2028separator \u0085 and more', '{"token": "abcdefghijk"}'])
def test_masking_never_damages_the_answer(env, answer):
    """Masking a secret in the raw event must not make the final answer unreadable."""
    r = fake_pi(env, f'msg("Interim.", "toolUse"); o.write((json.dumps({{"type": "message_end", "message": {{"role": "assistant", "model": "example-local", "stopReason": "stop", "content": [{{"type": "text", "text": {answer!r}}}]}}}}, separators=(",", ":"), ensure_ascii=False) + chr(10)).encode())')
    text, log = r["result"]["compact"], (env.paths.results / (r["result"]["handle"] + ".stdout.txt")).read_text()
    assert r["status"] == "succeeded" and text[:4] == answer[:4], r["error"]
    for secret in ("abcdef12345", "abcdefghijk"):
        assert secret not in text and secret not in log
    assert all(json.loads(x) for x in log.split("\n") if x), "every stored event stays readable"


def test_leftover_process_holding_the_output(env):
    """It matters only if the end of the run was not seen."""
    hold = 'import subprocess; subprocess.Popen(["/bin/sleep", "20"], start_new_session=True)'
    r = fake_pi(env, f'msg("ANSWER", "stop"); o.flush(); {hold}')
    assert r["status"] == "succeeded" and any("leftover process" in n for n in r["notes"])
    r = fake_pi(env, f'msg("ANSWER", "stop"); o.flush(); {hold}', "")
    assert (r["status"], r["error_category"]) == ("failed", "incomplete_output")


def test_oversized_final_event_is_reported_not_replaced_by_a_remark(env):
    r = fake_pi(env, 'msg("Interim.", "toolUse"); msg("y" * 40_000_000, "stop")')
    assert (r["status"], r["error_category"]) == ("failed", "incomplete_output") and r["output"]["missing_bytes"] > 10_000_000


def test_unfinished_message_survives_a_timeout(env):
    f = env.fb / "pi"
    f.write_text(PI + 'import time\nw("message_start", message={})\n'
                 'w("message_update", assistantMessageEvent={"type": "text_delta", "delta": "half a thou"})\no.flush(); time.sleep(60)\n')
    f.chmod(0o755)
    r = api().run(None, "x", cwd=str(env.proj), provider="pi-local", model="example-local", timeout=3)
    assert r["status"] == "timeout" and "half a thou" in (env.paths.results / (r["result"]["handle"] + ".stdout.txt")).read_text()


def test_secrets_are_masked_in_every_kept_part(env):
    r = fake_pi(env, '''
        w("note", x="ATLAS_DUMMY_SECRET_head1")
        for i in range(40):
            w("tool_execution_end", n=i, result="y" * 1_000_000)
        w("note", x="ATLAS_DUMMY_SECRET_tail2")
        msg("done", "stop")
    ''')
    log = (env.paths.results / (r["result"]["handle"] + ".stdout.txt")).read_text()
    assert "head1" not in log and "tail2" not in log and log.count("[REDACTED]") == 2


def test_long_codex_run_keeps_its_answer(env):
    f = env.fb / "codex"
    f.write_text(f"#!{sys.executable}\n" + PI.split("\n", 1)[1] + textwrap.dedent('''
        if sys.argv[1:] == ["--version"]: print("codex-cli 0.179.0"); sys.exit(0)
        if sys.argv[-3:] == ["mcp", "list", "--json"]:
            print("[]"); sys.exit(0)
        sys.stdin.read()
        for i in range(60):
            w("item.completed", item={"type": "command_execution", "aggregated_output": "y" * 1_000_000})
        w("item.completed", item={"type": "agent_message", "text": "CODEX END"})
    '''))
    f.chmod(0o755)
    r = api().run(None, "x", cwd=str(env.proj), provider="codex")
    assert r["status"] == "succeeded" and r["result"]["compact"] == "CODEX END" and r["output"]["missing_bytes"] > 30_000_000


def test_a_final_message_without_a_stop_reason_is_not_judged_by_the_one_before(env):
    r = fake_pi(env, '''
        msg("Looking.", "toolUse")
        w("message_end", message={"role": "assistant", "model": "example-local", "content": [{"type": "text", "text": "ANSWER"}]})
    ''')
    assert r["status"] == "succeeded" and r["result"]["compact"] == "ANSWER"
