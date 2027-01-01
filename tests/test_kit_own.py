"""tests/test_kit_own.py — manual/own.py keeps the verification inside its own new temporary folder."""
import importlib.util
import os
import stat
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("atlas_kit_own", REPO / "manual" / "own.py")
own = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(own)
WINDOWS = sys.platform == "win32"


def test_private_env_keeps_nothing_of_the_user_and_places_everything_below_base(tmp_path):
    base = tmp_path / "base"
    base.mkdir()
    env = {"PATH": "/usr/bin", "HOME": "/home/someone", "PYTHONPATH": "/somewhere", "PYTHONHOME": "/x",
           "UV_CACHE_DIR": "/user/cache", "PIP_CACHE_DIR": "/user/pip", "PYTEST_ADDOPTS": "-n",
           "NPM_CONFIG_REGISTRY": "https://u", "npm_config_proxy": "http://u", "VIRTUAL_ENV": "/user/venv", "ATLAS_HOME": "/user/atlas"}
    before = dict(env)
    out = own.private_env(env, base)
    assert env == before
    for name in ("PYTHONPATH", "PYTHONHOME", "PYTEST_ADDOPTS", "NPM_CONFIG_REGISTRY", "npm_config_proxy", "VIRTUAL_ENV", "ATLAS_HOME"):
        assert name not in out
    assert out["PATH"] == "/usr/bin" and out["HOME"] == "/home/someone"
    for name in ("TEMP", "TMP", "TMPDIR", "UV_CACHE_DIR", "PIP_CACHE_DIR", "UV_PYTHON_INSTALL_DIR",
                 "npm_config_cache", "npm_config_userconfig", "ATLAS_TARGET_HOME", "ATLAS_COORDINATION_DIR"):
        assert Path(out[name]).is_relative_to(base), name
    assert (base / "t").is_dir() and out["TEMP"] == str(base / "t")
    assert out["UV_PYTHON_DOWNLOADS"] == "never" and out["PYTHONDONTWRITEBYTECODE"] == "1"


def test_discard_removes_base_and_leaves_a_linked_file_alone(tmp_path):
    base = tmp_path / "base"
    outside = tmp_path / "outside.py"
    outside.write_bytes(b"keep me")
    outside.chmod(0o444)
    (base / "venv").mkdir(parents=True)
    (base / "venv" / "f").write_text("x")
    ro = base / "ro"
    ro.mkdir()
    try:
        (ro / "python").symlink_to(outside)
    except OSError as e:
        pytest.skip(f"this system refuses a symbolic link: {e}")
    (ro / "locked").write_text("y")
    ro.chmod(0o500)
    assert own.discard(base) is True
    assert not base.exists()
    assert outside.read_bytes() == b"keep me" and stat.S_IMODE(outside.stat().st_mode) == 0o444


def test_own_processes_finds_by_program_and_command_line(tmp_path):
    base = tmp_path / "base"
    here, parent = os.getpid(), os.getppid()
    listing = [(100, 1, f"{base / 'venv' / 'bin' / 'python'} -m pytest"),
               (101, 1, "/usr/bin/python3 /other/tool"),
               (102, parent, f"watcher {base}"),
               (103, 1, f"{base}x/tool"),
               (104, 1, f"note: {base}x"),
               (here, 1, f"us {base}"),
               (parent, 1, f"the shell {base}")]
    assert {pid for pid, _ in own.own_processes(base, listing)} == {100, 102}


def test_own_processes_on_windows_ignores_letter_case(tmp_path):
    base = tmp_path / "Base-folder"
    found = own.own_processes(base, [(1, 1, str(base).upper() + "/tool.exe")])
    assert ([pid for pid, _ in found] == [1]) is WINDOWS


def test_own_processes_raises_when_the_tool_gives_no_answer(monkeypatch):
    monkeypatch.setattr(own.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=1, stdout=""))
    with pytest.raises(OSError):
        own.own_processes(Path("/tmp/base"))


@pytest.mark.skipif(WINDOWS, reason="taskkill is the Windows way; killpg is tried here")
def test_stop_ends_a_child_and_its_grandchild():
    code = "import subprocess,sys,time; p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)']); print(p.pid,flush=True); time.sleep(60)"
    child = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True, start_new_session=True)
    grandchild = int(child.stdout.readline())
    own.stop(child)
    child.wait(timeout=30)
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        try:
            os.kill(grandchild, 0)
        except ProcessLookupError:
            break
        time.sleep(0.2)
    else:
        pytest.fail("the grandchild still lives")


def test_profiles_is_empty_off_windows():
    if not WINDOWS:
        assert own.profiles() == set()


@pytest.mark.skipif(WINDOWS, reason="Unix mode bits")
def test_discard_removes_write_protected_folders_in_each_other(tmp_path):
    base, real = tmp_path / "base", tmp_path / "real"
    real.mkdir(mode=0o500)
    deep = base / "a" / "b" / "c" / "d"
    deep.mkdir(parents=True)
    (deep / "f").write_text("x")
    (deep / "link").symlink_to(real)
    for f in (deep, *list(deep.parents)[:4]):
        f.chmod(0o500)
    assert own.discard(base) is True
    assert not base.exists() and real.stat().st_mode & 0o777 == 0o500 and tmp_path.exists()


def test_a_real_process_of_the_folder_is_found(tmp_path):
    code = tmp_path / "wait.py"
    code.write_text("import time; time.sleep(60)")
    child = subprocess.Popen([sys.executable, str(code)])
    try:
        assert child.pid in [pid for pid, _ in own.own_processes(tmp_path)]
        assert own.own_processes(tmp_path / "other") == []
    finally:
        child.kill()
        child.wait()


def test_only_a_program_that_lies_in_the_folder_is_ours_to_end(tmp_path):
    assert own.runs_from(tmp_path, f"{tmp_path / 'venv' / 'python'} -c x") and own.runs_from(tmp_path, f'"{tmp_path / "venv" / "python"}" -c x')
    assert not own.runs_from(tmp_path, f"tail -f {tmp_path / 'log.txt'}") and not own.runs_from(tmp_path, f"{tmp_path}x{os.sep}python")
