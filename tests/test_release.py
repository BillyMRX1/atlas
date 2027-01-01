"""Release installation and switching use only disposable folders and synthetic files."""

import contextlib
import hashlib
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from atlas_core import platforms, release
from atlas_core.fsutil import read_json
from atlas_core.paths import AtlasPaths
from atlas_core.release import (
    ReleaseError,
    active,
    activate,
    install,
    installed,
    remove,
    rollback,
    verify,
)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo),
         "-c", "user.name=Atlas Tests", "-c", "user.email=tests@atlas.invalid",
         "-c", "commit.gpgsign=false", *args],
        capture_output=True, text=True, timeout=60, check=True)


def _head(repo: Path) -> str:
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _widen(folder: Path) -> None:
    """Make an installed release writable again so a test can damage it."""
    for root, dirs, files in os.walk(folder):
        for name in dirs + files:
            p = Path(root) / name
            if not p.is_symlink():
                os.chmod(p, 0o755)


def fake_build(folder: Path) -> None:
    """Stand-in for `uv sync`: a .venv that must be ignored by RELEASE.json and verify."""
    (folder / ".venv").mkdir(exist_ok=True)
    (folder / ".venv" / "pyvenv.cfg").write_text("home = fake\n")


@pytest.fixture
def repo(tmp_path):
    """A small throwaway Git repository with its own identity."""
    r = tmp_path / "repo"
    (r / "core").mkdir(parents=True)
    (r / "bin").mkdir()
    (r / "pyproject.toml").write_text('[project]\nname = "atlas-fixture"\nversion = "1.4.0"\n')
    (r / "bin" / "atlas").write_text("#!/bin/sh\necho atlas\n")
    (r / "bin" / "atlas").chmod(0o755)
    (r / "core" / "x.py").write_text("X = 1\n")
    _git(r, "init", "-q")
    _git(r, "add", ".")
    _git(r, "commit", "-qm", "first")
    return r


@pytest.fixture
def rel_env(tmp_path, monkeypatch):
    """AtlasPaths pointing entirely at tmp_path; the runtime dir is removed read-only again."""
    home = tmp_path / "atlas-home"          # deliberately never created
    runtime = tmp_path / "runtime"
    monkeypatch.setenv("ATLAS_RUNTIME_DIR", str(runtime))
    paths = AtlasPaths(root=tmp_path / "atlas-root", home=home, source=tmp_path / "atlas-src")
    yield paths
    if runtime.exists():
        for root, dirs, files in os.walk(runtime):
            for name in dirs + files:
                p = Path(root) / name
                if not platforms.is_link(p):
                    with contextlib.suppress(OSError):
                        os.chmod(p, 0o755)
        with contextlib.suppress(OSError):
            os.chmod(runtime, 0o755)


def test_install_exports_only_committed_content(rel_env, repo):
    (repo / "core" / "x.py").write_text("X = 2  # uncommitted\n")
    (repo / "untracked.txt").write_text("secret\n")
    rec = install(rel_env, repo, build_env=fake_build)
    commit = _head(repo)
    assert rec["id"] == f"1.4.0-{commit[:12]}"
    assert rec["schema_version"] == 1
    assert rec["version"] == "1.4.0"
    assert rec["commit"] == commit
    assert rec["source_repo"] == "repo"
    assert rec["already_installed"] is False
    folder = rel_env.runtime / "versions" / rec["id"]
    assert not (folder / "untracked.txt").exists()
    assert (folder / "core" / "x.py").read_text() == "X = 1\n"
    assert "RELEASE.json" not in rec["files"]
    assert ".venv/pyvenv.cfg" not in rec["files"]
    assert rec["files"]["core/x.py"] == hashlib.sha256((folder / "core" / "x.py").read_bytes()).hexdigest()      # Git may have changed the line ends
    again = install(rel_env, repo, build_env=fake_build)
    assert again["already_installed"] is True
    assert again["id"] == rec["id"]


