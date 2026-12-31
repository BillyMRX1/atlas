"""A verified run that is cut off anywhere goes on within the same budget, never repeats a worker whose outcome is unknown,
and does not take what an interrupted worker left behind for the original state. Crashes are real SIGKILLs of real processes."""
import json
import os
import signal
import subprocess
import sys
import textwrap
import time

import pytest

from test_runner import alive, api, env, runner, wait_status  # noqa: F401
from test_runner_recovery import CORE, counting_codex, make_writer, starts

from atlas_core import cli, verify_loop
from atlas_core.correction import RetryBudget

PROFILE = {"replay_safe": True, "steps": [], "test_globs": ["tests/*.py"], "watch": ["*.txt"]}
SETUP = '''
    import json, os, signal, sys
    from pathlib import Path
    import atlas_core.api as a
    from atlas_core import runner as r, verify_loop as v, vsandbox
    a._verification = lambda *x, **k: ({"id": "proj", "root": %r}, json.loads(%r), {}, None)
    vsandbox.effective = lambda *x: {}
    vsandbox.require_grant = lambda *x: None
    marks = Path(%r)
    def verify(profile, root, evidence, **k):
        with open(marks / "verified", "a") as f: f.write("x\\n")
        ok = (marks / "good").exists()
        return {"status": "passed" if ok else "tests_failed", "steps": [{"id": "t", "status": "passed" if ok else "failed", "rc": 0 if ok else 1, "stdout_tail": "", "stderr_tail": "", "failures": [{"test": "door", "message": "the door stays shut"}]}]}
    v.run_profile = verify
    die = lambda *x, **k: os.kill(os.getpid(), signal.SIGKILL)
'''


