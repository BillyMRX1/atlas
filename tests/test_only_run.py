"""Linux: a program may start others only from the folders it was given (Landlock)."""
import subprocess
import sys
from pathlib import Path

import pytest

from atlas_core import onlyrun

RUN = [sys.executable, "-I", "-S", str(Path(onlyrun.__file__))]
LINUX = pytest.mark.skipif(sys.platform != "linux", reason="Linux")


def go(folders, *cmd):
    return subprocess.run([*RUN, *map(str, folders), "--", *map(str, cmd)], capture_output=True, text=True, timeout=60)


def test_usage_and_no_atlas_import():
    assert subprocess.run(RUN, capture_output=True, text=True).returncode == 2
    assert go(["/usr"]).returncode == 2 and go(["relative"], "/usr/bin/true").returncode == 2
    assert "atlas_core" not in Path(onlyrun.__file__).read_text().replace("atlas_core/", "")


@pytest.mark.skipif(sys.platform == "linux", reason="elsewhere")
def test_other_systems_refuse():
    r = go(["/usr"], "/usr/bin/true")
    assert r.returncode == 126 and "cannot" in r.stderr and "Traceback" not in r.stderr


@LINUX
def test_control_and_refusal(tmp_path):
    tool = tmp_path / "tool"
    tool.write_text("#!/bin/sh\necho ran\n")
    tool.chmod(0o755)
    (tmp_path / "copy").write_bytes(Path("/bin/true").resolve().read_bytes())
    (tmp_path / "copy").chmod(0o755)
    system = [d for d in ("/usr", "/bin", "/lib", "/lib64") if Path(d).exists()]
    assert go(system, "/bin/sh", "-c", "echo fine; exit 3").returncode == 3
    assert go([*system, tmp_path], tool).stdout == "ran\n"          # the control: with the folder it runs
    for cmd in ((tool,), ("/bin/sh", "-c", str(tool)), ("/bin/sh", "-c", str(tmp_path / "copy")),
                ("/bin/sh", "-c", f"/bin/sh -c {tool}")):          # children inherit it
        r = go(system, *cmd)
        assert r.returncode in (126, 127) and "ran" not in r.stdout and "ermission denied" in r.stderr, (cmd, r)
    assert go(system, "/bin/sh", tool).stdout == "ran\n"          # reading a script is no start of a program, as on macOS


@LINUX
def test_other_rights_stay(tmp_path):
    system = [d for d in ("/usr", "/bin", "/lib", "/lib64") if Path(d).exists()]
    assert go(system, "/bin/sh", "-c", f"echo x > {tmp_path}/f && cat {tmp_path}/f").stdout == "x\n"


@LINUX
def test_a_folder_that_does_not_exist_is_an_error():
    r = go(["/usr", "/nonexistent"], "/usr/bin/true")
    assert r.returncode == 126 and "/nonexistent" in r.stderr
