"""dev/traces.py photographs the places where a kit could leave something and compares two photographs. The tests
give tmp_path as the user folder and the temporary folder, so nothing real is written; only the process picture
looks at the real machine, and where that could be noisy the test ignores it."""
import importlib.util
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location("traces", Path(__file__).resolve().parents[1] / "dev" / "traces.py")
tr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tr)

WINDOWS = sys.platform == "win32"
AS_ROOT = hasattr(os, "geteuid") and os.geteuid() == 0
NOISE = ("file:/tmp/*", "process:*")          # the real /tmp and the real machine may change between two pictures


def places(tmp_path) -> tuple[Path, Path]:
    home, temp = tmp_path / "home", tmp_path / "temp"
    home.mkdir()
    temp.mkdir()
    return home, temp


def test_no_change_gives_no_line(tmp_path):
    home, temp = places(tmp_path)
    (home / "atlas-cage-probe.txt").write_text("probe")
    (temp / "x").write_text("x")
    before = tr.picture(home, temp)
    after = tr.picture(home, temp)
    assert tr.difference(before, after, ignore=NOISE) == []


def test_a_changed_byte_with_the_same_size_and_mtime_is_found(tmp_path):
    home, temp = places(tmp_path)
    f = home / "atlas-cage-probe.txt"
    f.write_bytes(b"one")
    st = f.stat()
    before = tr.picture(home, temp)
    f.write_bytes(b"two")
    os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns))
    after = tr.picture(home, temp)
    lines = tr.difference(before, after, ignore=NOISE)
    assert any(line.startswith("changed: file:atlas-cage-probe.txt") for line in lines)


def test_a_new_file_is_found(tmp_path):
    home, temp = places(tmp_path)
    before = tr.picture(home, temp)
    (home / "left-over.txt").write_text("left")
    after = tr.picture(home, temp)
    assert any(line.startswith("new: file:left-over.txt: ") for line in tr.difference(before, after, ignore=NOISE))


def test_a_deleted_pytest_folder_is_found(tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("ATLAS_TRACES", "1")
    home, temp = places(tmp_path)
    root = tmp_path / "roottmp"
    root.mkdir()
    assert tr.plant(home, temp, root) == 0
    before = tr.picture(home, temp)
    family = next(temp.glob("pytest-of-*"))
    assert len(list(family.glob("pytest-*"))) == 5
    shutil.rmtree(family / "pytest-2")
    after = tr.picture(home, temp)
    lines = tr.difference(before, after, ignore=NOISE)
    assert any(line.startswith("gone: file:t/pytest-of-") and "pytest-2" in line for line in lines)
    assert any("kept.txt" in line for line in lines)


def test_a_grown_cache_is_found(tmp_path):
    home, temp = places(tmp_path)
    cache = home / ".cache" / "uv"
    cache.mkdir(parents=True)
    before = tr.picture(home, temp)
    assert before[f"cache:{cache.as_posix()}"] == "0 files, 0 bytes"
    (cache / "wheel.whl").write_bytes(b"0123456789")
    after = tr.picture(home, temp)
    lines = tr.difference(before, after, ignore=NOISE)
    assert any(line.startswith("changed: cache:") for line in lines)


def test_a_new_process_is_found(tmp_path):
    home, temp = places(tmp_path)
    before = tr.picture(home, temp)
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(15)", "atlas-check"])
    try:
        time.sleep(0.5)
        after = tr.picture(home, temp)
        lines = tr.difference(before, after, ignore=("file:/tmp/*",))
        assert any(line.startswith("new: process:") for line in lines)
    finally:
        child.kill()
        child.wait()


def test_ignore_works():
    before = {"file:a": "1", "file:b": "1"}
    after = {"file:a": "2", "file:b": "1", "file:c": "1"}
    assert tr.difference(before, after) == ["changed: file:a: 1 -> 2", "new: file:c: 1"]
    assert tr.difference(before, after, ignore=("file:a", "file:/tmp/*")) == ["new: file:c: 1"]


def test_plant_refuses_without_the_two_variables(tmp_path, monkeypatch):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("ATLAS_TRACES", raising=False)
    assert tr.plant(tmp_path, tmp_path, tmp_path) == 2
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert tr.plant(tmp_path, tmp_path, tmp_path) == 2          # one alone is not enough
    assert list(tmp_path.iterdir()) == []                        # nothing was written


def test_plant_never_overwrites(tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("ATLAS_TRACES", "1")
    home, temp = places(tmp_path)
    root = tmp_path / "roottmp"
    root.mkdir()
    assert tr.plant(home, temp, root) == 0
    probe = home / "atlas-cage-probe.txt"
    assert probe.read_text() == "atlas cage probe\n"
    assert (home / "atlas-cage-probe-old.txt").is_file()
    assert (temp / "x").is_file()
    assert (root / "x").is_file()
    family = next(temp.glob("pytest-of-*"))
    kept = sorted(family.glob("pytest-*/kept.txt"))
    assert len(kept) == 5 and all(p.read_text() == "atlas cage probe\n" for p in kept)
    st = probe.stat()
    assert tr.plant(home, temp, root) == 1                       # a taken name is an error
    assert probe.stat().st_mtime_ns == st.st_mtime_ns            # and nothing was overwritten
    assert probe.read_text() == "atlas cage probe\n"


@pytest.mark.skipif(WINDOWS or AS_ROOT, reason="file permissions do not guard there")
def test_a_place_that_cannot_be_read_does_not_stop_it(tmp_path):
    home, temp = places(tmp_path)
    (home / "fine.txt").write_text("fine")
    secret = home / "secret.txt"
    secret.write_text("secret")
    secret.chmod(0)
    kept = temp / "pytest-of-someone" / "pytest-0"
    kept.mkdir(parents=True)
    (kept / "kept.txt").write_text("kept")
    locked = kept / "locked"
    locked.mkdir()
    (locked / "in.txt").write_text("in")
    locked.chmod(0)
    try:
        p = tr.picture(home, temp)
        assert p["file:secret.txt"].startswith("cannot be read: ")
        assert not p["file:fine.txt"].startswith("cannot be read: ")
        assert p["file:t/pytest-of-someone/pytest-0/locked"].startswith("cannot be read: ")
        assert not p["file:t/pytest-of-someone/pytest-0/kept.txt"].startswith("cannot be read: ")
    finally:
        secret.chmod(0o644)
        locked.chmod(0o755)
