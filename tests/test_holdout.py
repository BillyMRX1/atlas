"""Holdout regression tests for atlas_core.verification.

Each case drives the real public API and requires rejection of a
false-success pattern. No subprocesses, no hardcoded paths; only tmp_path.
"""
from __future__ import annotations

import json
import os
import time

from atlas_core import verification as v


def _write_report(tmp_path, data: dict) -> str:
    (tmp_path / "tests.json").write_text(json.dumps(data), encoding="utf-8")
    return "tests.json"


def test_nested_bool_not_number(tmp_path):
    """bool must never satisfy a numeric expectation inside parsed artifacts."""
    (tmp_path / "report.json").write_text(
        json.dumps({"summary": {"passed": True}, "passed_count": True}),
        encoding="utf-8")
    result = v.check_artifact(
        tmp_path,
        {"path": "report.json", "format": "json",
         "expected_types": {"passed_count": "number", "summary": "dict"}},
    )
    assert result["ok"] is False
    assert "expected number" in result["error"]
    # And at the primitive level: bool is never a number, True != 1.
    assert v.matches_type(True, "number") is False
    assert v.strict_equal(True, 1) is False


def test_malformed_test_counters_rejected(tmp_path):
    rel = _write_report(tmp_path, {"passed": True, "failed": "three", "errors": 0})
    result = v.check_tests(tmp_path, {"path": rel, "max_failed": 0, "min_passed": 1})
    assert result["ok"] is False
    assert "non-numeric counters" in result["error"]


def test_negative_test_counters_rejected(tmp_path):
    rel = _write_report(tmp_path, {"passed": True, "passed_count": -5, "failed": 0, "errors": 0})
    result = v.check_tests(tmp_path, {"path": rel, "max_failed": 0, "min_passed": 1})
    assert result["ok"] is False
    assert "passed" in result["error"]


def test_stale_test_report_rejected(tmp_path):
    rel = _write_report(tmp_path, {"passed": True, "passed_count": 3, "failed": 0, "errors": 0})
    old = time.time() - 3600
    os.utime(tmp_path / rel, (old, old))
    result = v.check_tests(tmp_path, {"path": rel}, started_ts=time.time())
    assert result["ok"] is False
    assert result["stale"] is True
    assert "stale" in result["error"]


def test_empty_artifact_rejected(tmp_path):
    (tmp_path / "empty.json").write_text("", encoding="utf-8")
    result = v.check_artifact(tmp_path, {"path": "empty.json", "format": "json"})
    assert result["ok"] is False
    assert "empty or too small" in result["error"]


def test_failed_process_rejected(tmp_path):
    (tmp_path / "report.json").write_text(json.dumps({"done": True}), encoding="utf-8")
    task = {
        "id": "t1",
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%S+00:00"),
        "process_exit": 1,
        "acceptance_checks": [{"id": "c1", "artifact_path": "report.json"}],
    }
    result = v.verify_task_obj(tmp_path, task)
    assert result["ok"] is False
    assert result["process_ok"] is False
    assert result["recommended_state"] != "verified"


def test_exit_zero_with_failing_checks_flags_false_success(tmp_path):
    (tmp_path / "report.json").write_text(json.dumps({"done": "maybe"}), encoding="utf-8")
    task = {
        "id": "t2",
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%S+00:00"),
        "process_exit": 0,
        "acceptance_checks": [
            {"id": "c1", "artifact_path": "report.json",
             "expected_values": {"done": True}}
        ],
    }
    result = v.verify_task_obj(tmp_path, task)
    assert result["false_success_detected"] is True
    assert result["recommended_state"] == "correction_required"


def test_visual_claim_without_human_acceptance_rejected():
    honesty = v.check_category_honesty(
        ["visual_inspection"],
        ["visual_inspection"],
        has_screenshot_only=True,
        human_accepted=False,
    )
    assert honesty["ok"] is False
    assert any("human acceptance" in msg for msg in honesty["violations"])
    # Same claim with explicit human acceptance is the only honest path.
    assert v.check_category_honesty(
        ["visual_inspection"], ["visual_inspection"],
        has_screenshot_only=True, human_accepted=True,
    )["ok"] is True
