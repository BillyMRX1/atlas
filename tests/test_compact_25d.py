"""A short report may leave out detail, never a failure; and an old review never vouches for something that changed."""
import json
import os

import pytest

from atlas_core import compact


@pytest.mark.parametrize("report,ok", [
    ({"passed": 10, "failed": 0}, True), ({"passed": 10, "failed": 0, "errors": 0}, True), ({"passed": 10, "failures": []}, True),
    ({"passed": 10, "failed": 0, "errors": 3}, False), ({"passed": 10, "failures": ["a"]}, False), ({"passed": 10, "error_count": 1}, False),
    ({"passed": 10}, False), ({"passed": 0, "failed": 0}, False), ({}, False), ({"passed": True, "failed": 0}, False)])
def test_a_test_report_counts_errors_and_must_name_failures(tmp_path, report, ok):
    (tmp_path / "r.json").write_text(json.dumps(report))
    assert compact.run_checks(tmp_path, [{"kind": "test_results", "path": "r.json"}])["ok"] is ok


@pytest.mark.parametrize("status", ["failed", "timeout", "cancelled", "lost", "blocked", "something new", None])
@pytest.mark.parametrize("extra", [{}, {"error_category": "quota", "error": "x" * 5000}, {"truncated": True}, {"output": {"missing_bytes": 7}}])
def test_no_failure_is_lost_in_the_short_form(status, extra):
    short = compact.build_compact_result({"job_id": "j", "status": status, "notes": ["a note"], **extra})
    assert short["execution_status"]["status"] == (status or "unknown") and short["escalation_requirement"]["required"] is True
    assert short["root_cause"]["category"] == extra.get("error_category") and short["findings"] == ["a note"]


@pytest.mark.parametrize("extra", [{"truncated": True}, {"output": {"missing_bytes": 7}}, {"output": {"still_open": True}}, {"cancel_requested": True}])
def test_an_incomplete_success_is_not_a_plain_success(extra):
    short = compact.build_compact_result({"job_id": "j", "status": "succeeded", **extra})
    assert short["escalation_requirement"]["required"] is True and short["remaining_risks"]


def test_a_cut_diff_says_so():
    assert compact.build_compact_result({"status": "succeeded", "diff": "x" * 9000})["relevant_diffs"]["truncated"] is True


def test_a_stored_job_keeps_the_way_to_its_full_result(tmp_path):
    stored = {"job_id": "j", "status": "succeeded", "handle": "r_1", "expires_at": "later", "compact": "x" * 900, "result_bytes": 12000}
    refs = compact.build_compact_result(stored)["artifact_references"]
    assert (refs["handle"], refs["result_bytes"], refs["expires_at"], refs["preview_is_complete"]) == ("r_1", 12000, "later", False)
    assert compact.build_compact_result(stored | {"compact": "ok"})["artifact_references"]["preview_is_complete"]
