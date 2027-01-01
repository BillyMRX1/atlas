"""The desktop kit: START-HERE.cmd for a person who is no programmer, and the parts of verify.py that bring the real Pi, seat the check and clean the archive."""
import hashlib
import importlib.util
import io
import json
import os
import platform
import shutil
import stat
import subprocess
import sys
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("atlas_kit_desktop_verify", REPO / "manual" / "verify.py")
verify = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(verify)
import own  # verify.py put its own folder at the front of sys.path

CMD = (REPO / "manual/windows/START-HERE.cmd").read_bytes().decode("ascii")
READ_ME = (REPO / "manual/windows/READ-ME-FIRST.txt").read_text(encoding="utf-8")
SSH_DETAIL = "this is a connection from another computer; start the kit at the desktop"


def test_start_here_is_ascii_and_runs_the_kit():
    assert "verify.py" in CMD and "--with-pi" in CMD and "--out" in CMD and "results" in CMD
    assert "ExecutionPolicy" not in CMD and "runas" not in CMD.lower()
    assert "ATLAS_NO_PAUSE" in CMD and "pause" in CMD
    assert "%~dp0" in CMD and "for %%v in (3.14 3.13 3.12)" in CMD
    assert "uv run --no-project --python 3.12" in CMD and "docs.astral.sh/uv" in CMD


def test_read_me_first_is_short_and_plain():
    assert len(READ_ME.splitlines()) <= 25
    for word in ("START-HERE.cmd", "20 minutes", "administrator", "PASSED", "FAILED", "BLOCKED", "results", "trust"):
        assert word in READ_ME


def test_make_kits_puts_the_desktop_files_at_the_top_with_crlf():
    text = (REPO / "manual/make_kits.py").read_text(encoding="utf-8")
    assert '"START-HERE.cmd"' in text and '"READ-ME-FIRST.txt"' in text
    assert 'b"\\r\\n"' in text


def test_the_pi_version_stands_at_the_top_as_a_constant():
    assert verify.PI == "@earendil-works/pi-coding-agent@1.12.0"


def test_verify_offers_with_pi():
    r = subprocess.run([sys.executable, str(REPO / "manual/verify.py"), "--help"], capture_output=True, text=True)
    assert r.returncode == 0 and "--with-pi" in r.stdout


class Recorder:
    """Stands in for the run() of verify.py: remembers every call and says yes."""

    def __init__(self, ok=True):
        self.calls, self.ok = [], ok

    def __call__(self, label, *argv, **more):
        self.calls.append((label, argv, more))
        return self.ok, 0, ""


def test_bring_pi_installs_into_the_kit_folder_with_a_private_cache(tmp_path, monkeypatch):
    run, base = Recorder(), tmp_path / "base"
    monkeypatch.setattr("shutil.which", lambda name: {"npm": "npm-somewhere", "node": "node-somewhere"}.get(name))
    got = verify.bring_pi(run, base, "old-path")
    front = base / "pi" if verify.WINDOWS else base / "pi" / "bin"
    assert got == f"{front}{os.pathsep}old-path"
    _, argv, more = run.calls[0]
    assert argv[:2] == ("npm-somewhere", "install")
    assert argv[argv.index("--prefix") + 1] == str(base / "pi")
    assert {"--global", "--ignore-scripts", "--no-audit", "--no-fund"} <= set(argv)
    assert argv[-1] == verify.PI
    assert more["npm_config_update_notifier"] == "false"
    for key in ("npm_config_cache", "npm_config_userconfig"):
        assert key in more and Path(more[key]).is_relative_to(base)


def test_bring_pi_without_node_calls_nothing(tmp_path, monkeypatch):
    run = Recorder()
    monkeypatch.setattr("shutil.which", lambda name: None)
    assert verify.bring_pi(run, tmp_path / "base", "old-path") is None
    assert run.calls == []


def test_bring_pi_when_npm_says_no(tmp_path, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: "somewhere")
    assert verify.bring_pi(Recorder(ok=False), tmp_path / "base", "old-path") is None


def test_the_row_about_the_real_pi_says_why_when_node_is_missing():
    assert "Node.js is not installed; the rest was checked" in (REPO / "manual/verify.py").read_text(encoding="utf-8")


@pytest.mark.parametrize("environ, got", [
    ({"SSH_CONNECTION": "1 2 3 4"}, ("BLOCKED", SSH_DETAIL)),
    ({"SSH_CLIENT": "1 2 3"}, ("BLOCKED", SSH_DETAIL)),
    ({}, ("PASSED", "")),
])
def test_seat_on_windows(environ, got):
    assert verify.seat("windows", environ) == got


def test_seat_has_no_row_on_other_systems():
    assert verify.seat("linux", {"SSH_CONNECTION": "1 2 3 4"}) is None
    assert verify.seat("macos", {}) is None


