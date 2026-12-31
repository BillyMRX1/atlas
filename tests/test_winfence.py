"""tests/test_winfence.py — winfence.prepare judged by its contract, on every system, with folders in tmp_path."""
import dataclasses
import shutil
import json
import os
import socket
import sys

import pytest

from atlas_core import cage, paths, platforms, winfence
from atlas_core.fence import Fence
from atlas_core.owned import SandboxUnavailable

MARK = "atlas.run." + "ab" * 16


def _py():
    return getattr(sys, "_base_executable", None) or sys.executable


def _spec(area):
    return json.loads((area / "box.json").read_text(encoding="utf-8"))


def _area(tmp_path, name="area"):
    """One area, canonical and existing, with a write folder inside it so any fence has a place for its cwd."""
    area = paths.canonical(tmp_path / name)
    area.mkdir()
    (area / "work").mkdir()
    return area, area / "work"


def _fake_python(tmp_path, monkeypatch):
    """A small sys.base_prefix: python.exe, Lib/os.py, and two of the names LEAN throws away."""
    root = paths.canonical(tmp_path / "pyroot")
    (root / "Lib" / "test").mkdir(parents=True)
    (root / "Lib" / "site-packages").mkdir()
    (root / "python.exe").write_bytes(b"MZ")
    (root / "Lib" / "os.py").write_text("import os\n")
    (root / "Lib" / "test" / "x.py").write_text("x = 1\n")
    (root / "Lib" / "site-packages" / "y.py").write_text("y = 2\n")
    monkeypatch.setattr(sys, "base_prefix", str(root))
    return root


def test_an_area_that_does_not_exist_is_refused(tmp_path):
    with pytest.raises(SandboxUnavailable):
        winfence.prepare(Fence(mark=MARK, cwd=tmp_path / "x"), [], {}, paths.canonical(tmp_path / "nope"))