def test_installed_files_are_read_only_and_keep_executable_bits(rel_env, repo):
    rec = install(rel_env, repo, build_env=fake_build)
    folder = rel_env.runtime / "versions" / rec["id"]
    if platforms.WINDOWS:
        import stat
        for root, dirs, files in os.walk(folder):
            for name in dirs + files:
                p = Path(root) / name
                if platforms.is_link(p):
                    continue
                assert p.stat().st_file_attributes & stat.FILE_ATTRIBUTE_READONLY, f"still writable: {p}"
    else:
        for root, dirs, files in os.walk(folder):
            for name in dirs + files:
                p = Path(root) / name
                if p.is_symlink():
                    continue
                assert not p.lstat().st_mode & 0o222, f"still writable: {p}"
        assert (folder / "bin" / "atlas").stat().st_mode & 0o111
        assert (folder / "RELEASE.json").stat().st_mode & 0o444
    assert verify(rel_env, rec["id"])["ok"] is True


def test_verify_detects_changed_missing_and_added_files(rel_env, repo):
    rec = install(rel_env, repo, build_env=fake_build)
    rid = rec["id"]
    folder = rel_env.runtime / "versions" / rid
    _widen(folder)
    (folder / "core" / "x.py").write_text("X = 999\n")
    (folder / "core" / "x.py").chmod(0o644)
    (folder / "bin" / "atlas").unlink()
    os.chmod(folder, 0o755)
    (folder / "injected.txt").write_text("x")
    res = verify(rel_env, rid)
    assert res["ok"] is False
    assert res["changed"] == ["core/x.py"]
    assert res["missing"] == ["bin/atlas"]
    assert res["added"] == ["injected.txt"]


def test_failing_build_env_leaves_no_folder_behind(rel_env, repo):
    def bad_build(folder: Path) -> None:
        raise ReleaseError("no environment", code="environment")

    with pytest.raises(ReleaseError) as exc:
        install(rel_env, repo, build_env=bad_build)
    assert exc.value.code == "environment"
    assert list((rel_env.runtime / "versions").glob("*")) == []


def test_activate_switches_and_current_is_relative(rel_env, repo):
    rec = install(rel_env, repo, build_env=fake_build)
    rid = rec["id"]
    res = activate(rel_env, rid)
    assert res == {"id": rid, "previous": None}
    current = rel_env.runtime / "current"
    assert platforms.is_link(current)
    target = platforms.read_link(current)
    if platforms.WINDOWS:
        assert os.path.isabs(target)
        assert target == str(rel_env.runtime / "versions" / rid)
    else:
        assert not os.path.isabs(target)
        assert target == f"versions/{rid}"
    assert current.resolve() == (rel_env.runtime / "versions" / rid).resolve()
    assert active(rel_env) == rid
    history = read_json(rel_env.runtime / "history.json")
    assert history[-1]["id"] == rid
    assert history[-1]["previous"] is None
    assert "activated_at" in history[-1]
    assert [rec["active"] for rec in installed(rel_env)] == [True]


def test_activating_a_damaged_release_is_refused_and_current_stays(rel_env, repo):
    rec = install(rel_env, repo, build_env=fake_build)
    rid = rec["id"]
    activate(rel_env, rid)
    folder = rel_env.runtime / "versions" / rid
    _widen(folder)
    (folder / "core" / "x.py").write_text("X = 999\n")
    (folder / "core" / "x.py").chmod(0o644)
    with pytest.raises(ReleaseError) as exc:
        activate(rel_env, rid)
    assert exc.value.code == "damaged"
    current = rel_env.runtime / "current"
    assert platforms.is_link(current)
    expected = str(folder) if platforms.WINDOWS else f"versions/{rid}"
    assert platforms.read_link(current) == expected
    assert active(rel_env) == rid
    with pytest.raises(ReleaseError) as exc:
        activate(rel_env, "../evil")
    assert exc.value.code == "invalid"
    with pytest.raises(ReleaseError) as exc:
        verify(rel_env, "9.9.9-000000000000")
    assert exc.value.code == "not_found"