@pytest.fixture
def loop(env):  # noqa: F811
    make_writer(env)
    counting_codex(env)
    (env.proj / "tests").mkdir(exist_ok=True)
    (env.proj / "tests" / "test_door.py").write_text("def test_door():\n    assert opens()\n")

    class Loop:
        paths, tmp, proj = env.paths, env.tmp, env.proj

        def go(self, call, patch="", wait=True, profile=PROFILE):
            code = textwrap.dedent(SETUP) % (str(env.proj), json.dumps(profile), str(env.tmp)) + textwrap.dedent(patch) + f"\nprint(json.dumps({call}))\n"
            p = subprocess.Popen([sys.executable, "-c", code], env={**os.environ, "PYTHONPATH": str(CORE)}, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            if not wait:
                return p
            out, err = p.communicate(timeout=60)
            self.err = err
            return json.loads(out) if p.returncode == 0 else p.returncode

        def run(self, patch="", repairs=1, **k):
            return self.go(f"a.run_verified('writer', 'open the door', cwd={str(env.proj)!r}, profile_id='p', provider='codex', max_repairs={repairs})", patch, **k)

        def resume(self, patch="", more="", **k):
            return self.go(f"a.resume_verified({self.record()['loop_id']!r}{more})", patch, **k)

        def record(self):
            f, = (env.paths.state / "loops").glob("l_*.json")
            return json.loads(f.read_text())

        def good(self):
            (env.tmp / "good").touch()

        def verified(self):
            f = env.tmp / "verified"
            return len(f.read_text().split()) if f.exists() else 0
    return Loop()


KILLED = -signal.SIGKILL


@pytest.mark.parametrize("patch,ran", [("r.start = die", 0), ("old = r.start; r.start = lambda *x, **k: (old(*x, **k), die())", 1), ("v.run_profile = die", 1)],
                         ids=["before the worker", "after the worker", "while verifying"])
def test_cut_off_anywhere_the_work_is_done_once(loop, env, patch, ran):  # noqa: F811
    loop.good()
    assert loop.run(patch) == KILLED and len(starts(env)) == ran
    r = loop.resume()
    assert r["stop_reason"] == "passed", loop.err
    assert len(starts(env)) == 1 and r["budget"]["attempts_used"] == 1 and len(r["attempts"]) == 1
    assert r["attempts"][0].get("adopted_after_interruption", False) == bool(ran)


def test_a_worker_that_outlives_its_caller_is_not_repeated(loop, env):  # noqa: F811
    counting_codex(env, seconds=4)
    loop.good()
    p = loop.run(wait=False)
    until = time.monotonic() + 30
    while not starts(env):
        assert time.monotonic() < until and p.poll() is None
        time.sleep(0.05)
    p.kill(); p.communicate()
    before = loop.record()
    assert loop.resume() == 1 and "another run is writing" in loop.err and loop.record() == before      # the worker itself holds the project
    assert verify_loop._settle_pending(before, RetryBudget("b"), lambda i: [{"job_id": "j", "status": "running"}], True) == (None, "running")
    job, = [j for j in runner().list_jobs(env.paths)]
    wait_status(job["job_id"], ("lost",), timeout=20)           # nobody watched how it ended
    assert loop.resume()["stop_reason"] == "reconciliation_required" and len(starts(env)) == 1


def test_an_unknown_outcome_needs_a_person_and_costs_its_attempt(loop, env):  # noqa: F811
    loop.good()
    assert loop.run("old = r.start; r.start = lambda *x, **k: (old(*x, **k), die())") == KILLED
    f, = env.paths.jobs.glob("j_*.json")
    f.write_text(json.dumps(json.loads(f.read_text()) | {"status": "lost"}))
    for _ in range(2):
        r = loop.resume()
        assert r["stop_reason"] == "reconciliation_required" and "--reconciled" in r["resume_note"] and len(starts(env)) == 1
    r = loop.resume(more=", reconciled=True")
    assert r["stop_reason"] == "worker_failed" and r["budget"]["attempts_used"] == 1 and len(starts(env)) == 1
    r = loop.resume()
    assert r["stop_reason"] == "passed" and r["budget"]["attempts_used"] == 2 and len(starts(env)) == 2


def test_the_budget_holds_over_any_number_of_interruptions(loop, env):  # noqa: F811
    assert loop.run("v.run_profile = die", repairs=2) == KILLED
    for _ in range(6):
        loop.resume("n = []; old = v.run_profile; v.run_profile = lambda *x, **k: old(*x, **k) if not n and not n.append(1) else die()")
    assert len(starts(env)) == 3 and loop.record()["budget"]["attempts_used"] == 3
    r = loop.go(f"a.resume_verified({loop.record()['loop_id']!r})")
    assert r == 1 and "is finished (repairs_exhausted)" in loop.err


def test_the_next_worker_is_told_why_the_last_try_failed(loop, env):  # noqa: F811
    seen = "old = r.start; r.start = lambda *x, **k: (Path(%r).write_text(k['task']), old(*x, **k))[1]" % str(env.tmp / "brief")
    assert loop.run("n = []; old = r.start; r.start = lambda *x, **k: die() if n else (n.append(1), old(*x, **k))[1]") == KILLED
    loop.good()
    assert loop.resume(seen)["stop_reason"] == "passed"
    brief = (env.tmp / "brief").read_text()
    assert brief.startswith("open the door") and "Repair attempt 1" in brief and "the door stays shut" in brief


def test_tests_that_an_interrupted_worker_deleted_are_missed(loop, env):  # noqa: F811
    loop.good()
    remove = f"os.unlink({str(env.proj / 'tests' / 'test_door.py')!r})"
    assert loop.run(f"old = r.start; r.start = lambda *x, **k: (old(*x, **k), {remove}, die())") == KILLED
    r = loop.resume()
    assert r["stop_reason"] == "test_integrity_violation" and r["attempts"][0]["test_integrity"]["deleted_test_files"] == ["tests/test_door.py"]
    assert loop.verified() == 0


def test_a_check_weakened_before_the_interruption_is_noticed_after_it(loop, env):  # noqa: F811
    loop.good()
    weaken = f"Path({str(env.proj / 'tests' / 'test_door.py')!r}).write_text('def test_door():\\n    pass\\n')"
    assert loop.run(f"old = r.start; r.start = lambda *x, **k: (old(*x, **k), {weaken}, die())") == KILLED
    assert loop.resume()["stop_reason"] == "test_integrity_violation"


def test_a_busy_project_leaves_nothing_uncertain(loop, env):  # noqa: F811
    loop.good()
    busy = '''
        def refuse(*x, **k):
            e = a.AtlasError("busy", "concurrency_limit"); raise e
        r.start = refuse
    '''
    assert loop.run(busy) == 1 and "pending_attempt" not in loop.record() and loop.record()["stop_reason"] == "busy"
    r = loop.resume()
    assert r["stop_reason"] == "passed" and r["budget"]["attempts_used"] == 1


def test_two_resumes_at_once_start_one_worker(loop, env):  # noqa: F811
    counting_codex(env, seconds=1.5)
    loop.good()
    assert loop.run("r.start = die") == KILLED
    ps = [loop.resume(wait=False) for _ in range(2)]
    ends = [(p.communicate(timeout=60)[1], p.returncode) for p in ps]
    assert sorted(code for _, code in ends) == [0, 1] and any("another run is writing" in e for e, _ in ends) and len(starts(env)) == 1


def test_a_full_disk_stops_the_run_before_a_worker_starts(loop, env):  # noqa: F811
    patch = '''
        def full(*x, **k): raise OSError(28, "No space left on device")
        v._persist = full
    '''
    assert loop.run(patch) == 1 and "No space left" in loop.err and starts(env) == []


def test_a_changed_profile_is_not_applied_to_an_old_run(loop, env):  # noqa: F811
    assert loop.run("r.start = die") == KILLED
    assert loop.resume(profile=PROFILE | {"replay_safe": False}) == 1 and "profile_sha256 changed" in loop.err and starts(env) == []


@pytest.mark.parametrize("bad", ["../l_x", "l_../../x", "", "l_" + "a" * 60, "C:\\l_x"])
def test_a_loop_id_is_only_an_id(tmp_path, bad):
    with pytest.raises(verify_loop.VerifyError, match="not a loop id"):
        verify_loop.read_loop(tmp_path, bad)


@pytest.mark.parametrize("text", ['{"loop_id": "l_y", "attempts": []}', '{"loop_id": "l_x", "attempts": [], "budget": {"max_attempts": 2}}', "", "{", "[]", '{"loop_id": "l_x"}', "\x00" * 50])
def test_a_damaged_record_is_not_guessed_at(tmp_path, text):
    (tmp_path / "loops").mkdir()
    (tmp_path / "loops" / "l_x.json").write_text(text)
    with pytest.raises(verify_loop.VerifyError, match="is damaged"):
        verify_loop.read_loop(tmp_path, "l_x")
    assert verify_loop.list_loops(tmp_path) == [{"loop_id": "l_x", "state": "damaged", "resumable": False}]


def test_the_command_line_lists_and_resumes(loop, env, monkeypatch, capsys):  # noqa: F811
    assert loop.run("r.start = die") == KILLED
    loop_id = loop.record()["loop_id"]
    cli.main(["loops"])
    row = capsys.readouterr().out.splitlines()[-1]
    assert loop_id in row and "interrupted" in row and "0 of 2" in row and "True" in row
    said = []
    monkeypatch.setattr(cli.api, "resume_verified", lambda i, **k: said.append((i, k)) or {"stop_reason": "passed", "verdict": {"profile_passed": True}})
    cli.main(["run", "--resume", loop_id, "--reconciled"])
    assert said[0][0] == loop_id and said[0][1]["reconciled"] is True
    for wrong in (["run", "writer", "--resume", loop_id], ["run", "writer", "--task", "x", "--reconciled"]):
        assert cli.main(wrong) == 2


def test_a_run_that_did_not_pass_ends_with_a_failure_code(monkeypatch):
    for stop in ("still_running", "reconciliation_required", "repairs_exhausted"):
        monkeypatch.setattr(cli.api, "resume_verified", lambda *x, **k: {"stop_reason": stop})
        assert cli.main(["run", "--resume", "l_x"]) == 1


@pytest.mark.parametrize("before,after,what", [
    ("def test_a():\n    assert f() == 1\n", "def test_a():\n    f()\n", "dropped_assertions"),
    ("def test_a():\n    assert f() == 1\n", "@pytest.mark.skip\ndef test_a():\n    assert f() == 1\n", "added_skip_markers"),
    ("def test_a():\n    assert f() == 1\n", "def test_a():\n    assert True\n", "added_tautological_assertions"),
    ("def test_a():\n    assert f() == 1\n", "def test_a():\n    try:\n        assert f() == 1\n    except Exception: pass\n", "added_swallowed_exceptions"),
    ("[Test] public void A() { Assert.AreEqual(1, F()); }", "[Test, Ignore(\"later\")] public void A() { Assert.AreEqual(1, F()); }", "added_skip_markers"),
    ("[Test] public void A() { Assert.AreEqual(1, F()); }", "[Test] public void A() { Assert.Pass(); }", "added_tautological_assertions")])
def test_weakened_python_and_unity_tests_are_noticed(tmp_path, before, after, what):
    (tmp_path / "t.py").write_text(before)
    r = verify_loop.run_loop(tmp_path / "state", agent="a", task="t", cwd=".", project_id=None, project_root=str(tmp_path), profile_id="p", profile={"test_globs": ["*.py"]},
                             run_fn=lambda *a, **k: (tmp_path / "t.py").write_text(after) and {"status": "succeeded", "exit_code": 0, "job_id": "j"},
                             verify_fn=lambda *a: {"status": "passed", "steps": [{"id": "s", "status": "passed"}]})
    assert r["stop_reason"] == "test_integrity_violation" and r["attempts"][0]["test_integrity"][what] >= 1