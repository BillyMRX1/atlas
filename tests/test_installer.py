"""scripts/install.py: it says what it will do, does nothing without a yes, and never takes over a foreign program.
Real installations with the network run in the workflow `tests`."""
import importlib.util
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture
def inst(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path)); monkeypatch.setenv("USERPROFILE", str(tmp_path)); monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    spec = importlib.util.spec_from_file_location("atlas_install", REPO / "scripts" / "install.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def go(inst, monkeypatch, *argv):
    monkeypatch.setattr(sys, "argv", ["install.py", *argv])
    monkeypatch.setattr(sys, "stdout", sys.__stdout__)
    return inst.main()


def test_a_plan_and_a_missing_yes_do_nothing(tmp_path):
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}
    for argv, code in ((["--plan"], 0), ([], 2), (["--uninstall"], 2)):
        r = subprocess.run([sys.executable, REPO / "scripts/install.py", *argv], env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True)
        assert r.returncode == code, r.stderr
        assert "nothing was done" in r.stdout + r.stderr and not list(tmp_path.iterdir())


def test_the_launcher_passes_everything_on(tmp_path):
    r = subprocess.run(["sh", REPO / "install.sh", "--plan"], env={"HOME": str(tmp_path / "a b"), "PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin"}, capture_output=True, text=True)
    assert r.returncode == 0 and "plan only" in r.stdout


def test_a_foreign_program_of_the_same_name_is_recognised_and_kept(inst, tmp_path):
    (tmp_path / "bin").mkdir()
    foreign, ours = tmp_path / "bin" / "atlas", tmp_path / "ours"
    foreign.write_text("#!/bin/sh\necho 'atlas version v0.30.0'\n"); ours.write_text("#!/bin/sh\necho '{\"version\": \"9\", \"interface\": 1}'\n")
    foreign.chmod(0o755); ours.chmod(0o755)
    assert inst.answers(foreign) is None and inst.answers(ours) == "9" and inst.answers(tmp_path / "none") is None
    assert inst.on_path() == [foreign]
    inst.BIN.mkdir(parents=True)
    (inst.BIN / "atlas").write_text("somebody's")
    inst.OWN.mkdir(parents=True)
    inst.Venv().after()
    assert (inst.BIN / "atlas").read_text() == "somebody's"


def test_a_folder_that_the_script_did_not_make_is_refused(inst):
    inst.OWN.mkdir(parents=True)
    (inst.OWN / "x").write_text("mine")
    with pytest.raises(inst.Stop, match="was not made by this script"):
        inst.Venv().steps(REPO, False)


def test_two_ways_at_once_are_refused(inst, monkeypatch):
    inst.OWN.mkdir(parents=True)
    (inst.OWN / inst.MARK).write_text("")
    monkeypatch.setattr(inst.shutil, "which", lambda n, path=None: "/x/uv" if n == "uv" else None)
    monkeypatch.setattr(inst.Uv, "__init__", lambda self, p: None)
    monkeypatch.setattr(inst.Uv, "present", lambda self: False)
    with pytest.raises(inst.Stop, match="already installed with venv"):
        inst.choose("uv")
    assert inst.choose("auto")[0].name == "venv"


def test_what_is_installed_must_be_atlas(inst, tmp_path):
    from atlas_core import __version__
    assert inst.source_version(REPO) == __version__
    (tmp_path / "atlas_core-1.2-py3-none-any.whl").write_text("")
    assert inst.source_version(tmp_path / "atlas_core-1.2-py3-none-any.whl") == "1.2"
    for wrong in (tmp_path, tmp_path / "other-1.0-py3-none-any.whl"):
        with pytest.raises(inst.Stop):
            inst.source_version(wrong)


def test_the_pinned_packages_are_those_of_the_lock_file():
    """After `uv lock`, make scripts/constraints.txt again; its first line says how."""
    import tomllib
    lock = {p["name"]: p["version"] for p in tomllib.loads((REPO / "uv.lock").read_text())["package"]}
    pins = dict(re.match(r"([\w.-]+)==([\w.+-]+)", ln).groups() for ln in (REPO / "scripts/constraints.txt").read_text().splitlines() if ln and ln[0] not in "# ")
    assert len(pins) > 50 and {n: v for n, v in pins.items() if lock.get(n) != v} == {}


def test_windows_launcher_has_windows_line_ends():
    assert "*.cmd text eol=crlf" in (REPO / ".gitattributes").read_text()


def test_the_first_version_is_recognised_too(inst, monkeypatch):
    """0.1.0a1 has no `interface` in its answer; it must not be called damaged when it is replaced."""
    said = {"0.1.0a1": '{"version": "0.1.0a1", "installed_as": "package"}', None: '{"version": "9"}'}
    for want, text in said.items():
        monkeypatch.setattr(inst.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout=text))
        assert inst.answers(Path("atlas")) == want
