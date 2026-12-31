"""A worker's changes reach the project only through `staging.apply`."""
import os
import stat
import sys
from pathlib import Path

import pytest

from atlas_core import staging
from atlas_core.owned import SandboxUnavailable

UNIX = pytest.mark.skipif(sys.platform == "win32", reason="modes and links of Unix")


@pytest.fixture
def p(tmp_path):
    a = tmp_path / "project é"
    for name, text in {"a.txt": "a", "sub/b.txt": "b", "sub/deep/c.txt": "c", ".git/config": "[core]", "sub/.git/HEAD": "x", "secret/key.txt": "K", "gone.txt": "g"}.items():
        (a / name).parent.mkdir(parents=True, exist_ok=True)
        (a / name).write_text(text)
    return a


def make(p, **kw):
    copy, manifest = p.parent / "copy", p.parent / "stage.json"
    return copy, manifest, staging.make(p, copy, manifest, **kw)


def names(d):
    return sorted(x.relative_to(d).as_posix() for x in d.rglob("*") if not x.is_dir())


NOTHING = {"written": [], "deleted": [], "refused": [], "conflicts": []}


def test_the_copy_holds_the_project_without_closed_and_guarded_parts(p):
    copy, manifest, skipped = make(p, closed=[p / "secret"])
    assert names(copy) == ["a.txt", "gone.txt", "sub/b.txt", "sub/deep/c.txt"]
    assert sorted(skipped) == [".git", "sub/.git"]
    assert staging.apply(manifest) == NOTHING


def test_changes_are_applied(p):
    copy, manifest, _ = make(p)
    (copy / "a.txt").write_text("A2")
    (copy / "new/x/y.txt").parent.mkdir(parents=True)
    (copy / "new/x/y.txt").write_text("y")
    (copy / "gone.txt").unlink()
    r = staging.apply(manifest)
    assert r == {"written": ["a.txt", "new/x/y.txt"], "deleted": ["gone.txt"], "refused": [], "conflicts": []}
    assert (p / "a.txt").read_text() == "A2" and (p / "new/x/y.txt").read_text() == "y" and not (p / "gone.txt").exists()
    assert (p / "sub/b.txt").read_text() == "b"


@pytest.mark.parametrize("name", [".git/hooks/pre-commit", ".GIT/hooks/x", "sub/.git/config", "n/.husky/pre-commit", ".gitmodules", "sub/.mcp.json", ".envrc", ".claude/settings.json",
                                  ".codex/config.toml", ".gemini/a", ".cursor/mcp.json", ".pi/a", ".agents/a", ".opencode/a", ".vscode/tasks.json", ".plastic/a", ".Git"])
def test_guarded_names_are_never_written(p, name):
    copy, manifest, _ = make(p)
    f = copy / name
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("planted")
    (copy / "a.txt").write_text("fine")
    before = names(p)
    r = staging.apply(manifest)
    assert [x["path"] for x in r["refused"]] == [name] and r["refused"][0]["why"] and r["written"] == ["a.txt"] and names(p) == before


@pytest.mark.parametrize("name,yes", [(".git", True), ("a/.GIT/b", True), (".gitignore", False), ("my.git/x", False), (".github/workflows/x.yml", False), ("a/.gitmodules", True), (".gitmodules/x", True),
                                      ("envrc", False), (".vscode", True), ("a/b.txt", False)])
def test_what_is_guarded(name, yes):
    assert staging.guarded(name) is yes


def test_closed_and_read_only_parts_stay_as_they_are(p):
    copy, manifest, _ = make(p, closed=[p / "secret"], read_only=[p / "sub"])
    (copy / "secret").mkdir()
    (copy / "secret/key.txt").write_text("stolen")
    (copy / "sub/b.txt").write_text("changed")
    (copy / "sub/deep/c.txt").unlink()
    r = staging.apply(manifest)
    assert sorted(x["path"] for x in r["refused"]) == ["secret/key.txt", "sub/b.txt", "sub/deep/c.txt"]
    assert (p / "secret/key.txt").read_text() == "K" and (p / "sub/b.txt").read_text() == "b" and (p / "sub/deep/c.txt").exists() and not r["written"] and not r["deleted"]


