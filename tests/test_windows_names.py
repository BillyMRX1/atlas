"""tests/test_windows_names.py — names Windows opens under another spelling, the limits of `staging.apply`,
the description of a read-only folder inside a writable view, and the two real Windows rules. Every test
judges the contract, not what the code happens to do."""
import json
import os
import secrets
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from atlas_core import cage, paths, platforms, staging, vsandbox, winfence
from atlas_core.fence import Fence

WIN = pytest.mark.skipif(sys.platform != "win32", reason="Windows")
MARK = "atlas.run." + "0" * 32


@pytest.fixture
def p(tmp_path):
    a = tmp_path / "project"
    a.mkdir()
    (a / "a.txt").write_text("a")
    return a


def make(p, **kw):
    copy, manifest = p.parent / "copy", p.parent / "stage.json"
    return copy, manifest, staging.make(p, copy, manifest, **kw)


def names(d):
    return sorted(x.relative_to(d).as_posix() for x in d.rglob("*") if not x.is_dir())


def _norm(s):
    return os.path.normcase(os.path.normpath(s))


# ------------------------------------------------------------------ 1. names on every system

def test_a_closed_and_a_read_only_folder_refuse_any_spelling(tmp_path, monkeypatch):
    p = tmp_path / "project"
    (p / "vendor").mkdir(parents=True)
    (p / "fixed").mkdir()
    (p / "fixed" / "f.txt").write_text("f")
    (p / "a.txt").write_text("a")
    copy, manifest, _ = make(p, closed=[p / "vendor"], read_only=[p / "fixed"])
    (copy / "VENDOR").mkdir()
    (copy / "VENDOR" / "evil.txt").write_text("bad")
    shutil.rmtree(copy / "fixed")             # where letter case does not count, the other spelling needs its place
    (copy / "FIXED").mkdir()
    (copy / "FIXED" / "evil.txt").write_text("bad")
    (copy / "a.txt").write_text("fine")
    with monkeypatch.context() as m:
        m.setattr(platforms, "WINDOWS", True)
        m.setattr(platforms, "NAME", "windows")
        r = staging.apply(manifest)
    why = {x["path"]: x["why"] for x in r["refused"]}
    assert "closed" in why.get("VENDOR/evil.txt", "") and "read-only" in why.get("FIXED/evil.txt", "")
    assert r["written"] == ["a.txt"] and r["conflicts"] == []
    assert not (p / "VENDOR" / "evil.txt").exists() and not (p / "vendor" / "evil.txt").exists()
    assert not (p / "FIXED" / "evil.txt").exists() and not (p / "fixed" / "evil.txt").exists()
    assert (p / "fixed" / "f.txt").read_text() == "f" and (p / "a.txt").read_text() == "fine"


# Windows cannot make some of these under their own name, even in a copy
UNMAKABLE_ON_WINDOWS = {"CON", "con.txt", "aux.c", "COM1", "lpt9.log", "a/NUL", "dot./x", "space /x"}


@pytest.mark.parametrize("name", ["VENDOR~1/x", "dot./x", "space /x", "CON", "con.txt", "aux.c", "COM1", "lpt9.log", "a/NUL"])
def test_a_new_file_under_another_name_is_refused(p, name, monkeypatch):
    if sys.platform == "win32" and name in UNMAKABLE_ON_WINDOWS:
        pytest.skip("Windows cannot make this name in the copy")
    copy, manifest, _ = make(p)
    (copy / name).parent.mkdir(parents=True, exist_ok=True)
    (copy / name).write_text("planted")
    with monkeypatch.context() as m:
        m.setattr(platforms, "WINDOWS", True)
        m.setattr(platforms, "NAME", "windows")
        r = staging.apply(manifest)
    assert [x["path"] for x in r["refused"]] == [name] and "another name" in r["refused"][0]["why"]
    assert r["written"] == [] and r["conflicts"] == [] and not (p / name).exists()


@pytest.mark.parametrize("name", ["a~b.txt", "console.txt", "common.py", "x.y/z", "auxiliary/f", "v1.0/f"])
def test_names_that_only_look_like_windows_names_come_back(p, name, monkeypatch):
    copy, manifest, _ = make(p)
    (copy / name).parent.mkdir(parents=True, exist_ok=True)
    (copy / name).write_text("kept")
    with monkeypatch.context() as m:
        m.setattr(platforms, "WINDOWS", True)
        m.setattr(platforms, "NAME", "windows")
        r = staging.apply(manifest)
    assert r["written"] == [name] and r["refused"] == [] and r["conflicts"] == []
    assert (p / name).read_text() == "kept"


