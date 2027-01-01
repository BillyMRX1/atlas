"""Author -> verify -> repair loop: parsers, gates and loop control (fakes only)."""
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from atlas_core import verify_loop as vl
from atlas_core.errors import AtlasError

XML_PASS = '<test-run total="3" passed="2" failed="0" skipped="1" inconclusive="0"></test-run>'
XML_FAIL = ('<test-run total="2" passed="1" failed="1" skipped="0" inconclusive="0">'
            '<test-suite><test-case fullname="A.B.C" result="Failed"><failure><message>Expected 3 But was 2'
            '</message></failure></test-case><test-case fullname="A.B.D" result="Passed"/></test-suite></test-run>')
XML_ZERO = '<test-run total="0" passed="0" failed="0" skipped="0" inconclusive="0"></test-run>'
LOG_CS = ("Assets/X.cs(10,5): error CS0246: The type 'Foo' could not be found\n"
          "Assets/X.cs(10,5): error CS0246: The type 'Foo' could not be found\n"
          "Assets/Y.cs(3,1): error CS1002: ; expected\n")


def test_parse_unity_log_dedups_and_extracts():
    errs = vl.parse_unity_log(LOG_CS)
    assert [e["code"] for e in errs] == ["CS0246", "CS1002"]
    assert errs[0]["file"] == "Assets/X.cs" and errs[0]["line"] == 10


def test_evaluate_compile_error_wins_over_results():
    assert vl.evaluate_unity_step(LOG_CS, XML_PASS)["status"] == "compile_error"


@pytest.mark.parametrize("log,xml,status", [
    ("", XML_PASS, "passed"),
    ("", XML_FAIL, "tests_failed"),
    ("", XML_ZERO, "not_run"),      # 0 tests is never a pass
    ("", None, "not_run"),          # missing evidence is never a pass
    ("", "<not xml", "not_run"),
])
def test_evaluate_statuses(log, xml, status):
    assert vl.evaluate_unity_step(log, xml)["status"] == status


def test_failed_test_details_are_capped():
    r = vl.evaluate_unity_step("", XML_FAIL)
    assert r["failures"] == [{"test": "A.B.C", "message": "Expected 3 But was 2"}]


def _profiles(tmp_path, body):
    (tmp_path / "verify_profiles.yaml").write_text(body)
    return tmp_path


def test_profile_must_be_registered_and_in_scope(tmp_path):
    cfg = _profiles(tmp_path, "schema_version: 1\nprofiles:\n  p:\n    project: demo\n    steps:\n"
                              "      - id: s\n        argv: [\"/bin/true\"]\n        parser: exit_code\n")
    assert vl.get_profile(cfg, "p", "demo")["steps"][0]["id"] == "s"
    with pytest.raises(vl.VerifyError) as e:
        vl.get_profile(cfg, "rm -rf /", "demo")
    assert e.value.code == "unknown_profile"
    with pytest.raises(vl.VerifyError) as e:
        vl.get_profile(cfg, "p", "another-project")
    assert e.value.code == "scope"


def test_profile_rejects_shell_strings_and_unknown_parsers(tmp_path):
    cfg = _profiles(tmp_path, "schema_version: 1\nprofiles:\n  p:\n    steps:\n"
                              "      - id: s\n        argv: \"make test\"\n        parser: exit_code\n")
    with pytest.raises(vl.VerifyError):
        vl.load_profiles(cfg)
    cfg = _profiles(tmp_path, "schema_version: 1\nprofiles:\n  p:\n    steps:\n"
                              "      - id: s\n        argv: [\"x\"]\n        parser: eval\n")
    with pytest.raises(vl.VerifyError):
        vl.load_profiles(cfg)


def test_run_profile_uses_argv_without_shell_and_stops_after_failure(tmp_path):
    calls = []

    def fake_run(argv, **kw):
        calls.append((argv, kw))
        return SimpleNamespace(returncode=1 if len(calls) == 1 else 0)
    prof = {"steps": [{"id": "a", "argv": ["{unity}", "{project}"], "parser": "exit_code"},
                      {"id": "b", "argv": ["x"], "parser": "exit_code"}], "unity_bin": "/u"}
    r = vl.run_profile(prof, "/proj", tmp_path / "ev", runner=fake_run)
    assert r["status"] == "failed" and len(r["steps"]) == 1
    assert calls[0][0] == ["/u", "/proj"] and "shell" not in calls[0][1]


