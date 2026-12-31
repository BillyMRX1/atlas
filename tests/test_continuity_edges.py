"""Focused edge-case pytest checks for continuity lease & verification helpers."""
from __future__ import annotations

from atlas_core import continuity, verification


class TestMatchesTypeAndStrictEqual:
    """1. _matches_type() and _strict_equal() edge cases."""

    def test_bool_vs_int(self):
        # True must NOT match type "int", False must NOT match "int"
        assert verification.matches_type(True, "bool") is True
        assert verification.matches_type(1, "int") is True
        assert verification.matches_type(True, "int") is False
        assert verification.matches_type(1, "bool") is False

        # _strict_equal: True != 1, False != 0
        assert verification.strict_equal(True, 1) is False
        assert verification.strict_equal(1, True) is False
        assert verification.strict_equal(False, 0) is False
        assert verification.strict_equal(0, False) is False
        # But True == True, 1 == 1
        assert verification.strict_equal(True, True) is True
        assert verification.strict_equal(1, 1) is True

    def test_float_vs_int(self):
        # _matches_type "float" requires exactly float, not int
        assert verification.matches_type(1.0, "float") is True
        assert verification.matches_type(1, "float") is False
        # _matches_type "int" requires exactly int, not float
        assert verification.matches_type(1.0, "int") is False
        assert verification.matches_type(1, "int") is True

    def test_number_accepts_int_float_rejects_bool(self):
        assert verification.matches_type(42, "number") is True
        assert verification.matches_type(3.14, "number") is True
        assert verification.matches_type(True, "number") is False
        assert verification.matches_type(False, "number") is False
        assert verification.matches_type("5", "number") is False


class TestCheckFields:
    """2. _check_fields() returning errors for missing field, wrong type, wrong value, non-dict."""

    def test_missing_required_field(self):
        errs = verification.check_fields(
            {"name": "ok"},
            req_fields=["name", "version"],
            exp_types={},
            exp_values={},
        )
        assert len(errs) == 1
        assert "version" in errs[0]

    def test_wrong_type(self):
        errs = verification.check_fields(
            {"count": "not_int"},
            req_fields=[],
            exp_types={"count": "int"},
            exp_values={},
        )
        assert len(errs) == 1
        assert "count" in errs[0]
        assert "int" in errs[0]

    def test_wrong_value(self):
        errs = verification.check_fields(
            {"status": "running"},
            req_fields=[],
            exp_types={},
            exp_values={"status": "done"},
        )
        assert len(errs) == 1
        assert "status" in errs[0]

    def test_non_dict_payload(self):
        errs = verification.check_fields(
            ["not", "a", "dict"],
            req_fields=["x"],
            exp_types={"x": "str"},
            exp_values={"x": "val"},
        )
        assert len(errs) == 1
        assert "object" in errs[0].lower() or "require" in errs[0].lower()


class TestSafeProjectFile:
    """3. _safe_project_file() rejecting dangerous paths."""

    def test_empty_path(self, tmp_path):
        resolved, err = verification.safe_project_file(tmp_path, "")
        assert resolved is None
        assert err is not None

    def test_leading_slash(self, tmp_path):
        resolved, err = verification.safe_project_file(tmp_path, "/etc/passwd")
        assert resolved is None
        assert err is not None

    def test_dotdot_escaping(self, tmp_path):
        resolved, err = verification.safe_project_file(tmp_path, "../outside.txt")
        assert resolved is None
        assert err is not None

    def test_backslash_rejected(self, tmp_path):
        resolved, err = verification.safe_project_file(tmp_path, "sub\\file.txt")
        assert resolved is None
        assert err is not None

    def test_symlink_rejected(self, tmp_path):
        real = tmp_path / "real.txt"
        real.write_text("content")
        link = tmp_path / "link.txt"
        link.symlink_to(real)
        resolved, err = verification.safe_project_file(tmp_path, "link.txt")
        assert resolved is None
        assert err is not None
        assert "symlink" in err.lower()


class TestTaskSummaryOf:
    """4. _task_summary_of() formatting command steps, agent steps, and empty work."""

    def test_command_step(self):
        data = {"work": [{"kind": "command", "id": "build", "command": "make all"}]}
        result = continuity._task_summary_of(data)
        assert "build" in result
        assert "command" in result
        assert "make all" in result

    def test_agent_step(self):
        data = {"work": [{"kind": "agent", "id": "review", "agent": "reviewer", "task": "check code"}]}
        result = continuity._task_summary_of(data)
        assert "review" in result
        assert "agent" in result
        assert "reviewer" in result
        assert "check code" in result

    def test_empty_work_list(self):
        data = {"name": "my project", "work": []}
        result = continuity._task_summary_of(data)
        assert result == "my project"

    def test_empty_work_falls_back_to_id(self):
        data = {"id": "proj-42", "work": []}
        result = continuity._task_summary_of(data)
        assert result == "proj-42"