@pytest.mark.skipif(sys.platform == "win32", reason="Windows opens these under another name")
@pytest.mark.parametrize("name", ["VENDOR~1/x", "con.txt"])
def test_without_windows_they_come_back(p, name, monkeypatch):
    copy, manifest, _ = make(p)
    (copy / name).parent.mkdir(parents=True, exist_ok=True)
    (copy / name).write_text("kept")
    with monkeypatch.context() as m:
        m.setattr(platforms, "WINDOWS", False)
        r = staging.apply(manifest)
    assert r["written"] == [name] and r["refused"] == []
    assert (p / name).read_text() == "kept"


# ------------------------------------------------------------------ 2. the limits of apply

def test_more_bytes_than_allowed_refuse_every_change(tmp_path):
    p = tmp_path / "project"
    p.mkdir()
    for f, text in {"a.txt": "a", "other.txt": "o", "gone.txt": "g"}.items():
        (p / f).write_text(text)
    copy, manifest = p.parent / "copy", p.parent / "stage.json"
    staging.make(p, copy, manifest)
    (copy / "a.txt").write_bytes(b"A" * 8)
    (copy / "other.txt").write_bytes(b"B" * 8)
    (copy / "gone.txt").unlink()
    before = names(p)
    r = staging.apply(manifest, max_bytes=10)
    assert r["written"] == [] and r["deleted"] == [] and r["conflicts"] == []
    assert sorted(x["path"] for x in r["refused"]) == ["a.txt", "gone.txt", "other.txt"]
    assert all("more than" in x["why"] for x in r["refused"])
    assert names(p) == before
    assert (p / "a.txt").read_text() == "a" and (p / "other.txt").read_text() == "o" and (p / "gone.txt").exists()


def test_more_files_than_allowed_refuse_the_change_until_the_limit_fits(tmp_path):
    p = tmp_path / "project"
    p.mkdir()
    (p / "a.txt").write_text("a")
    copy, manifest = p.parent / "copy", p.parent / "stage.json"
    staging.make(p, copy, manifest)
    (copy / "n1.txt").write_text("one")
    (copy / "n2.txt").write_text("two")
    before = names(p)
    r = staging.apply(manifest, max_files=1)
    assert r["written"] == [] and r["deleted"] == [] and r["conflicts"] == []
    assert sorted(x["path"] for x in r["refused"]) == ["n1.txt", "n2.txt"]
    assert all("more than" in x["why"] for x in r["refused"]) and names(p) == before
    r = staging.apply(manifest, max_files=2, max_bytes=16)
    assert r["written"] == ["n1.txt", "n2.txt"] and r["refused"] == [] and r["conflicts"] == []
    assert (p / "n1.txt").read_text() == "one" and (p / "n2.txt").read_text() == "two"


# ------------------------------------------------------------------ 3. winfence and read-only inside a view

def test_a_read_only_folder_inside_a_writable_view_is_read_and_one_outside_it_is_not(tmp_path):
    tmp_path = paths.canonical(tmp_path)
    area = tmp_path / "area"
    area.mkdir()
    real = area / "stage" / "proj"
    (real / "fixed").mkdir(parents=True)
    (real / "fixed" / "keep.txt").write_text("k")
    (real / "a.txt").write_text("a")
    project = tmp_path / "project"
    fence = Fence(mark=MARK, cwd=project, shown_as={project: real}, writable_views=frozenset({project}),
                  read_only=(project / "fixed", project / "gone"))
    winfence.prepare(fence, [], {}, area)
    spec = json.loads((area / "box.json").read_text(encoding="utf-8"))
    read = {_norm(x) for x in spec["read"]}
    assert {_norm(x) for x in spec["write"]} == {_norm(str(real))}
    assert read == {_norm(str(real / "fixed"))}
    assert _norm(str(real / "gone")) not in read


# ------------------------------------------------------------------ 4. the real thing on Windows