def kit(tmp_path, monkeypatch) -> None:
    """A stand-in kit folder with the pieces finish() reads."""
    here = tmp_path / "kit"
    (here / "src" / "dev").mkdir(parents=True)
    shutil.copy(REPO / "dev" / "evidence.py", here / "src" / "dev" / "evidence.py")
    (here / "dist").mkdir()
    (here / "dist" / "atlas_core-9.9.9-py3-none-any.whl").write_bytes(b"wheel")
    monkeypatch.setattr(verify, "HERE", here)


def a_private_name() -> str:
    for name in {Path.home().name, os.environ.get("USERNAME", ""), os.environ.get("USER", ""), platform.node(), platform.node().split(".")[0]}:
        if len(name) > 2:
            return name
    pytest.skip("this machine offers no private name to test with")


def archived(tmp_path, monkeypatch, xml: str, states: str) -> zipfile.ZipFile:
    kit(tmp_path, monkeypatch)
    base = tmp_path / "base"
    base.mkdir()
    (base / "sandbox.xml").write_text(xml, encoding="utf-8")
    (base / "sandbox.json").write_text(states, encoding="utf-8")
    verify.rows.clear()
    verify.logs.clear()
    verify.finish(type("Args", (), {"out": tmp_path / "out", "keep": True})(), base, {})
    return zipfile.ZipFile(next((tmp_path / "out").glob("*.zip")))


def test_sandbox_xml_goes_into_the_archive_clean_and_parsable(tmp_path, monkeypatch):
    who, base = a_private_name(), tmp_path / "base"
    xml_text = f'<testsuite name="suite of {who}"><testcase classname="{who}.one"><failure message="in {base} and {who}">boom</failure></testcase></testsuite>'
    with archived(tmp_path, monkeypatch, xml_text, json.dumps({"system": "windows", "states": {}, "problems": [who]})) as z:
        xml = z.read("sandbox.xml").decode("utf-8")
        assert ET.fromstring(xml).tag == "testsuite"
        root = ET.fromstring(xml)
        assert who not in xml and str(base) not in xml
        assert "<PRIVATE>" in root.get("name") and "<TEMP>" in root.find("testcase/failure").get("message")
        assert "left_out" not in json.loads(z.read("result.json"))
        assert json.loads(z.read("sandbox.json"))["system"] == "windows"


def test_a_broken_sandbox_xml_is_left_out_and_said(tmp_path, monkeypatch):
    with archived(tmp_path, monkeypatch, "<testsuite><oops>", "{}") as z:
        assert "sandbox.xml" not in z.namelist()
        assert json.loads(z.read("result.json"))["left_out"] == ["sandbox.xml"]


def test_a_broken_sandbox_json_is_left_out_and_said(tmp_path, monkeypatch):
    with archived(tmp_path, monkeypatch, "<testsuite/>", "{broken") as z:
        assert "sandbox.json" not in z.namelist()
        assert json.loads(z.read("result.json"))["left_out"] == ["sandbox.json"]


def test_own_discard_removes_a_read_only_file(tmp_path):
    base = tmp_path / "base"
    (base / "sub").mkdir(parents=True)
    locked = base / "sub" / "locked.txt"
    locked.write_text("x")
    locked.chmod(stat.S_IREAD)
    assert own.discard(base)
    assert not base.exists()


def test_the_search_programs_come_only_as_the_known_files(tmp_path, monkeypatch):
    def packed(name):
        b = io.BytesIO()
        with zipfile.ZipFile(b, "w") as z:
            z.writestr(f"x/{name}", "MZ " + name)
        return b.getvalue()
    good = {f"https://here/{n}": packed(n) for n in ("rg.exe", "fd.exe")}
    monkeypatch.setitem(verify.bring_search.__globals__, "SEARCH", {a.rsplit("/", 1)[1]: (a, hashlib.sha256(d).hexdigest()) for a, d in good.items()})
    path, wrong = verify.bring_search(tmp_path, "old", good.get)
    assert wrong == "" and path == f"{tmp_path / 'search'}{os.pathsep}old" and (tmp_path / "search" / "fd.exe").read_text() == "MZ fd.exe"
    other = tmp_path / "other"
    other.mkdir()
    path, wrong = verify.bring_search(other, "old", lambda a: packed("rg.exe") + b"changed")
    assert path == "old" and "not the known file" in wrong and not list((other / "search").iterdir())
    path, wrong = verify.bring_search(other, "old", lambda a: (_ for _ in ()).throw(OSError("no network")))
    assert path == "old" and "no network" in wrong


def test_the_window_stays_open_also_when_nothing_could_start():
    text = (Path(__file__).parents[1] / "manual/windows/START-HERE.cmd").read_text(encoding="utf-8")
    ways = [line for line in text.splitlines() if 'set "code=3"' in line]
    after = [text.splitlines()[text.splitlines().index(line) + 1] for line in ways]
    assert len(ways) == 3 and all("goto :wait" in line + following for line, following in zip(ways, after))
    assert "exit /b 3" not in text and text.rstrip().endswith("exit /b %code%")
