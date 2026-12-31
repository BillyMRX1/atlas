"""The verification kits try the sandbox of their system for real, and judge it with the gate of dev/sandbox_gate.py."""
import importlib.util
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("atlas_kit_verify", REPO / "manual" / "verify.py")
verify = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(verify)

FOLDERS = ("core", "sandbox", "schemas", "defaults", "templates", "integrations", "providers", "skills", "starter", "gui", "bin", "dev", "tests", "examples")
TABLE = {"linux": {"required": ["tests/test_bubble.py::test_z", "tests/test_real_pi.py::test_a", "tests/test_bubble.py::test_y"]},
         "windows": {"required": ["tests/test_real_pi.py::test_b"]},
         "linux.may_skip": "tests/test_only_run.py::test_other_systems_refuse"}


def test_required_sorts_and_puts_the_real_pi_apart():
    assert verify.required("linux", TABLE) == (["tests/test_bubble.py::test_y", "tests/test_bubble.py::test_z"], ["tests/test_real_pi.py::test_a"])
    assert verify.required("windows", TABLE) == ([], ["tests/test_real_pi.py::test_b"])


def test_required_of_a_system_without_a_table():
    assert verify.required("macos", TABLE) == ([], [])
    assert verify.required("linux", {}) == ([], [])
    assert verify.required("linux", {"linux": {"required": []}}) == ([], [])


@pytest.mark.parametrize("state, got, detail", [
    ("passed", "PASSED", "1 required tests ran and passed"),
    ("skipped", "BLOCKED", "1 of 1 could not be tried: one"),
    ("unsupported", "BLOCKED", "1 of 1 could not be tried: one"),
    ("blocked", "BLOCKED", "1 of 1 could not be tried: one"),
    ("failed", "FAILED", "1 of 1 failed: one"),
])
def test_judge_reads_every_state_of_the_gate(state, got, detail):
    ids, found = ["tests/test_a.py::one"], {"tests/test_a.py::one": state}
    problems = [] if state == "passed" else [f"{state}: tests/test_a.py::one"]
    assert verify.judge(problems, found, ids) == (got, detail)


def test_judge_when_all_passed():
    ids = ["tests/test_a.py::one", "tests/test_a.py::two"]
    found = {i: "passed" for i in ids}
    assert verify.judge([], found, ids) == ("PASSED", "2 required tests ran and passed")


def test_judge_a_missing_test_could_not_be_tried():
    assert verify.judge(["missing: tests/test_a.py::one"], {}, ["tests/test_a.py::one"]) == ("BLOCKED", "1 of 1 could not be tried: one")


def test_judge_shows_at_most_three_names():
    ids = [f"tests/test_a.py::t{i}" for i in range(5)]
    found = dict.fromkeys(ids, "blocked")
    got, detail = verify.judge([], found, ids)
    assert got == "BLOCKED" and detail == "5 of 5 could not be tried: t0, t1, t2"


def test_judge_fails_on_a_failure_outside_the_list_when_nothing_is_missing():
    ids, found = ["tests/test_a.py::one"], {"tests/test_a.py::one": "passed"}
    got, detail = verify.judge(["failed: tests/test_b.py::two"], found, ids)
    assert got == "FAILED" and detail == "1 of 1 failed: two"


def test_judge_without_ids_is_blocked():
    got, detail = verify.judge([], {}, [])
    assert got == "BLOCKED" and detail


def test_the_kit_carries_the_committed_tree_for_linux_and_windows():
    text = (REPO / "manual/make_kits.py").read_text(encoding="utf-8")
    assert "TRIALS" not in text and "tests/sandbox/" not in text
    assert "git" in text and "ls-files" in text and 'f"src/{name}"' in text
    assert all(f'"{f}"' in text for f in FOLDERS)
    assert '"pyproject.toml"' in text and '"README.md"' in text and '"macos"' in text


def test_the_program_still_explains_itself():
    r = subprocess.run([sys.executable, str(REPO / "manual/verify.py"), "--help"], capture_output=True, text=True)
    assert r.returncode == 0 and "PASSED" in r.stdout and zipfile
