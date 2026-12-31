"""The verification kits try the sandbox of their system for real, and never call a skipped trial passed."""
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


@pytest.mark.parametrize("code, text, state", [
    (0, "........\n8 passed in 3.1s", "PASSED"), (0, "8 passed, 9 deselected in 3.1s", "PASSED"),
    (0, "ssssssss\n8 skipped in 0.1s", "BLOCKED"), (0, "7 passed, 1 skipped in 3s", "BLOCKED"), (5, "no tests ran in 0.1s", "BLOCKED"), (0, "", "BLOCKED"),
    (1, "1 failed, 7 passed in 9s", "FAILED"), (1, "1 failed, 7 skipped in 9s", "FAILED"), (2, "ERROR collecting", "FAILED"), (-1, "timed out", "FAILED"), (0, "0 passed in 1s", "BLOCKED"),
])
def test_only_a_trial_that_ran_completely_counts(code, text, state):
    got, detail = verify.trial(code, text)
    assert got == state and (detail or state == "PASSED")


def test_every_system_names_its_trials():
    assert set(verify.TRIALS) == {"macos", "linux", "windows"} and verify.TRIALS["macos"] == ()
    assert set(verify.TRIALS["linux"]) >= {"test_bubble.py", "test_linux_state.py", "test_only_run.py"} and verify.TRIALS["windows"] == ("test_cage.py",)
    assert all((REPO / "tests" / f).is_file() for names in verify.TRIALS.values() for f in names)


def test_the_kit_contains_them():
    text = (REPO / "manual/make_kits.py").read_text(encoding="utf-8")
    assert "TRIALS" in text and "tests/sandbox/" in text


def test_the_program_still_explains_itself():
    r = subprocess.run([sys.executable, str(REPO / "manual/verify.py"), "--help"], capture_output=True, text=True)
    assert r.returncode == 0 and "PASSED" in r.stdout and zipfile