def test_only_named_folders_when_asked(p):
    copy, manifest, _ = make(p)
    for f in ("a.txt", "build/out.js", "buildx/no.js"):
        (copy / f).parent.mkdir(exist_ok=True)
        (copy / f).write_text("made")
    r = staging.apply(manifest, only=["build"])
    assert r["written"] == ["build/out.js"] and (p / "a.txt").read_text() == "a" and not (p / "buildx").exists()
    assert r["refused"] == []          # outside of `only` is thrown away, as in a disposable copy; it is no attempt


def test_a_file_that_somebody_else_changed_is_a_conflict(p):
    copy, manifest, _ = make(p)
    for f in ("a.txt", "gone.txt", "both-new.txt"):
        (copy / f).write_text("worker")
    (copy / "sub/b.txt").unlink()
    (p / "a.txt").write_text("owner")
    (p / "gone.txt").unlink()
    (p / "both-new.txt").write_text("owner")
    (p / "sub/b.txt").write_text("owner")
    r = staging.apply(manifest)
    assert r["conflicts"] == ["a.txt", "both-new.txt", "gone.txt", "sub/b.txt"] and not r["written"] and not r["deleted"]
    assert (p / "a.txt").read_text() == "owner" == (p / "both-new.txt").read_text() == (p / "sub/b.txt").read_text() and not (p / "gone.txt").exists()


def test_the_same_change_on_both_sides_is_no_conflict(p):
    copy, manifest, _ = make(p)
    (copy / "a.txt").write_text("same")
    (p / "a.txt").write_text("same")
    assert staging.apply(manifest) == NOTHING


@UNIX
def test_a_change_with_an_old_time_stamp_is_still_seen(p):
    copy, manifest, _ = make(p)
    st = (copy / "a.txt").stat()
    (copy / "a.txt").write_text("B")
    os.utime(copy / "a.txt", ns=(st.st_atime_ns, st.st_mtime_ns))
    assert staging.apply(manifest)["written"] == ["a.txt"]


@UNIX
def test_links_out_of_the_project_and_special_files_are_refused(p):
    (p.parent / "outside.txt").write_text("O")
    copy, manifest, _ = make(p)
    (copy / "good").symlink_to("a.txt")
    (copy / "abs").symlink_to("/etc/passwd")
    (copy / "sub/up").symlink_to("../../outside.txt")
    os.mkfifo(copy / "pipe")
    r = staging.apply(manifest)
    assert r["written"] == ["good"] and os.readlink(p / "good") == "a.txt"
    assert sorted(x["path"] for x in r["refused"]) == ["abs", "pipe", "sub/up"] and not os.path.lexists(p / "abs") and not os.path.lexists(p / "sub/up")


@UNIX
def test_a_link_in_the_project_is_never_written_through(p):
    out = p.parent / "elsewhere"
    out.mkdir()
    (p / "link").symlink_to(out)
    copy, manifest, _ = make(p)
    assert os.path.islink(copy / "link")
    (copy / "link").unlink()
    (copy / "link").mkdir()
    (copy / "link/x.txt").write_text("x")
    r = staging.apply(manifest)
    assert not list(out.iterdir())          # whatever else happens, nothing lands behind the link
    assert (p / "link/x.txt").exists() is (("link/x.txt" in r["written"]) and not (p / "link").is_symlink())


@UNIX
def test_the_right_to_run_a_file_is_kept_and_other_bits_are_not(p):
    (p / "run.sh").write_text("#!/bin/sh\n")
    (p / "run.sh").chmod(0o755)
    copy, manifest, _ = make(p)
    assert os.access(copy / "run.sh", os.X_OK)
    (copy / "run.sh").write_text("#!/bin/sh\necho\n")
    (copy / "a.txt").chmod(0o755)
    (copy / "s").write_text("s")
    (copy / "s").chmod(0o4777)
    r = staging.apply(manifest)
    assert r["written"] == ["a.txt", "run.sh", "s"]
    assert stat.S_IMODE((p / "run.sh").stat().st_mode) & 0o111 and stat.S_IMODE((p / "a.txt").stat().st_mode) & 0o100
    assert not stat.S_IMODE((p / "s").stat().st_mode) & 0o7022


