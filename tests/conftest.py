"""Every test runs against a disposable copy of the canonical folder and a fake
HOME. Nothing here may touch the real ~/.claude, ~/.codex, ~/.gemini, ~/.pi."""
import shutil
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]


def _shipped_digest() -> dict:
    from atlas_core.fsutil import sha256_file
    dirs = ("core/atlas_core", "schemas", "defaults", "sandbox", "templates", "integrations", "providers", "skills/atlas", "starter", "gui", "bin")
    return {str(f.relative_to(REPO)): sha256_file(f) for d in dirs for f in (REPO / d).rglob("*") if f.is_file() and "__pycache__" not in f.parts}


@pytest.fixture(scope="session", autouse=True)
def shipped_files_stay_untouched():
    """Tests read the shipped files in place; a test that writes to them would corrupt the repository."""
    before = _shipped_digest()
    yield
    after = _shipped_digest()
    changed = sorted(f for f in before.keys() | after.keys() if before.get(f) != after.get(f))
    assert not changed, f"tests modified shipped files in {changed}"


@pytest.fixture
def atlas_env(tmp_path, monkeypatch):
    """A freshly initialized Atlas home with synthetic configuration. Nothing is copied from the code: shipped
    resources are read in place, and no file of the person running the tests is used."""
    root, home = tmp_path / "atlas", tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("ATLAS_HOME", str(root))
    monkeypatch.setenv("ATLAS_TARGET_HOME", str(home))
    monkeypatch.setenv("HOME", str(home))
    runtime = tmp_path / "runtime"          # this code stands in for the active release
    runtime.mkdir()
    from atlas_core import platforms
    platforms.make_link(runtime / "current", str(REPO))
    monkeypatch.setenv("ATLAS_RUNTIME_DIR", str(runtime))
    monkeypatch.setenv("ATLAS_COORDINATION_DIR", str(tmp_path / "coordination"))
    monkeypatch.delenv("ATLAS_DELEGATION_DEPTH", raising=False)
    from atlas_core import home as atlas_home
    from atlas_core.paths import AtlasPaths
    p = AtlasPaths.from_env()
    atlas_home.init(p)
    for f in (REPO / "tests" / "fixtures" / "config").glob("*.yaml"):
        shutil.copy2(f, root / "config" / f.name)
    assert str(p.home).startswith(str(tmp_path)), "fixture HOME must be disposable"
    return p


def write_skill(base: Path, name: str, desc: str = "A synthetic test skill.") -> Path:
    d = base / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {desc}\n---\n\n# {name}\n\nBody.\n")
    return d


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    """A failed test on a machine nobody can log in to: also say what its jobs wrote themselves."""
    report = yield
    base = item.funcargs.get("tmp_path") if hasattr(item, "funcargs") else None
    if report.when == "call" and report.failed and base is not None:
        found = [f for pattern in ("*.stderr.txt", "*.err", "supervisor*.log", "hosts.log") for f in Path(base).rglob(pattern) if f.is_file()]
        for f in found[:6]:
            report.sections.append((f"written by the job: {f.name}", f.read_text(encoding="utf-8", errors="replace")[-3000:]))
    return report
