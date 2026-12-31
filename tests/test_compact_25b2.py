"""compact-result contract, incremental review and deterministic check regressions."""
import hashlib
import json

import pytest

from atlas_core import compact


# --------------------------------------------------------------------------- compact contract


def _record(**extra):
    rec = {
        "job_id": "j_" + "b" * 16, "status": "succeeded", "agent": "python-engineer",
        "provider": "pi-local", "requested_model": "local-model", "observed_model": "local-model",
        "duration_s": 12.5, "queued_s": 1.0, "exit_code": 0,
        "notes": ["kept the public API stable"],
        "result": {"handle": "h1", "bytes": 9000, "compact": "x" * 5000, "expires_at": "2027-01-01T00:00:00Z"},
        "output": {"received_bytes": 9000, "stored_bytes": 5000},
        "delivery": {"state": "complete", "parts": [{"id": "skill-a", "state": "delivered"}]},
    }
    rec.update(extra)
    return rec


def test_compact_contract_carries_every_required_field():
    c = compact.build_compact_result(_record())
    for key in ("task_identity", "worker_identity", "execution_status", "findings", "root_cause",
                "changed_files", "relevant_diffs", "artifact_references", "tests_performed",
                "verification_results", "remaining_risks", "missing_context",
                "escalation_requirement", "suggested_next_action", "expansion"):
        assert key in c, key
    assert c["task_identity"]["job_id"] == "j_" + "b" * 16
    assert c["execution_status"]["status"] == "succeeded"
    assert c["findings"] == ["kept the public API stable"]
    assert c["escalation_requirement"]["required"] is False
    # full evidence stays separately referenced, never duplicated
    assert "jobs/j_" in c["artifact_references"]["full_evidence"]
    assert len(c["artifact_references"]["preview"]) <= 400


def test_compact_failure_exposes_root_cause_and_escalation():
    c = compact.build_compact_result(_record(status="failed", error_category="tests_failed",
                                             error="2 tests failed", truncated=True))
    assert c["root_cause"]["category"] == "tests_failed"
    assert "2 tests failed" in c["root_cause"]["detail"]
    assert c["escalation_requirement"]["required"] is True
    assert any("truncated" in r for r in c["remaining_risks"])


def test_compact_missing_context_is_reported_not_hidden():
    c = compact.build_compact_result(_record(delivery={"state": "partial",
                                                        "parts": [{"id": "ref-b", "state": "missing"}]}))
    assert c["missing_context"]
    assert any("partial" in m for m in c["missing_context"])


def test_compact_unknown_stays_unknown():
    c = compact.build_compact_result({"job_id": "j1", "status": "succeeded"})
    assert c["changed_files"] == "unknown"
    assert c["tests_performed"] == "unknown"
    assert c["worker_identity"]["agent"] == "unknown"


# --------------------------------------------------------------------------- incremental review


def _tree(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("def f():\n    return 1\n")
    (tmp_path / "src" / "b.py").write_text("GREETING = 'hi'\n")
    (tmp_path / "report.json").write_text(json.dumps({"ok": True}))
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "HEAD").write_text("ref")
    return tmp_path


# --------------------------------------------------------------------------- deterministic checks


def test_deterministic_checks_pass_and_fail_honestly(tmp_path):
    (tmp_path / "data.json").write_text(json.dumps({"version": 2, "nested": {"ok": True}}))
    (tmp_path / "mod.py").write_text("def f():\n    return 1\n")
    (tmp_path / "bad.py").write_text("def (:\n")
    (tmp_path / "broken.json").write_text("{not json")
    digest = hashlib.sha256(b"exact").hexdigest()
    (tmp_path / "protected.bin").write_bytes(b"exact")
    (tmp_path / "tests.json").write_text(json.dumps({"passed": 10, "failed": 0}))

    results = compact.run_checks(tmp_path, [
        {"kind": "json_valid", "path": "data.json"},
        {"kind": "expected_values", "path": "data.json", "expect": {"version": 2, "nested.ok": True}},
        {"kind": "py_compile", "path": "mod.py"},
        {"kind": "sha256", "path": "protected.bin", "expected": digest},
        {"kind": "test_results", "path": "tests.json", "min_passed": 5, "max_failed": 0},
        {"kind": "file_exists", "path": "missing.txt"},
    ])
    by = {(c["kind"], c["path"]): c for c in results["checks"]}
    assert by[("json_valid", "data.json")]["ok"] is True
    assert by[("expected_values", "data.json")]["ok"] is True
    assert by[("py_compile", "mod.py")]["ok"] is True
    assert by[("sha256", "protected.bin")]["ok"] is True
    assert by[("test_results", "tests.json")]["ok"] is True
    assert by[("file_exists", "missing.txt")]["ok"] is False
    assert by[("file_exists", "missing.txt")]["category"] == "missing_artifact"
    assert results["ok"] is False
    assert "missing_artifact" in results["failed_categories"]


