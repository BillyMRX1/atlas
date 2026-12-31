"""Deterministic verification of deliverables: path safety, strict type/value
checks, artifact/test/compilation reports, write scope, category honesty,
task-level false-success detection and lifecycle classification (fakes only)."""
import hashlib
import json
import os
import time

import pytest

from atlas_core import verification as v

OLD_EPOCH = 1_000_000  # a deliberately ancient mtime for staleness tests


def _write(root, rel, content):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    return p


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _stale(p):
    os.utime(p, (OLD_EPOCH, OLD_EPOCH))
    return p


# ---------------------------------------------------------------------------
# 1. safe_project_file()
# ---------------------------------------------------------------------------

def test_safe_project_file_accepts_valid_relative_file(tmp_path):
    p = _write(tmp_path, "reports/out.json", "{}")
    resolved, err = v.safe_project_file(tmp_path, "reports/out.json")
    assert err is None and resolved == p.resolve()


@pytest.mark.parametrize("rel", [
    "", "   ", "/etc/passwd", "\\etc\\passwd", "a\\b.txt",
    "../outside.txt", "reports/../../outside.txt", "..",
])
def test_safe_project_file_rejects_unsafe_paths(tmp_path, rel):
    resolved, err = v.safe_project_file(tmp_path, rel)
    assert resolved is None
    assert err == "invalid or escaping artifact path"


def test_safe_project_file_missing(tmp_path):
    resolved, err = v.safe_project_file(tmp_path, "nope/missing.json")
    assert resolved is None and err == "missing"


def test_safe_project_file_rejects_symlink(tmp_path):
    real = _write(tmp_path, "real/target.txt", "data")
    link = tmp_path / "link.txt"
    link.symlink_to(real)
    resolved, err = v.safe_project_file(tmp_path, "link.txt")
    assert resolved is None and err == "artifact is a symlink"