def test_rollback_returns_to_the_previous_release_and_back(rel_env, repo):
    first = install(rel_env, repo, build_env=fake_build)
    (repo / "pyproject.toml").write_text('[project]\nname = "atlas-fixture"\nversion = "1.5.0"\n')
    _git(repo, "commit", "-qam", "bump")
    second = install(rel_env, repo, build_env=fake_build)
    assert first["id"] != second["id"]
    with pytest.raises(ReleaseError) as exc:
        rollback(rel_env)
    assert exc.value.code == "no_previous"
    activate(rel_env, first["id"])
    activate(rel_env, second["id"])
    res = rollback(rel_env)
    assert res["id"] == first["id"]
    assert res["previous"] == second["id"]
    assert active(rel_env) == first["id"]
    res = rollback(rel_env)
    assert res["id"] == second["id"]
    assert res["previous"] == first["id"]
    assert active(rel_env) == second["id"]


def test_removing_the_active_release_is_refused(rel_env, repo):
    first = install(rel_env, repo, build_env=fake_build)
    activate(rel_env, first["id"])
    with pytest.raises(ReleaseError) as exc:
        remove(rel_env, first["id"])
    assert exc.value.code == "active"
    (repo / "pyproject.toml").write_text('[project]\nname = "atlas-fixture"\nversion = "1.5.0"\n')
    _git(repo, "commit", "-qam", "bump")
    second = install(rel_env, repo, build_env=fake_build)
    remove(rel_env, second["id"])
    assert not (rel_env.runtime / "versions" / second["id"]).exists()
    assert [rec["id"] for rec in installed(rel_env)] == [first["id"]]
    assert active(rel_env) == first["id"]
    with pytest.raises(ReleaseError) as exc:
        remove(rel_env, second["id"])
    assert exc.value.code == "not_found"


def test_a_ref_starting_with_a_dash_is_refused(rel_env, repo):
    with pytest.raises(ReleaseError) as exc:
        install(rel_env, repo, ref="--upload-pack=evil", build_env=fake_build)
    assert exc.value.code == "invalid"
    assert list((rel_env.runtime / "versions").glob("*")) == []
    with pytest.raises(ReleaseError) as exc:
        install(rel_env, repo, ref="no-such-ref", build_env=fake_build)
    assert exc.value.code == "not_found"


def test_a_release_containing_a_symlink_is_handled_without_following_it(rel_env, repo):
    os.symlink("core/x.py", repo / "link")
    _git(repo, "add", "link")
    _git(repo, "commit", "-qm", "symlink")
    rec = install(rel_env, repo, build_env=fake_build)
    folder = rel_env.runtime / "versions" / rec["id"]
    assert rec["files"]["link"].replace("\\", "/") == "link:core/x.py"                 # Windows may turn the slash round
    link = folder / "link"
    assert link.is_symlink()
    assert Path(platforms.read_link(link)) == Path("core/x.py")
    target = folder / "core" / "x.py"
    assert not target.lstat().st_mode & 0o222
    assert verify(rel_env, rec["id"])["ok"] is True


def test_two_versions_coexist_and_the_user_home_is_never_touched(rel_env, repo):
    first = install(rel_env, repo, build_env=fake_build)
    (repo / "pyproject.toml").write_text('[project]\nname = "atlas-fixture"\nversion = "1.5.0"\n')
    _git(repo, "commit", "-qam", "bump")
    second = install(rel_env, repo, build_env=fake_build)
    assert {rec["id"] for rec in installed(rel_env)} == {first["id"], second["id"]}
    for rec in installed(rel_env):
        assert "files" not in rec
        assert rec["active"] is False
    activate(rel_env, second["id"])
    records = installed(rel_env)
    assert [rec["installed_at"] for rec in records] == sorted(rec["installed_at"] for rec in records)
    active_recs = [rec for rec in records if rec["active"]]
    assert [rec["id"] for rec in active_recs] == [second["id"]]
    assert not rel_env.home.exists()
    assert not rel_env.root.exists()


@pytest.mark.parametrize("bad", ["..", ".", "", "../x", "a/b", ".hidden"])
def test_ids_can_never_name_another_folder(tmp_path, monkeypatch, bad):
    monkeypatch.setenv("ATLAS_RUNTIME_DIR", str(tmp_path / "rt"))
    (tmp_path / "rt" / "versions").mkdir(parents=True)
    (tmp_path / "rt" / "keep").write_text("x")
    p = AtlasPaths(root=tmp_path / "home", home=tmp_path)
    for call in (release.remove, release.activate, release.verify):
        with pytest.raises(release.ReleaseError) as e:
            call(p, bad)
        assert e.value.code == "invalid"
    assert (tmp_path / "rt" / "keep").exists()


