"""The service plans are text that a person copies. These tests read them with the parsers that exist here; no service is registered."""
import plistlib
import shlex
import subprocess
import xml.etree.ElementTree as ET

import pytest

from atlas_core import cli
from atlas_core.sched import service, serviceplan  # noqa: F401 (loaded before starting programs is forbidden)

HOME = "/srv/ana maría/100% $me/.atlas"


def test_the_mac_file_names_program_and_home():
    p = serviceplan.plan("macos", "/opt/a b/atlas", HOME, "/home/ana", "/usr/bin:/bin")
    d = plistlib.loads(p["content"].encode())
    assert d["ProgramArguments"] == ["/opt/a b/atlas", "--home", HOME, "scheduler", "start"]
    assert d["AbandonProcessGroup"] and d["KeepAlive"] == {"SuccessfulExit": False}


def test_the_linux_file_quotes_what_systemd_would_expand():
    p = serviceplan.plan("linux", "/opt/a b/atlas", HOME, "/home/ana", "/usr/bin:/b in")
    line = next(x for x in p["content"].splitlines() if x.startswith("ExecStart="))
    words = [w.replace("%%", "%").replace("$$", "$") for w in shlex.split(line.removeprefix("ExecStart="))]
    assert words == ["/opt/a b/atlas", "--home", HOME, "scheduler", "start"] and "%%" in line and "$$me" in line
    assert 'Environment="PATH=/usr/bin:/b in"' in p["content"] and "sudo" not in str(p) and "--user" in p["enable"][0]


def test_the_windows_file_asks_for_no_rights_and_survives_odd_names():
    p = serviceplan.plan("windows", r"C:\Users\Ana & Co\atlas.exe", "C:\\Users\\Ana & Co\\.atlas\\", r"C:\Users\Ana & Co")
    t = {e.tag.split("}")[1]: e.text for e in ET.fromstring(p["content"].replace(' encoding="UTF-16"', "")).iter()}
    assert t["RunLevel"] == "LeastPrivilege" and t["LogonType"] == "InteractiveToken" and t["ExecutionTimeLimit"] == "PT0S"
    assert t["Command"] == r"C:\Users\Ana & Co\atlas.exe" and t["Arguments"] == '--home "C:\\Users\\Ana & Co\\.atlas\\\\" scheduler start'


@pytest.mark.parametrize("home", ["/a\nExecStartPre=/bin/evil", "/a\r"])
def test_a_path_cannot_add_a_line_to_a_service(home):
    with pytest.raises(ValueError):
        serviceplan.plan("linux", "/atlas", home, "/home/a")


@pytest.mark.parametrize("system", [None, "macos", "linux", "windows", "foreground"])
def test_a_plan_changes_nothing(atlas_env, monkeypatch, capsys, system):
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("a program was started"))
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("a program was started"))
    before = sorted(str(f) for f in atlas_env.home.rglob("*")), sorted(str(f) for f in atlas_env.root.rglob("*"))
    assert cli.main(["scheduler", "plan", *(["--system", system] if system else [])]) == 0
    assert "to turn it off:" in capsys.readouterr().out
    assert before == (sorted(str(f) for f in atlas_env.home.rglob("*")), sorted(str(f) for f in atlas_env.root.rglob("*")))