def test_safe_project_file_rejects_escape_through_symlinked_dir(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret", encoding="utf-8")
    (proj / "link").symlink_to(outside)
    resolved, err = v.safe_project_file(proj, "link/secret.txt")
    assert resolved is None and err in ("artifact is a symlink", "path escapes project root")


# ---------------------------------------------------------------------------
# 2. matches_type() / strict_equal()
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("val,expected,ok", [
    (True, "bool", True), (1, "bool", False), ("true", "bool", False),
    (1, "int", True), (True, "int", False), (1.0, "int", False),
    (1.0, "float", True), (1, "float", False), (True, "float", False),
    (1, "number", True), (1.5, "number", True), (True, "number", False),
    ("s", "str", True), (1, "str", False),
    ([], "list", True), ({}, "dict", True), (None, "list", False),
    (1, "unknown_type", False),
])
def test_matches_type_is_strict(val, expected, ok):
    assert v.matches_type(val, expected) is ok


@pytest.mark.parametrize("a,b,ok", [
    (True, True, True), (False, False, True), (1, 1, True), ("a", "a", True),
    (True, 1, False), (1, True, False), (False, 0, False), (0, False, False),
    ("1", 1, False), ([1], [1], True),
])
def test_strict_equal_never_equates_bool_with_int(a, b, ok):
    assert v.strict_equal(a, b) is ok


# ---------------------------------------------------------------------------
# 3. check_artifact()
# ---------------------------------------------------------------------------

def test_check_artifact_valid_json(tmp_path):
    _write(tmp_path, "out.json", json.dumps({"status": "done", "count": 3}))
    r = v.check_artifact(tmp_path, {"path": "out.json", "format": "json",
                                    "required_fields": ["status", "count"]})
    assert r["ok"] is True and r["stale"] is False and r["sha256"]


def test_check_artifact_valid_yaml(tmp_path):
    _write(tmp_path, "out.yaml", "status: done\n")
    r = v.check_artifact(tmp_path, {"path": "out.yaml", "format": "yaml",
                                    "required_fields": ["status"]})
    assert r["ok"] is True


def test_check_artifact_invalid_json(tmp_path):
    _write(tmp_path, "out.json", "{not valid json")
    r = v.check_artifact(tmp_path, {"path": "out.json", "format": "json"})
    assert r["ok"] is False and "invalid JSON" in r["error"]


def test_check_artifact_invalid_yaml(tmp_path):
    _write(tmp_path, "out.yaml", "status: [done")  # unterminated flow sequence
    r = v.check_artifact(tmp_path, {"path": "out.yaml", "format": "yaml"})
    assert r["ok"] is False and "invalid YAML" in r["error"]


def test_check_artifact_empty_file(tmp_path):
    _write(tmp_path, "out.json", "")
    r = v.check_artifact(tmp_path, {"path": "out.json"})
    assert r["ok"] is False and "empty or too small" in r["error"]


def test_check_artifact_min_bytes(tmp_path):
    p = _write(tmp_path, "out.txt", "hi")
    assert v.check_artifact(tmp_path, {"path": "out.txt", "min_bytes": 2})["ok"] is True
    r = v.check_artifact(tmp_path, {"path": "out.txt", "min_bytes": 99})
    assert r["ok"] is False and "empty or too small" in r["error"]
    assert v.check_artifact(tmp_path, {"path": "out.txt", "min_bytes": "abc"})["ok"] is False


def test_check_artifact_expected_sha256(tmp_path):
    data = b'{"status": "done"}'
    _write(tmp_path, "out.json", data.decode())
    spec = {"path": "out.json", "expected_sha256": _sha(data)}
    assert v.check_artifact(tmp_path, spec)["ok"] is True
    spec["expected_sha256"] = _sha(b"other")
    r = v.check_artifact(tmp_path, spec)
    assert r["ok"] is False and "identity mismatch" in r["error"] and r["sha256"] == _sha(data)


def test_check_artifact_pre_run_sha_unchanged_is_stale(tmp_path):
    data = b"unchanged content"
    p = _write(tmp_path, "out.txt", data.decode())
    r = v.check_artifact(tmp_path, {"path": "out.txt", "pre_run_sha256": _sha(data)})
    assert r["ok"] is False and r["stale"] is True and "pre_run_sha256" in r["error"]
    p.write_text("changed", encoding="utf-8")
    assert v.check_artifact(tmp_path, {"path": "out.txt",
                                       "pre_run_sha256": _sha(data)})["ok"] is True


def test_check_artifact_mtime_before_started_is_stale(tmp_path):
    p = _stale(_write(tmp_path, "out.txt", "content"))
    r = v.check_artifact(tmp_path, {"path": "out.txt"}, started_ts=time.time())
    assert r["ok"] is False and r["stale"] is True and "before task started_at" in r["error"]
    assert v.check_artifact(tmp_path, {"path": "out.txt"})["ok"] is True  # no started_ts -> no staleness


def test_check_artifact_required_fields_missing_or_empty(tmp_path):
    _write(tmp_path, "out.json", json.dumps({"status": "", "other": "x"}))
    r = v.check_artifact(tmp_path, {"path": "out.json", "format": "json",
                                    "required_fields": ["status", "absent"]})
    assert r["ok"] is False and "missing or empty required fields" in r["error"]


def test_check_artifact_wrong_type_bool_is_not_int(tmp_path):
    _write(tmp_path, "out.json", json.dumps({"count": True}))
    r = v.check_artifact(tmp_path, {"path": "out.json", "format": "json",
                                    "expected_types": {"count": "int"}})
    assert r["ok"] is False and "expected int" in r["error"]


def test_check_artifact_wrong_value_strict(tmp_path):
    _write(tmp_path, "out.json", json.dumps({"ok": 1}))
    r = v.check_artifact(tmp_path, {"path": "out.json", "format": "json",
                                    "expected_values": {"ok": True}})
    assert r["ok"] is False and "!= expected True" in r["error"]
    _write(tmp_path, "out.json", json.dumps({"ok": True}))
    assert v.check_artifact(tmp_path, {"path": "out.json", "format": "json",
                                       "expected_values": {"ok": True}})["ok"] is True


def test_check_artifact_missing_file(tmp_path):
    r = v.check_artifact(tmp_path, {"path": "ghost.json"})
    assert r["ok"] is False and r["error"] == "missing"


@pytest.mark.parametrize("spec", ["not-a-dict", 42, ["path"], None])
def test_check_artifact_malformed_spec(tmp_path, spec):
    r = v.check_artifact(tmp_path, spec)
    assert r["ok"] is False and "malformed artifact spec" in r["error"]
    assert r["stale"] is False


# ---------------------------------------------------------------------------
# 4. check_tests()
# ---------------------------------------------------------------------------

def _test_report(tmp_path, data, stale=False):
    p = _write(tmp_path, "tests.json", json.dumps(data))
    if stale:
        _stale(p)
    return p


def test_check_tests_passing(tmp_path):
    _test_report(tmp_path, {"passed": True, "failed": 0, "errors": 0, "passed_count": 5})
    r = v.check_tests(tmp_path, {"path": "tests.json", "max_failed": 0, "min_passed": 1})
    assert r["ok"] is True and r["passed_count"] == 5 and r["stale"] is False


def test_check_tests_failed_over_max(tmp_path):
    _test_report(tmp_path, {"passed": False, "failed": 3, "errors": 0, "passed_count": 1})
    r = v.check_tests(tmp_path, {"path": "tests.json", "max_failed": 2})
    assert r["ok"] is False and "tests failed requirement" in r["error"]


def test_check_tests_errors_nonzero(tmp_path):
    _test_report(tmp_path, {"passed": True, "failed": 0, "errors": 2, "passed_count": 9})
    r = v.check_tests(tmp_path, {"path": "tests.json", "max_failed": 0, "min_passed": 1})
    assert r["ok"] is False


def test_check_tests_passed_below_minimum(tmp_path):
    _test_report(tmp_path, {"passed": True, "failed": 0, "errors": 0, "passed_count": 0})
    r = v.check_tests(tmp_path, {"path": "tests.json", "max_failed": 0, "min_passed": 3})
    assert r["ok"] is False and "passed=0<3" in r["error"]


def test_check_tests_stale_report(tmp_path):
    _test_report(tmp_path, {"passed": True, "failed": 0, "errors": 0, "passed_count": 5}, stale=True)
    r = v.check_tests(tmp_path, {"path": "tests.json"}, started_ts=time.time())
    assert r["ok"] is False and r["stale"] is True and "stale test report" in r["error"]


def test_check_tests_non_dict_report_and_bad_counters(tmp_path):
    _write(tmp_path, "tests.json", "[1, 2, 3]")
    r = v.check_tests(tmp_path, {"path": "tests.json"})
    assert r["ok"] is False and "JSON object" in r["error"]
    _write(tmp_path, "bad.json", json.dumps({"failed": "lots"}))
    r = v.check_tests(tmp_path, {"path": "bad.json"})
    assert r["ok"] is False and "non-numeric counters" in r["error"]


# ---------------------------------------------------------------------------
# 5. check_compilation()
# ---------------------------------------------------------------------------

def _compile_report(tmp_path, data, stale=False):
    p = _write(tmp_path, "build.json", json.dumps(data))
    if stale:
        _stale(p)
    return p


def test_check_compilation_success_int_and_list_forms(tmp_path):
    _compile_report(tmp_path, {"exit_code": 0, "error_count": 0})
    r = v.check_compilation(tmp_path, {"path": "build.json"})
    assert r["ok"] is True and r["exit_code"] == 0 and r["error_count"] == 0
    _compile_report(tmp_path, {"exit_code": 0, "errors": []})
    assert v.check_compilation(tmp_path, {"path": "build.json"})["ok"] is True


def test_check_compilation_nonzero_exit(tmp_path):
    _compile_report(tmp_path, {"exit_code": 1, "error_count": 0})
    r = v.check_compilation(tmp_path, {"path": "build.json"})
    assert r["ok"] is False and "exit_code=1" in r["error"]


def test_check_compilation_nonzero_errors_list(tmp_path):
    _compile_report(tmp_path, {"exit_code": 0, "errors": ["syntax error", "type error"]})
    r = v.check_compilation(tmp_path, {"path": "build.json"})
    assert r["ok"] is False and r["error_count"] == 2


def test_check_compilation_non_integer_exit_code(tmp_path):
    _compile_report(tmp_path, {"exit_code": "0", "error_count": 0})
    r = v.check_compilation(tmp_path, {"path": "build.json"})
    assert r["ok"] is False and "integer exit_code" in r["error"]


def test_check_compilation_stale_report(tmp_path):
    _compile_report(tmp_path, {"exit_code": 0, "error_count": 0}, stale=True)
    r = v.check_compilation(tmp_path, {"path": "build.json"}, started_ts=time.time())
    assert r["ok"] is False and r["stale"] is True and "stale compilation report" in r["error"]


# ---------------------------------------------------------------------------
# 6. check_write_scope()
# ---------------------------------------------------------------------------

def test_write_scope_exact_match(tmp_path):
    r = v.check_write_scope(["src/main.py"], ["src/main.py"])
    assert r["ok"] is True and r["checked_count"] == 1 and r["unauthorized"] == []


def test_write_scope_glob_match():
    r = v.check_write_scope(["src/a.py", "src/b.py"], ["src/*.py"])
    assert r["ok"] is True


def test_write_scope_directory_prefix():
    r = v.check_write_scope(["src/sub/deep/x.py"], ["src/"])
    assert r["ok"] is True


def test_write_scope_unauthorized_file():
    r = v.check_write_scope(["src/ok.py", "other/evil.py"], ["src/"])
    assert r["ok"] is False and r["unauthorized"] == ["other/evil.py"]
    assert r["checked_count"] == 2


@pytest.mark.parametrize("entry", ["/etc/passwd", "../secret.txt", "src/../../secret.txt"])
def test_write_scope_absolute_and_traversal_never_authorized(entry):
    r = v.check_write_scope([entry], ["src/", "/etc/", ".."])
    assert r["ok"] is False
    assert len(r["unauthorized"]) == 1  # normalized-away or repr'd, never matched


# ---------------------------------------------------------------------------
# 7. check_category_honesty()
# ---------------------------------------------------------------------------

def test_honesty_invalid_category_rejected():
    r = v.check_category_honesty(["telepathy"], ["static_inspection"])
    assert r["ok"] is False
    assert any("invalid verification category 'telepathy'" in x for x in r["violations"])


@pytest.mark.parametrize("cat", ["runtime_testing", "integration_testing", "performance_measurement"])
def test_honesty_runtime_claims_require_matching_evidence(cat):
    r = v.check_category_honesty([cat], ["static_inspection"])
    assert r["ok"] is False
    assert any("static inspection alone" in x for x in r["violations"])


def test_honesty_visual_screenshot_only_without_human_fails():
    r = v.check_category_honesty(["visual_inspection"], ["visual_inspection"],
                                 has_screenshot_only=True, human_accepted=False)
    assert r["ok"] is False
    assert any("screenshot-only" in x for x in r["violations"])


def test_honesty_visual_passes_with_human_acceptance():
    r = v.check_category_honesty(["visual_inspection"], ["visual_inspection"],
                                 has_screenshot_only=True, human_accepted=True)
    assert r["ok"] is True and r["violations"] == []


def test_honesty_supported_claim_passes():
    r = v.check_category_honesty(["unit_testing"], ["unit_testing", "static_inspection"])
    assert r["ok"] is True


# ---------------------------------------------------------------------------
# 8. verify_task_obj()
# ---------------------------------------------------------------------------

def test_verify_exit_zero_missing_artifact_is_false_success(tmp_path):
    task = {"id": "t1", "process_exit": 0,
            "expected_artifacts": [{"path": "reports/out.json", "format": "json"}]}
    out = v.verify_task_obj(tmp_path, task)
    assert out["false_success_detected"] is True
    assert out["ok"] is False
    assert out["recommended_state"] == "correction_required"
    assert out["recommended_state"] in v.LIFECYCLE_STATES


def test_verify_nonzero_exit_is_not_false_success(tmp_path):
    task = {"id": "t2", "process_exit": 1,
            "expected_artifacts": [{"path": "missing.json"}]}
    out = v.verify_task_obj(tmp_path, task)
    assert out["false_success_detected"] is False
    assert out["process_ok"] is False and "process_exit 1" in out["process_error"]
    assert out["ok"] is False


def test_verify_worker_self_report_is_never_evidence(tmp_path):
    task = {"id": "t3", "worker_self_report": {"status": "all tests passed", "exit_code": 0}}
    out = v.verify_task_obj(tmp_path, task)
    assert out["has_checks"] is False
    assert out["ok"] is False
    assert out["recommended_state"] == "verification_pending"
    assert out["worker_self_report"]["counted_as_evidence"] is False
    assert out["worker_self_report"]["report"] == task["worker_self_report"]


def test_verify_task_without_any_checks_pending(tmp_path):
    out = v.verify_task_obj(tmp_path, {"id": "t4"})
    assert out["recommended_state"] == "verification_pending"
    assert "cannot verify completion" in out["reason"]


def test_verify_valid_task_recommends_verified(tmp_path):
    _write(tmp_path, "out.json", json.dumps({"status": "done"}))
    task = {"id": "t5", "process_exit": 0,
            "expected_artifacts": [{"path": "out.json", "format": "json",
                                    "required_fields": ["status"],
                                    "expected_values": {"status": "done"}}]}
    out = v.verify_task_obj(tmp_path, task)
    assert out["ok"] is True
    assert out["false_success_detected"] is False
    assert out["recommended_state"] == "verified"
    assert out["recommended_state"] in v.LIFECYCLE_STATES
    assert "verified_at" in out


def test_verify_unauthorized_write_recommends_blocked(tmp_path):
    _write(tmp_path, "out.json", json.dumps({"status": "done"}))
    task = {"id": "t6", "process_exit": 0,
            "expected_artifacts": [{"path": "out.json"}],
            "changed_files": ["src/ok.py", "outside/evil.py"],
            "allowed_write_scope": ["src/"]}
    out = v.verify_task_obj(tmp_path, task)
    assert out["ok"] is False
    assert out["recommended_state"] == "blocked"
    assert out["write_scope"]["ok"] is False


def test_verify_never_executes_shell_strings_in_tasks(tmp_path):
    marker = tmp_path / "pwned"
    task = {
        "id": "evil",
        "command": f"touch {marker}",
        "shell": f"touch {marker} && echo pwned > {marker}",
        "pre_run_command": f"touch {marker}",
        "expected_artifacts": [{"path": f"$(touch {marker})", "format": "json"}],
        "required_tests": {"path": f"`touch {marker}`"},
    }
    out = v.verify_task_obj(tmp_path, task)
    assert not marker.exists(), "verification must never execute shell strings"
    assert out["ok"] is False
    assert out["recommended_state"] in v.LIFECYCLE_STATES