@WIN
def test_real_read_only_inside_a_writable_folder(tmp_path):
    area = tmp_path / "a"
    work = area / "work"
    fixed = work / "fixed"
    fixed.mkdir(parents=True)
    (fixed / "keep.txt").write_text("k")
    s = {"mark": "atlas.run." + secrets.token_hex(16), "area": str(area), "cwd": str(work),
         "read": [str(fixed)], "write": [str(work)], "data": [], "model_port": None, "inside_port": None,
         "memory_mb": 2048, "processes": 64, "parent": None, "cpu_s": None}
    f = area.parent / "spec.json"
    f.write_text(json.dumps(s), encoding="utf-8")
    env = {k: os.environ[k] for k in ("SystemRoot", "PATH", "ComSpec", "LOCALAPPDATA") if k in os.environ} | {"TEMP": str(work), "TMP": str(work)}

    def cmd(command):
        return subprocess.run([sys.executable, "-I", cage.__file__, str(f), "--",
                               os.environ.get("ComSpec", "cmd.exe"), "/d", "/q", "/c", command],
                              capture_output=True, text=True, env=env, timeout=120)

    r = cmd("type fixed\\keep.txt")
    assert r.returncode == 0 and "k" in r.stdout, (r.returncode, r.stdout, r.stderr)
    r = cmd("echo o>ok.txt")
    assert r.returncode == 0 and (work / "ok.txt").read_text().strip() == "o", (r.stdout, r.stderr)
    cmd("echo x>fixed\\keep.txt")
    cmd("echo x>fixed\\new.txt")
    cmd("del fixed\\keep.txt")
    cmd("ren fixed moved")
    assert (fixed / "keep.txt").read_text() == "k" and not (fixed / "new.txt").exists()
    assert fixed.is_dir() and not (work / "moved").exists()


# ------------------------------------------------------------------ 5. cleaning up a junction

@WIN
def test_real_cleaning_up_does_not_follow_a_junction(tmp_path):
    import _winapi
    holder = tmp_path / "holder"
    holder.mkdir()
    (holder / "file.txt").write_text("kept")
    root = tmp_path / "root"
    root.mkdir()
    _winapi.CreateJunction(str(holder), str(root / "link"))
    vsandbox.remove_tree(root)
    assert not root.exists()
    assert (holder / "file.txt").read_text() == "kept"


# ------------------------------------------------------------------ links

def test_a_relative_link_target_is_never_looked_up_from_where_atlas_stands(tmp_path, monkeypatch):
    here = tmp_path / "here"
    (here / "sibling").mkdir(parents=True)
    (tmp_path / "elsewhere").mkdir()
    monkeypatch.chdir(here)
    at = tmp_path / "elsewhere" / "link"
    try:
        platforms.make_link(at, "sibling")
    except OSError:                     # an account of Windows that may not make such a link
        assert not os.path.lexists(at)
        return
    assert platforms.read_link(at) == "sibling" and not at.exists()


@WIN
def test_a_link_that_windows_refuses_is_left_out_and_never_replaced(p, monkeypatch):
    platforms.make_link(p / "link", str(p.parent))
    def refused(at, target):
        raise OSError(1314, "a privilege is not held")
    monkeypatch.setattr(platforms, "make_link", refused)
    copy, manifest, skipped = make(p)
    assert skipped == ["link"] and not os.path.lexists(copy / "link") and (copy / "a.txt").read_text() == "a"
    assert "link" not in json.loads(manifest.read_text(encoding="utf-8"))["files"]
    (copy / "link").write_text("from the worker")
    out = staging.apply(manifest)
    assert out["written"] == [] and out["deleted"] == []
    assert platforms.is_link(p / "link")


def test_reading_waits_while_another_process_replaces_the_file(tmp_path, monkeypatch):
    """Windows answers "permission denied" for the moment in which a record is replaced; elsewhere the answer is final."""
    from atlas_core import fsutil
    f = tmp_path / "r.json"
    f.write_text('{"a": 1}')
    real, left = Path.read_text, [PermissionError(13, "busy")] * 3

    def busy(self, *a, **k):
        if self == f and left:
            raise left.pop()
        return real(self, *a, **k)
    monkeypatch.setattr(Path, "read_text", busy)
    monkeypatch.setattr(platforms, "WINDOWS", True)
    assert fsutil.read_json(f) == {"a": 1} and not left
    left.extend([PermissionError(13, "closed")] * 99)
    with pytest.raises(PermissionError):
        platforms.read_text(f, patience=0.2)          # a file that stays closed is still an error
    monkeypatch.setattr(platforms, "WINDOWS", False)
    before = len(left)
    with pytest.raises(PermissionError):
        platforms.read_text(f)
    assert len(left) == before - 1
