"""Interrupted applies use only disposable Atlas state and synthetic files."""

import subprocess
import sys

import pytest

from atlas_core import changes
from atlas_core.changes import Op


def file_op(path, data):
    return Op("write", str(path), base=changes.digest_path(path), data=data)


def test_interrupted_directory_replace_restores_prior_tree(atlas_env):
    target = atlas_env.agents / "synthetic"
    source = atlas_env.staging / "replacement"
    for directory, text in ((target, "original"), (source, "replacement")):
        directory.mkdir()
        (directory / "AGENT.md").write_text(text)
    plan = changes.stage(atlas_env, "fixture", "Replace fixture tree", [
        Op("copytree", str(target), changes.digest_path(target), src=str(source)),
    ])
    crash = """
import os
import sys
from atlas_core import changes
from atlas_core.paths import AtlasPaths

def interrupt_after_first_rename(target, new, saved):
    os.replace(target, saved)
    os._exit(73)

changes._replace_target = interrupt_after_first_rename
changes.apply(AtlasPaths.from_env(), sys.argv[1], channel="test")
"""
    proc = subprocess.run([sys.executable, "-c", crash, plan["id"]], timeout=15)
    assert proc.returncode == 73
    assert not target.exists()
    assert changes.recover(atlas_env)["status"] == "rolled_back"
    assert (target / "AGENT.md").read_text() == "original"
    assert list(target.parent.iterdir()) == [target]


def test_concurrent_edit_of_unstarted_target_is_preserved(atlas_env, monkeypatch):
    first, second = (atlas_env.root / name for name in ("first.txt", "second.txt"))
    for path in (first, second):
        path.write_text("original")
    plan = changes.stage(atlas_env, "fixture", "Write both fixtures", [
        file_op(first, b"first Atlas change"), file_op(second, b"second Atlas change"),
    ])
    replace = changes._replace_target

    def concurrent_write(target, new, saved):
        replace(target, new, saved)
        if target == first and first.read_text() == "first Atlas change":
            second.write_text("simultaneous owner edit")

    monkeypatch.setattr(changes, "_replace_target", concurrent_write)
    with pytest.raises(changes.ChangeError, match="rolled back"):
        changes.apply(atlas_env, plan["id"], channel="test")
    assert first.read_text() == "original"
    assert second.read_text() == "simultaneous owner edit"


def test_failed_native_partial_write_requires_review(atlas_env):
    first = atlas_env.root / "atlas-setting.txt"
    native = atlas_env.home / "native-setting.txt"
    for path in (first, native):
        path.write_text("original")
    cmd = [sys.executable, "-c",
           "from pathlib import Path; import sys; Path(sys.argv[1]).write_text('partial native write'); sys.exit(1)",
           str(native)]
    plan = changes.stage(atlas_env, "fixture", "Native partial write", [
        file_op(first, b"Atlas change"),
        Op("exec", str(native), changes.digest_path(native), argv=cmd, affects=[str(native)]),
    ], approval_reasons=["fixture native configuration"], extra_roots=[native])
    with pytest.raises(changes.RecoveryRequired, match="native-setting"):
        changes.apply(atlas_env, plan["id"], channel="cli-tty")
    assert first.read_text() == "Atlas change"
    assert native.read_text() == "partial native write"
    with pytest.raises(changes.RecoveryRequired):
        changes.recover(atlas_env, native_restored=True)
    native.write_text("original")
    with pytest.raises(changes.RecoveryRequired):
        changes.recover(atlas_env)
    assert changes.recover(atlas_env, native_restored=True)["status"] == "rolled_back"
    assert first.read_text() == native.read_text() == "original"


@pytest.mark.parametrize("concurrent_change", ["content", "mode"])
def test_recovery_conflict_does_not_overwrite_edit_to_completed_target(atlas_env, monkeypatch, concurrent_change):
    target = atlas_env.root / "target.txt"
    target.write_text("original")
    plan = changes.stage(atlas_env, "fixture", "Write a fixture", [file_op(target, b"written by Atlas")])
    replace = changes._replace_target

    def edit_after_replace(path, new, saved):
        replace(path, new, saved)
        if concurrent_change == "content":
            path.write_text("external edit")
        else:
            path.chmod(0o600)

    monkeypatch.setattr(changes, "_replace_target", edit_after_replace)
    with pytest.raises(changes.RecoveryRequired, match="target.txt"):
        changes.apply(atlas_env, plan["id"], channel="test")
    with pytest.raises(changes.RecoveryRequired):
        changes.recover(atlas_env)
    if concurrent_change == "content":
        assert target.read_text() == "external edit"
    else:
        assert target.read_text() == "written by Atlas"
        assert target.stat().st_mode & 0o777 == 0o600


def test_recovery_finalizes_durable_commit_marker(atlas_env):
    target = atlas_env.root / "setting.txt"
    plan = changes.stage(atlas_env, "fixture", "Commit fixture", [file_op(target, b"committed")])
    crash = """
import os
import sys
from atlas_core import changes
from atlas_core.paths import AtlasPaths

changes._recover_pending = lambda *args: os._exit(73)
changes.apply(AtlasPaths.from_env(), sys.argv[1], channel="test")
"""
    proc = subprocess.run([sys.executable, "-c", crash, plan["id"]], timeout=15)
    assert proc.returncode == 73
    assert target.read_bytes() == b"committed"
    result = changes.recover(atlas_env)
    assert result["status"] == "committed"
    assert changes.load(atlas_env, plan["id"])["status"] == "applied"
    assert target.read_bytes() == b"committed"
    rollback = changes.plan_restore(atlas_env, result["backup"])
    changes.apply(atlas_env, rollback["id"], channel="cli-tty")
    assert not target.exists()


def test_loose_files_in_backups_do_not_break_the_listing(atlas_env):
    from atlas_core import api
    (atlas_env.backups / "projects.yaml.bak-20260101").write_text("x")
    (atlas_env.backups / "not-a-backup").mkdir()
    assert api.list_backups() == []