def test_a_file_in_place_of_a_folder(p):
    copy, manifest, _ = make(p)
    (copy / "sub/deep/c.txt").unlink()
    (copy / "sub/deep").rmdir()
    (copy / "sub/deep").write_text("now a file")
    r = staging.apply(manifest)
    assert r["deleted"] == ["sub/deep/c.txt"] and r["written"] == ["sub/deep"] and (p / "sub/deep").read_text() == "now a file"


def test_the_manifest_is_not_in_the_copy_and_a_damaged_one_is_an_error(p):
    copy, manifest, _ = make(p)
    assert manifest.is_file() and "stage.json" not in names(copy)
    manifest.write_text("{")
    with pytest.raises(ValueError):
        staging.apply(manifest)


def test_a_project_that_is_too_large_is_refused_before_it_is_copied(p):
    for kw in ({"max_files": 3}, {"max_bytes": 2}):
        with pytest.raises(SandboxUnavailable) as e:
            staging.make(p, p.parent / "copy", p.parent / "stage.json", **kw)
        assert "large" in str(e.value) and not (p.parent / "copy").exists()


def test_an_existing_copy_is_refused(p):
    (p.parent / "copy").mkdir()
    with pytest.raises(FileExistsError):
        make(p)


def test_a_change_during_the_copying_is_never_undone(p, monkeypatch):
    """The list describes the copy, not the original: whoever edits a file while it is copied keeps the edit."""
    real, done = staging.shutil.copyfileobj, []

    def slow(a, b, *rest):
        real(a, b, *rest)
        if os.path.samestat(os.fstat(a.fileno()), os.stat(p / "a.txt")):
            done.append(1)
            (p / "a.txt").write_text("edited meanwhile")
    monkeypatch.setattr(staging.shutil, "copyfileobj", slow)
    copy, manifest, _ = make(p)
    assert done and staging.apply(manifest)["written"] == [] and (p / "a.txt").read_text() == "edited meanwhile"


def test_a_folder_may_take_the_place_of_a_file(p):
    copy, manifest, _ = make(p)
    (copy / "a.txt").unlink()
    (copy / "a.txt").mkdir()
    (copy / "a.txt/inner").write_text("i")
    r = staging.apply(manifest)
    assert (r["deleted"], r["written"], r["refused"], r["conflicts"]) == (["a.txt"], ["a.txt/inner"], [], []) and (p / "a.txt/inner").read_text() == "i"


@UNIX
def test_a_folder_may_take_the_place_of_a_link(p, tmp_path):
    (tmp_path / "far").mkdir()
    (p / "way").symlink_to(tmp_path / "far")
    copy, manifest, _ = make(p)
    (copy / "way").unlink()
    (copy / "way").mkdir()
    (copy / "way/x").write_text("x")
    r = staging.apply(manifest)
    assert r["deleted"] == ["way"] and r["written"] == ["way/x"] and not (p / "way").is_symlink() and (p / "way/x").read_text() == "x" and not list((tmp_path / "far").iterdir())


@pytest.mark.parametrize("what", ["somebody's", ".git/config", "shut/k"])
def test_a_file_cannot_replace_a_folder_that_still_holds_something(p, what):
    """Judged before anything is written: a half applied change helps nobody."""
    (p / "box").mkdir()
    (p / "box/known").write_text("k")
    if what != "somebody's":
        (p / "box" / what).parent.mkdir()
        (p / "box" / what).write_text("KEEP")
    copy, manifest = p.parent / "copy", p.parent / "m.json"
    staging.make(p, copy, manifest, closed=(p / "box/shut",))
    if what == "somebody's":
        (p / "box" / what).write_text("KEEP")
    (copy / "box/known").unlink()
    (copy / "box").rmdir()
    (copy / "box").write_text("now a file")
    (copy / "a.txt").write_text("other change")
    r = staging.apply(manifest)
    assert r["conflicts"] == ["box"] and "a.txt" in r["written"] and (p / "box" / what).read_text() == "KEEP" and (p / "a.txt").read_text() == "other change"


def test_a_project_inside_a_closed_folder_is_refused(p):
    for shut in (p, p.parent):
        with pytest.raises(SandboxUnavailable):
            staging.make(p, p.parent / "copy", p.parent / "m.json", closed=(shut,))
    assert not (p.parent / "copy").exists()