def test_run_profile_timeout_is_not_a_pass(tmp_path):
    def fake_run(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 1)
    r = vl.run_profile({"steps": [{"id": "a", "argv": ["x"], "parser": "exit_code"}]}, "/p", tmp_path, runner=fake_run)
    assert r["status"] == "not_run"


def _loop(tmp_path, verifies, job_status="succeeded", max_repairs=2):
    briefs = []

    def run_fn(agent, brief, **kw):
        briefs.append(brief)
        return {"job_id": f"j{len(briefs)}", "status": job_status, "provider": "pi-local", "model_observed": "example-local"}
    seq = iter(verifies)
    rec = vl.run_loop(tmp_path, agent="example-game-engineer", task="TASK", cwd="/p", project_id="demo",
                      project_root="/p", profile_id="unity-editmode", profile={}, run_fn=run_fn,
                      max_repairs=max_repairs, verify_fn=lambda *a: next(seq))
    return rec, briefs


FAIL = {"status": "compile_error", "steps": [{"id": "editmode", "status": "compile_error",
        "compile_errors": [{"file": "A.cs", "line": 1, "code": "CS1002", "message": "; expected"}]}]}
PASS = {"status": "passed", "steps": [{"id": "editmode", "status": "passed", "counts": {"passed": 5, "total": 5}}]}


def test_loop_repairs_with_diagnostics_then_passes(tmp_path):
    rec, briefs = _loop(tmp_path, [FAIL, PASS])
    assert rec["stop_reason"] == "passed" and len(rec["attempts"]) == 2
    assert "A.cs(1): CS1002" in briefs[1] and briefs[1].startswith("TASK")
    assert rec["verdict"]["profile_passed"] and "owner acceptance" in rec["verdict"]["not_claimed"]
    assert json.loads((tmp_path / "loops" / f"{rec['loop_id']}.json").read_text())["stop_reason"] == "passed"


def test_loop_stops_after_max_repairs(tmp_path):
    rec, briefs = _loop(tmp_path, [FAIL, FAIL, FAIL], max_repairs=2)
    assert rec["stop_reason"] == "repairs_exhausted" and len(briefs) == 3
    assert not rec["verdict"]["profile_passed"]


def test_loop_caps_repairs_hard(tmp_path):
    rec, briefs = _loop(tmp_path, [FAIL] * 10, max_repairs=99)
    assert len(briefs) == vl.HARD_MAX_REPAIRS + 1


def test_loop_blocked_and_worker_failure_are_not_passes(tmp_path):
    rec, _ = _loop(tmp_path, [{"status": "blocked", "reason": "editor open", "steps": []}])
    assert rec["stop_reason"] == "blocked" and not rec["verdict"]["profile_passed"]
    rec, _ = _loop(tmp_path, [PASS], job_status="refused")
    assert rec["stop_reason"] == "worker_failed" and not rec["verdict"]["profile_passed"]


def test_unitemised_compile_failure_is_compile_error_not_not_run():
    log = "Assembly has duplicate references: A (X.asmdef)\nScripts have compiler errors.\n"
    r = vl.evaluate_unity_step(log, None)
    assert r["status"] == "compile_error" and r["log_hints"]


def test_a_system_that_cannot_name_the_open_file_never_looks_like_an_unchanged_project(tmp_path, monkeypatch):
    """An empty snapshot before and after would call every weakened test unchanged."""
    (tmp_path / "test_a.py").write_text("def test_a(): assert True\n")
    monkeypatch.setattr(vl.vsandbox, "opened_path", lambda fd: None)
    with pytest.raises(AtlasError, match="cannot tell") as e:
        vl.snapshot(str(tmp_path), ["*.py"])
    assert e.value.code == "isolation_unavailable"          # what every front door already explains


def test_linux_names_the_open_file_through_proc(tmp_path, monkeypatch):
    from atlas_core import paths, platforms
    asked = []
    monkeypatch.setattr(platforms, "fcntl", None)
    monkeypatch.setattr(paths.os, "readlink", lambda p: asked.append(p) or str(tmp_path / "x"))
    assert paths.opened_path(7) == tmp_path / "x" and asked == ["/proc/self/fd/7"]