def test_deterministic_checks_classify_failures(tmp_path):
    (tmp_path / "broken.json").write_text("{oops")
    (tmp_path / "bad.py").write_text("def (:\n")
    (tmp_path / "wrong.json").write_text(json.dumps({"version": 1}))
    results = compact.run_checks(tmp_path, [
        {"kind": "json_valid", "path": "broken.json"},
        {"kind": "py_compile", "path": "bad.py"},
        {"kind": "expected_values", "path": "wrong.json", "expect": {"version": 2}},
        {"kind": "sha256", "path": "wrong.json", "expected": "0" * 64},
    ])
    cats = set(results["failed_categories"])
    assert {"invalid_json", "compile_error", "unexpected_value", "protected_integrity"} <= cats


def test_checks_reject_unsafe_and_symlink_paths(tmp_path, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside")
    (outside / "secret.json").write_text("{}")
    (tmp_path / "link.json").symlink_to(outside / "secret.json")
    results = compact.run_checks(tmp_path, [
        {"kind": "json_valid", "path": "../outside/secret.json"},
        {"kind": "json_valid", "path": "link.json"},
        {"kind": "run_shell", "path": "anything", "command": "rm -rf /"},  # unsupported kind
    ])
    assert all(not c["ok"] for c in results["checks"])
    assert any("unsupported" in (c["detail"] or "") for c in results["checks"])


def test_worker_supplied_commands_are_never_executed(tmp_path, monkeypatch):
    """A check dict carrying a command is rejected by kind, and no subprocess ever runs."""
    import subprocess
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: calls.append(a))
    (tmp_path / "x.json").write_text("{}")
    compact.run_checks(tmp_path, [{"kind": "json_valid", "path": "x.json",
                                   "command": "echo pwned", "post_hook": "echo pwned"}])
    assert calls == []


def test_test_results_unknown_counts_are_not_guessed(tmp_path):
    (tmp_path / "t.json").write_text(json.dumps({"something": "else"}))
    results = compact.run_checks(tmp_path, [{"kind": "test_results", "path": "t.json", "min_passed": 1}])
    assert results["checks"][0]["ok"] is False
    assert results["checks"][0]["detail"]["passed"] is None


# --------------------------------------------------------------------------- escalation


def test_escalation_advice_is_bounded():
    failed = {"checks": [{"ok": False, "category": "test_failure"}]}
    adv = compact.escalation_advice(failed, attempt=0, max_repairs=2)
    assert adv["escalate"] is False and adv["action"] == "correct_and_reverify"
    assert adv["remaining_repairs"] == 1
    adv2 = compact.escalation_advice(failed, attempt=2, max_repairs=2)
    assert adv2["escalate"] is True and "exhausted" in adv2["reason"]


def test_escalation_advice_escalates_unfixable_classes_immediately():
    for cat in ("protected_integrity", "missing_artifact"):
        adv = compact.escalation_advice({"checks": [{"ok": False, "category": cat}]}, attempt=0, max_repairs=3)
        assert adv["escalate"] is True, cat
        assert adv["remaining_repairs"] == 0


def test_escalation_advice_passes_clean_checks():
    adv = compact.escalation_advice({"checks": [{"ok": True, "category": None}]})
    assert adv["escalate"] is False and adv["action"] == "proceed_to_acceptance"


# --------------------------------------------------------------------------- payload measurement


# --------------------------------------------------------------------------- verify-loop integration


def test_verify_loop_attaches_deterministic_checks_when_profile_opts_in(tmp_path):
    from atlas_core import verify_loop
    (tmp_path / "report.txt").write_text("ok")
    result = verify_loop.run_loop(
        tmp_path, agent="a", task="t", cwd=".", project_id=None, project_root=str(tmp_path),
        profile_id="p",
        profile={"deterministic_checks": [
            {"kind": "file_exists", "path": "report.txt"},
            {"kind": "json_valid", "path": "missing.json"},
        ]},
        max_repairs=1,
        run_fn=lambda *a, **k: dict(status="succeeded", job_id="j1", exit_code=0),
        verify_fn=lambda *a: {"status": "passed", "steps": [{"id": "s", "status": "passed"}]})
    assert result["stop_reason"] == "passed"
    attempt = result["attempts"][-1]
    det = attempt["deterministic_checks"]
    assert det["ok"] is False
    assert "missing_artifact" in det["failed_categories"]
    adv = attempt["escalation_advice"]
    assert adv["escalate"] is True  # missing artifact: a worker retry cannot fix it
    assert adv["remaining_repairs"] == 0


def test_verify_loop_without_optin_is_unchanged(tmp_path):
    from atlas_core import verify_loop
    result = verify_loop.run_loop(
        tmp_path, agent="a", task="t", cwd=".", project_id=None, project_root=str(tmp_path),
        profile_id="p", profile={}, max_repairs=1,
        run_fn=lambda *a, **k: dict(status="succeeded", job_id="j1", exit_code=0),
        verify_fn=lambda *a: {"status": "passed", "steps": [{"id": "s", "status": "passed"}]})
    assert result["stop_reason"] == "passed"
    assert "deterministic_checks" not in result["attempts"][-1]