def test_a_shown_project_is_described_at_its_place_and_cwd_is_translated(tmp_path, monkeypatch):
    tmp_path = paths.canonical(tmp_path)
    area, work = _area(tmp_path)
    real = area / "stage" / "proj"
    real.mkdir(parents=True)
    seen = tmp_path / "view" / "proj"
    monkeypatch.setenv("SystemRoot", str(tmp_path / "sysroot"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    fence = Fence(mark=MARK, cwd=seen / "work", read=(seen / "sub",),
                  shown_as={seen: real}, writable_views=frozenset({seen}))
    boxed = winfence.prepare(fence, [str(seen / "main.py")], {"APP": str(seen)}, area)
    spec = _spec(area)
    assert boxed.places == {str(seen): str(real)}
    assert boxed.cwd == str(area)
    assert spec["cwd"] == str(real / "work")
    assert spec["write"] == [str(real)] and spec["read"] == []          # seen/"sub" is below a shown copy: skipped
    assert spec["data"] == [] and spec["mark"] == MARK
    assert spec["model_port"] is None and spec["inside_port"] is None
    assert boxed.argv == [_py(), "-I", cage.__file__, str(area / "box.json"), "--", str(real / "main.py")]
    assert boxed.env == {"APP": str(real), "SystemRoot": str(tmp_path / "sysroot"), "LOCALAPPDATA": str(tmp_path / "local")}


def test_a_write_folder_outside_the_area_is_refused(tmp_path):
    tmp_path = paths.canonical(tmp_path)
    area, work = _area(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    fence = Fence(mark=MARK, cwd=work, write=(outside,))
    with pytest.raises(SandboxUnavailable, match="lies outside the area"):
        winfence.prepare(fence, [], {}, area)
    assert not (area / "box").exists()


def test_a_read_folder_is_copied_without_links_and_closed_paths(tmp_path):
    tmp_path = paths.canonical(tmp_path)
    area, work = _area(tmp_path)
    prog = tmp_path / "prog"
    (prog / "sub").mkdir(parents=True)
    (prog / "secret").mkdir()
    (prog / "a.txt").write_text("a")
    (prog / "sub" / "b.txt").write_text("b")
    (prog / "secret" / "c.txt").write_text("c")
    other = tmp_path / "other"
    other.mkdir()
    (other / "z.txt").write_text("z")
    platforms.make_link(prog / "linked", str(other))
    fence = Fence(mark=MARK, cwd=work, write=(work,), read=(prog,), closed=(prog / "secret", prog / "linked"))
    boxed = winfence.prepare(fence, [], {}, area)
    copy = area / "box" / "0" / "prog"
    assert (copy / "a.txt").read_text() == "a" and (copy / "sub" / "b.txt").read_text() == "b"
    assert not (copy / "secret").exists() and not (copy / "linked").exists()
    assert boxed.places[str(prog)] == str(copy)
    assert _spec(area)["read"] == [str(area / "box" / "0")]


def test_a_single_read_file_is_copied(tmp_path):
    tmp_path = paths.canonical(tmp_path)
    area, work = _area(tmp_path)
    note = tmp_path / "notes.txt"
    note.write_text("hello")
    fence = Fence(mark=MARK, cwd=work, write=(work,), read=(note,))
    boxed = winfence.prepare(fence, [], {}, area)
    dest = area / "box" / "0" / "notes.txt"
    assert dest.read_text() == "hello"
    assert boxed.places[str(note)] == str(dest)
    assert _spec(area)["read"] == [str(area / "box" / "0")]


def test_a_system_folder_is_skipped(tmp_path, monkeypatch):
    tmp_path = paths.canonical(tmp_path)
    area, work = _area(tmp_path)
    pf = tmp_path / "Windows"
    (pf / "app").mkdir(parents=True)
    (pf / "app" / "tool.exe").write_bytes(b"X")
    monkeypatch.setenv("SystemRoot", str(pf))
    fence = Fence(mark=MARK, cwd=work, write=(work,), read=(pf,))
    boxed = winfence.prepare(fence, [], {}, area)
    assert str(pf) not in boxed.places and _spec(area)["read"] == []
    assert list((area / "box").iterdir()) == []                          # nothing was copied


def test_a_program_of_program_files_is_copied(tmp_path, monkeypatch):
    """A container could not start node.exe there on GitHub's machine: what an installer allows is not known."""
    tmp_path = paths.canonical(tmp_path)
    area, work = _area(tmp_path)
    tool = tmp_path / "ProgramFiles" / "tool.exe"
    tool.parent.mkdir()
    tool.write_bytes(b"X")
    monkeypatch.setenv("ProgramFiles", str(tool.parent))
    boxed = winfence.prepare(Fence(mark=MARK, cwd=work, write=(work,), read=(tool,)), [str(tool)], {}, area)
    assert boxed.places[str(tool)] == str(area / "box" / "0" / "tool.exe") and str(area / "box" / "0" / "tool.exe") in boxed.argv


def test_the_size_limit_refuses_a_copy_that_is_too_large(tmp_path, monkeypatch):
    tmp_path = paths.canonical(tmp_path)
    area, work = _area(tmp_path)
    monkeypatch.setattr(winfence, "MOST", 4)
    prog = tmp_path / "prog"
    prog.mkdir()
    (prog / "big.txt").write_bytes(b"12345")
    fence = Fence(mark=MARK, cwd=work, write=(work,), read=(prog,))
    with pytest.raises(SandboxUnavailable, match="too large to copy"):
        winfence.prepare(fence, [], {}, area)
    assert not (area / "box").exists()


def test_a_closed_path_in_a_write_folder_that_stays_is_refused(tmp_path):
    tmp_path = paths.canonical(tmp_path)
    area, work = _area(tmp_path)
    secret = work / "secret"
    secret.mkdir()
    (secret / "f.txt").write_text("f")
    fence = Fence(mark=MARK, cwd=work, write=(work,), closed=(secret,))
    with pytest.raises(SandboxUnavailable, match="cannot close"):
        winfence.prepare(fence, [], {}, area)
    assert not (area / "box").exists()
    (secret / "f.txt").unlink()
    secret.rmdir()
    area2, work2 = _area(tmp_path, "area2")                              # one that is not there needs nothing
    fence2 = Fence(mark=MARK, cwd=work2, write=(work2,), closed=(work2 / "secret",))
    winfence.prepare(fence2, [], {}, area2)
    assert _spec(area2)["write"] == [str(work2)]


def test_the_model_port_python_is_copied_lean_and_is_the_first_read_folder(tmp_path, monkeypatch):
    tmp_path = paths.canonical(tmp_path)
    area, work = _area(tmp_path)
    _fake_python(tmp_path, monkeypatch)
    fence = Fence(mark=MARK, cwd=work, write=(work,), model_port=18080)
    winfence.prepare(fence, [], {}, area, inside_port=1234)
    py = area / "box" / "port" / "python"
    assert (py / "python.exe").is_file() and (py / "Lib" / "os.py").is_file()
    assert not (py / "Lib" / "test").exists() and not (py / "Lib" / "site-packages").exists()
    spec = _spec(area)
    assert spec["read"] == [str(area / "box" / "port")]
    assert spec["model_port"] == 18080 and spec["inside_port"] == 1234


def test_without_inside_port_a_free_port_is_chosen(tmp_path, monkeypatch):
    tmp_path = paths.canonical(tmp_path)
    area, work = _area(tmp_path)
    _fake_python(tmp_path, monkeypatch)
    fence = Fence(mark=MARK, cwd=work, write=(work,), model_port=18081)
    winfence.prepare(fence, [], {}, area)
    inside = _spec(area)["inside_port"]
    assert isinstance(inside, int) and 1 <= inside <= 65535


def test_free_port_names_a_port_that_is_free_now():
    port = winfence.free_port()
    assert isinstance(port, int) and 1 <= port <= 65535
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", port))
    finally:
        sock.close()


def test_data_holds_the_folders_no_program_folder_covers(tmp_path):
    tmp_path = paths.canonical(tmp_path)
    area, work = _area(tmp_path)
    (area / "libs").mkdir()
    area2, work2 = _area(tmp_path, "area2")
    (area2 / "libs").mkdir()
    winfence.prepare(Fence(mark=MARK, cwd=work, write=(work,), read=(area / "libs",)), [], {}, area)
    assert _spec(area)["data"] == []                                     # programs is None: nothing is data
    fence2 = Fence(mark=MARK, cwd=work2, write=(work2,), read=(area2 / "libs",), programs=(work2,))
    winfence.prepare(fence2, [], {}, area2)
    assert _spec(area2)["data"] == [str(area2 / "libs")]


def test_translation_replaces_one_place_and_no_other(tmp_path):
    tmp_path = paths.canonical(tmp_path)
    area, work = _area(tmp_path)
    seen = tmp_path / "a" / "b"
    real = area / "stage" / "proj"
    real.mkdir(parents=True)
    fence = Fence(mark=MARK, cwd=seen / "work", shown_as={seen: real}, writable_views=frozenset({seen}))
    target = [str(seen / "run.py"), str(tmp_path / "a" / "bc" / "x.py"), "plain"]
    env = {"PATH": os.pathsep.join([str(seen / "bin"), "/usr/bin"]), "CFG": str(seen / "c.txt")}
    boxed = winfence.prepare(fence, target, env, area)
    assert boxed.argv[-3:] == [str(real / "run.py"), str(tmp_path / "a" / "bc" / "x.py"), "plain"]
    assert boxed.env["PATH"] == str(real / "bin") + os.pathsep + "/usr/bin"
    assert boxed.env["CFG"] == str(real / "c.txt")


def test_the_description_has_exactly_the_keys_of_cage(tmp_path):
    tmp_path = paths.canonical(tmp_path)
    area, work = _area(tmp_path)
    real = area / "stage" / "proj"
    real.mkdir(parents=True)
    seen = tmp_path / "view" / "proj"
    fence = Fence(mark=MARK, cwd=seen / "work", shown_as={seen: real}, writable_views=frozenset({seen}))
    winfence.prepare(fence, [], {}, area, memory_mb=2048, processes=64, cpu_s=90)
    spec = _spec(area)
    assert set(spec) == set(cage.KEYS) == {"mark", "area", "cwd", "read", "write", "data",
                                           "model_port", "memory_mb", "processes", "parent", "cpu_s", "inside_port"}
    assert spec["parent"] == os.getpid()
    assert (spec["memory_mb"], spec["processes"], spec["cpu_s"]) == (2048, 64, 90)
    assert spec["area"] == str(area) and spec["model_port"] is None and spec["inside_port"] is None
    assert spec["write"] == [str(real)] and spec["write"] == list(dict.fromkeys(spec["write"]))


def test_the_cwd_may_be_read_only_but_never_unknown(tmp_path):
    area, project, away = tmp_path / "area", tmp_path / "project", tmp_path / "away"
    for d in (area / "stage", project, away):
        d.mkdir(parents=True)
    fence = Fence(mark="atlas.run." + "0" * 32, cwd=project, shown_as={project: area / "stage"})
    assert winfence.prepare(fence, ["x"], {}, area).places == {str(project): str((area / "stage").resolve())}
    shutil.rmtree(area / "box")
    with pytest.raises(SandboxUnavailable, match="cwd"):
        winfence.prepare(dataclasses.replace(fence, cwd=away), ["x"], {}, area)


def test_a_closed_path_in_a_system_folder_is_refused(tmp_path, monkeypatch):
    area, system = tmp_path / "area", tmp_path / "system"
    (area / "w").mkdir(parents=True)
    (system / "tool").mkdir(parents=True)
    (system / "tool/private").write_text("x")
    monkeypatch.setenv("SystemRoot", str(system.resolve()))
    fence = Fence(mark="atlas.run." + "0" * 32, cwd=(area / "w").resolve(), write=((area / "w").resolve(),), read=((system / "tool").resolve(),), closed=((system / "tool/private").resolve(),))
    with pytest.raises(SandboxUnavailable, match="closed"):
        winfence.prepare(fence, ["x"], {}, area)


def test_a_read_path_that_does_not_exist_is_refused(tmp_path):
    tmp_path = paths.canonical(tmp_path)
    area, work = _area(tmp_path)
    fence = Fence(mark=MARK, cwd=work, write=(work,), read=(tmp_path / "gone",))
    with pytest.raises(SandboxUnavailable, match="does not exist"):
        winfence.prepare(fence, [], {}, area)
    assert not (area / "box").exists()


def test_a_read_file_inside_the_area_is_refused(tmp_path):
    tmp_path = paths.canonical(tmp_path)
    area, work = _area(tmp_path)
    note = area / "notes.txt"
    note.write_text("x")
    fence = Fence(mark=MARK, cwd=work, write=(work,), read=(note,))
    with pytest.raises(SandboxUnavailable):
        winfence.prepare(fence, [], {}, area)
    assert not (area / "box").exists()


def test_a_shown_folder_outside_the_area_is_refused(tmp_path):
    tmp_path = paths.canonical(tmp_path)
    area, away = tmp_path / "area", tmp_path / "away"
    area.mkdir()
    away.mkdir()
    with pytest.raises(SandboxUnavailable, match="shown"):
        winfence.prepare(Fence(mark=MARK, cwd=away, shown_as={away: away}), [], {}, area)


def test_the_longest_place_wins_and_a_shared_beginning_is_no_place(tmp_path):
    tmp_path = paths.canonical(tmp_path)
    area, project = tmp_path / "area", tmp_path / "project"
    for d in ("p", "q"):
        (area / d).mkdir(parents=True)
    fence = Fence(mark=MARK, cwd=project, shown_as={project: area / "p", project / "build": area / "q"}, writable_views=frozenset({project / "build"}),
                  programs=(project / "bu",))
    box = winfence.prepare(fence, [str(project / "build" / "x"), str(project / "builds")], {}, area)
    assert box.argv[-2:] == [str(area / "q" / "x"), str(area / "p" / "builds")]
    said = json.loads((area / "box.json").read_text(encoding="utf-8"))
    assert said["write"] == [str(area / "q")] and set(said["data"]) == {str(area / "p"), str(area / "q")}          # .../bu covers neither


def test_an_environment_in_the_copy_names_the_python_in_the_area(tmp_path):
    from atlas_core import vsandbox
    (tmp_path / "p/.venv").mkdir(parents=True)
    cfg = tmp_path / "p/.venv/pyvenv.cfg"
    cfg.write_text("home = /tools/python\ninclude-system-site-packages = false\nexecutable = /tools/python/python.exe\n")
    vsandbox._venvs(tmp_path / "p", {"/tools/python": "/area/box/0/python"})
    assert cfg.read_text() == "home = /area/box/0/python\ninclude-system-site-packages = false\nexecutable = /area/box/0/python/python.exe\n"
