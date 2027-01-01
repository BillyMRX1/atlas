"""A real installed release: a real git clone, a real `uv sync`, and the installed program really starts."""

import contextlib
import os
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest

from atlas_core import platforms, release
from atlas_core.paths import AtlasPaths

REPO = Path(__file__).resolve().parents[1]      # the repository this test file lives in
IDENTITY = ["-c", "user.name=Atlas Tests", "-c", "user.email=tests@example.invalid", "-c", "commit.gpgsign=false"]


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *IDENTITY, *args],
                          capture_output=True, text=True, timeout=120)
    if proc.returncode != 0:
        pytest.fail(f"git {' '.join(args)} failed: {(proc.stderr or proc.stdout).strip()[-400:]}")
    return proc.stdout.strip()


def _prerequisites() -> None:
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    if shutil.which("uv") is None:
        pytest.skip("uv is not installed")
    if subprocess.run(["git", "-C", str(REPO), "rev-parse", "--git-dir"],
                      capture_output=True).returncode != 0:
        pytest.skip(f"{REPO} is not a git repository")


@pytest.fixture
def clone(tmp_path):
    """A real clone of this repository, with a letter like ä in its folder name."""
    _prerequisites()
    dest = tmp_path / "source ä"
    proc = subprocess.run(["git", "clone", "-q", "--no-hardlinks", str(REPO), str(dest)],
                          capture_output=True, text=True, timeout=600)
    if proc.returncode != 0:
        pytest.fail(f"git clone failed: {(proc.stderr or '').strip()[-400:]}")
    return dest


@pytest.fixture
def rel_env(tmp_path, monkeypatch):
    """AtlasPaths as tests/test_release.py builds it, entirely inside tmp_path, with a space in a folder name."""
    work = tmp_path / "at las"
    runtime = tmp_path / "run time"
    monkeypatch.setenv("ATLAS_RUNTIME_DIR", str(runtime))
    paths = AtlasPaths(root=work / "atlas-root", home=work / "atlas-home", source=work / "atlas-src")
    yield paths
    if runtime.exists():                       # a read-only release must not block pytest's tmp cleanup
        for root, dirs, files in os.walk(runtime):
            for name in dirs + files:
                p = Path(root) / name
                if not platforms.is_link(p):
                    with contextlib.suppress(OSError):
                        os.chmod(p, 0o755)
        with contextlib.suppress(OSError):
            os.chmod(runtime, 0o755)


def _install(paths, repo: Path, ref: str) -> dict:
    try:
        return release.install(paths, repo, ref)
    except release.ReleaseError as exc:
        if exc.code == "environment":
            if os.environ.get("CI"):
                raise
            pytest.skip(f"uv could not build the environment (no network?): {exc}")
        raise


def _second_commit(clone: Path) -> str:
    """One more commit that only changes a text file; the version stays the same."""
    target = clone / "README.md"
    target.write_text(target.read_text(encoding="utf-8") + "\nSecond release test.\n", encoding="utf-8")
    _git(clone, "add", "README.md")
    _git(clone, "commit", "-qm", "a second text change")
    return _git(clone, "rev-parse", "HEAD")


def _start(paths) -> subprocess.CompletedProcess:
    """Start the program of `current` with the argument "version" and an ATLAS_HOME inside tmp_path."""
    prog = paths.runtime / "current" / "bin" / ("atlas.cmd" if platforms.WINDOWS else "atlas")
    env = {**os.environ, "ATLAS_HOME": str(paths.root.parent / "atlas-home")}
    if platforms.WINDOWS:                      # a .cmd only runs through the command interpreter
        cmd = [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c", str(prog), "version"]
    else:
        cmd = [str(prog), "version"]
    return subprocess.run(cmd, capture_output=True, text=True, timeout=300, env=env)


def test_an_installed_release_starts_switches_and_rolls_back(rel_env, clone):
    paths = rel_env
    version = tomllib.loads((clone / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    first_ref = _git(clone, "rev-parse", "HEAD")
    second_ref = _second_commit(clone)

    first = _install(paths, clone, first_ref)
    second = _install(paths, clone, second_ref)
    assert first["version"] == second["version"] == version
    assert first["id"] != second["id"]

    release.activate(paths, first["id"])
    proc = _start(paths)
    assert proc.returncode == 0, proc.stderr
    assert version in proc.stdout

    # a process of the first release keeps running while current switches underneath it
    venv = paths.runtime / "versions" / first["id"] / ".venv"
    python = venv / ("Scripts" if platforms.WINDOWS else "bin") / ("python.exe" if platforms.WINDOWS else "python")
    busy = subprocess.Popen([str(python), "-c", "import time; time.sleep(20)"])
    try:
        release.activate(paths, second["id"])
        proc = _start(paths)
        assert proc.returncode == 0, proc.stderr
        assert version in proc.stdout
    finally:
        busy.terminate()
        busy.wait(timeout=30)

    assert release.verify(paths, first["id"])["ok"] is True
    assert release.verify(paths, second["id"])["ok"] is True

    assert release.rollback(paths)["id"] == first["id"]
    assert release.active(paths) == first["id"]

    release.remove(paths, second["id"])
    assert not (paths.runtime / "versions" / second["id"]).exists()
    proc = _start(paths)
    assert proc.returncode == 0, proc.stderr
    assert version in proc.stdout


@pytest.mark.parametrize("name", ["atlas", "atlas-mcp"])
@pytest.mark.parametrize("packaged,exe,expected", [(True, True, "atlas.exe"), (False, True, "atlas.exe"), (False, False, "atlas.cmd"), (True, False, "atlas.exe")])
def test_the_program_on_windows(tmp_path, monkeypatch, packaged, exe, expected, name):
    from atlas_core import paths as module
    monkeypatch.setattr(module.platforms, "WINDOWS", True)
    monkeypatch.setattr(module, "PACKAGED", packaged)
    monkeypatch.setattr(module.sys, "executable", str(tmp_path / "Scripts" / "python.exe"))
    (tmp_path / "Scripts").mkdir()
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / f"{name}.cmd").write_text("")
    if exe:
        (tmp_path / "Scripts" / f"{name}.exe").write_text("")
    assert AtlasPaths(root=tmp_path / "r", home=tmp_path / "h", source=tmp_path).program(name).name == expected.replace("atlas", name)
    assert (Path(__file__).parents[1] / "bin" / f"{name}.cmd").is_file()                # the one that a managed version brings