def _windows_form(monkeypatch):
    """Run the Windows junction form of the switch on any system: a symlink stands in for a junction."""
    if platforms.WINDOWS:
        return
    monkeypatch.setattr(release.platforms, "WINDOWS", True)
    monkeypatch.setattr(release.platforms, "make_link", lambda at, target: os.symlink(target, at))


def _second_release(rel_env, repo):
    (repo / "core" / "x.py").write_text("X = 2\n")
    (repo / "pyproject.toml").write_text('[project]\nname = "atlas-fixture"\nversion = "1.5.0"\n')
    _git(repo, "commit", "-qam", "bump")
    return install(rel_env, repo, build_env=fake_build)


def test_current_leads_to_the_right_folder_through_every_switch(rel_env, repo, monkeypatch):
    _windows_form(monkeypatch)
    first = install(rel_env, repo, build_env=fake_build)
    second = _second_release(rel_env, repo)

    def through_current():
        return (rel_env.runtime / "current" / "core" / "x.py").read_text()

    activate(rel_env, first["id"])
    assert through_current() == "X = 1\n"
    activate(rel_env, second["id"])
    assert through_current() == "X = 2\n"
    assert rollback(rel_env)["id"] == first["id"]
    assert through_current() == "X = 1\n"
    assert active(rel_env) == first["id"]


def test_an_interrupted_switch_is_repaired(rel_env, repo, monkeypatch):
    _windows_form(monkeypatch)
    first = install(rel_env, repo, build_env=fake_build)
    second = _second_release(rel_env, repo)
    activate(rel_env, first["id"])
    current = rel_env.runtime / "current"
    stranded = rel_env.runtime / ".previous.4242.tmp"
    os.rename(current, stranded)                          # a switch that died between its two renames
    platforms.make_link(rel_env.runtime / ".current.4343.tmp",
                        str(rel_env.runtime / "versions" / second["id"]))
    res = activate(rel_env, second["id"])
    assert res == {"id": second["id"], "previous": first["id"]}
    assert active(rel_env) == second["id"]
    assert (rel_env.runtime / "current" / "core" / "x.py").read_text() == "X = 2\n"
    assert list(rel_env.runtime.glob(".previous.*.tmp")) == []
    assert list(rel_env.runtime.glob(".current.*.tmp")) == []


def test_a_failing_second_rename_brings_the_old_one_back(rel_env, repo, monkeypatch):
    _windows_form(monkeypatch)
    first = install(rel_env, repo, build_env=fake_build)
    second = _second_release(rel_env, repo)
    activate(rel_env, first["id"])
    real_rename = os.rename

    def failing(src, dst):
        if Path(src).name.startswith(".current."):
            raise OSError(5, "denied")
        return real_rename(src, dst)

    monkeypatch.setattr(release.os, "rename", failing)
    with pytest.raises(ReleaseError) as exc:
        activate(rel_env, second["id"])
    assert exc.value.code == "environment"
    assert active(rel_env) == first["id"]
    assert (rel_env.runtime / "current" / "core" / "x.py").read_text() == "X = 1\n"
    monkeypatch.setattr(release.os, "rename", real_rename)   # only the rename: undo() would also drop the fixture's ATLAS_RUNTIME_DIR
    res = activate(rel_env, second["id"])                 # the leftover link is cleaned and the switch works
    assert res["id"] == second["id"] and res["previous"] == first["id"]
    assert active(rel_env) == second["id"]


def test_switching_changes_nothing_in_versions(rel_env, repo, monkeypatch):
    _windows_form(monkeypatch)
    first = install(rel_env, repo, build_env=fake_build)
    second = _second_release(rel_env, repo)
    ids = [first["id"], second["id"]]

    def digests():
        return {rid: release._digest(rel_env.runtime / "versions" / rid, frozenset()) for rid in ids}

    before = digests()
    activate(rel_env, second["id"])
    activate(rel_env, first["id"])
    rollback(rel_env)
    assert digests() == before
    assert sorted(p.name for p in (rel_env.runtime / "versions").iterdir()) == sorted(ids)
    assert all(rec["active"] is (rec["id"] == second["id"]) for rec in installed(rel_env))