PASS_WITH_SKIP = {"status": "passed", "steps": [
    {"id": "unit", "status": "passed", "counts": {"total": 5, "passed": 5}},
    {"id": "device", "status": "skipped", "reason": "flutter CLI not found in PATH"}]}


def _loop_full(tmp_path, verifies, profile=None, project_root="/p", max_repairs=2, job_status="succeeded"):
    briefs = []

    def run_fn(agent, brief, **kw):
        briefs.append(brief)
        return {"job_id": f"j{len(briefs)}", "status": job_status, "provider": "pi-local", "model_observed": "example-local"}
    seq = iter(verifies)
    rec = vl.run_loop(tmp_path, agent="example-game-engineer", task="TASK", cwd="/p", project_id="demo",
                      project_root=project_root, profile_id="unity-editmode", profile=profile or {},
                      run_fn=run_fn, max_repairs=max_repairs, verify_fn=lambda *a: next(seq))
    return rec, briefs


def test_verdict_claims_only_passed_steps_and_lists_skipped(tmp_path):
    rec, _ = _loop_full(tmp_path, [PASS_WITH_SKIP])
    assert rec["stop_reason"] == "passed" and rec["verdict"]["profile_passed"]
    assert rec["verdict"]["claims"] == ["profile 'unity-editmode' passed: unit"]
    assert rec["verdict"]["skipped_steps"] == [{"id": "device", "reason": "flutter CLI not found in PATH"}]


def test_verdict_lists_no_skipped_steps_and_no_advisory_failures_when_there_are_none(tmp_path):
    rec, _ = _loop_full(tmp_path, [PASS])
    assert rec["verdict"]["skipped_steps"] == [] and rec["verdict"]["advisory_failures"] == []
    rec, _ = _loop_full(tmp_path, [FAIL, FAIL, FAIL], job_status="refused")
    assert rec["verdict"]["skipped_steps"] == [] and rec["verdict"]["advisory_failures"] == []


def test_failed_deterministic_check_is_advice_and_never_changes_the_stop(tmp_path):
    (tmp_path / "bad.json").write_text("{not json")
    (tmp_path / "good.json").write_text("{}")
    profile = {"deterministic_checks": [{"kind": "json_valid", "path": "bad.json"},
                                        {"kind": "file_exists", "path": "good.json"}]}
    rec, _ = _loop_full(tmp_path, [PASS], profile=profile, project_root=str(tmp_path))
    assert rec["stop_reason"] == "passed" and rec["verdict"]["profile_passed"]
    assert rec["verdict"]["claims"] == ["profile 'unity-editmode' passed: editmode"]
    assert rec["verdict"]["advisory_failures"] == ["json_valid bad.json"]


def test_ledger_event_names_the_machine_verifier_and_counts_skipped_steps(tmp_path):
    from atlas_core import contribution
    _loop_full(tmp_path, [PASS_WITH_SKIP])
    events = [e for e in contribution.load_events(tmp_path, "demo") if e["event_type"] == "verification_observed"]
    assert len(events) == 1
    ev = events[0]
    assert ev["verifier_kind"] == "machine" and ev["verifier"] == "profile:unity-editmode"
    assert ev["checks_skipped"] == 1 and ev["tests_executed"] == 5
    assert "independent" not in ev                       # the loop cannot know who wrote the tests


def test_ledger_event_has_no_tests_executed_when_no_step_has_counts(tmp_path):
    from atlas_core import contribution
    _loop_full(tmp_path, [FAIL, FAIL, FAIL])
    events = [e for e in contribution.load_events(tmp_path, "demo") if e["event_type"] == "verification_observed"]
    assert len(events) == 3
    assert all("tests_executed" not in ev and ev["checks_skipped"] == 0 for ev in events)


def test_snapshot_diff_reports_changed_files_only(tmp_path):
    (tmp_path / "A").mkdir()
    (tmp_path / "A" / "x.cs").write_text("a\n")
    (tmp_path / "A" / "y.cs").write_text("same\n")
    before = vl.snapshot(str(tmp_path), ["A/*.cs"])
    (tmp_path / "A" / "x.cs").write_text("b\n")
    d = vl.snapshot_diff(before, vl.snapshot(str(tmp_path), ["A/*.cs"]))
    assert d["files"] == ["A/x.cs"] and "-a" in d["diff"] and "+b" in d["diff"]
