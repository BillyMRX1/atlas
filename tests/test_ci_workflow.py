"""The workflow tries the sandboxes on real Linux and Windows machines, and a skipped trial fails there."""
import fnmatch
import re
import tomllib
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]
FLOW = yaml.safe_load((REPO / ".github/workflows/tests.yml").read_text(encoding="utf-8"))


def test_the_sandbox_jobs():
    job = FLOW["jobs"]["sandbox"]
    assert set(job["strategy"]["matrix"]["os"]) == {"ubuntu-latest", "windows-latest"} and job["strategy"]["fail-fast"] is False and job["timeout-minutes"] <= 45
    text = " ".join(str(s.get("run", "")) for s in job["steps"])
    started = re.findall(r"tests/test_[\w*]+\.py", text)
    for system, wanted in tomllib.loads((REPO / "dev/sandbox-tests.toml").read_text(encoding="utf-8")).items():
        for identity in [*wanted["required"], *wanted["may_skip"]]:
            file, _, name = identity.partition("::")
            assert any(fnmatch.fnmatch(file, pattern) for pattern in started), (system, file)
            assert f"def {name}(" in (REPO / file).read_text(encoding="utf-8"), (system, identity)
    assert "bubblewrap" in text and "ATLAS_VM" in str(job)
    for never in ("sysctl", "apparmor", "--privileged", "continue-on-error"):
        assert never not in str(job).lower(), never
    gate = [s for s in job["steps"] if "dev/sandbox_gate.py" in str(s.get("run", ""))]
    assert len(gate) == 1 and gate[0]["if"] == "always()" and "--junitxml" in text          # a trial that was skipped must not look green


def test_every_real_trial_is_required():
    """A test that runs only on the real system may not be left out of the list."""
    lists = tomllib.loads((REPO / "dev/sandbox-tests.toml").read_text(encoding="utf-8"))
    for system, files in {"linux": ("test_bubble.py", "test_owned_linux.py"), "windows": ("test_cage.py",)}.items():
        for file in files:
            for name in re.findall(r"^def (test_real_\w+)\(", (REPO / "tests" / file).read_text(encoding="utf-8"), re.M):
                assert f"tests/{file}::{name}" in lists[system]["required"], name


def test_the_workflow_stays_read_only():
    assert FLOW["permissions"] == {"contents": "read"} and "secrets." not in (REPO / ".github/workflows/tests.yml").read_text(encoding="utf-8")
    for job in FLOW["jobs"].values():
        for s in job["steps"]:
            assert "uses" not in s or len(s["uses"].split("@")[1]) == 40
