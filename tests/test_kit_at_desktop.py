"""The desktop half of the kit: at_desktop.py lets the check run in the desktop session when it is started over SSH. All with fakes, on every system."""
import importlib.util
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("at_desktop", REPO / "manual" / "windows" / "at_desktop.py")
atd = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(atd)
NS = {"t": atd.NAMESPACE}


def test_the_task_xml_is_exactly_what_the_contract_names():
    xml = atd.task_xml("S-1-5-21-7", "C:\\p & ä\\py.exe", "--out C:\\r & ä", "C:\\d ä & f")
    root = ET.fromstring(xml)
    assert root.tag == "{%s}Task" % atd.NAMESPACE and root.get("version") == "1.2"
    assert len(root.find("t:Triggers", NS)) == 0
    assert "Password" not in xml and "HighestAvailable" not in xml
    principal = root.find("t:Principals/t:Principal", NS)
    assert principal.find("t:UserId", NS).text == "S-1-5-21-7"
    assert principal.find("t:LogonType", NS).text == "InteractiveToken"
    assert principal.find("t:RunLevel", NS).text == "LeastPrivilege"
    assert {c.tag.split("}")[1]: c.text for c in root.find("t:Settings", NS)} == {
        "AllowStartOnDemand": "true", "MultipleInstancesPolicy": "IgnoreNew", "DisallowStartIfOnBatteries": "false",
        "StopIfGoingOnBatteries": "false", "StartWhenAvailable": "false", "Hidden": "false", "ExecutionTimeLimit": "PT2H"}
    execs = root.findall("t:Actions/t:Exec", NS)
    assert len(execs) == 1
    assert {c.tag.split("}")[1]: c.text for c in execs[0]} == {
        "Command": "C:\\p & ä\\py.exe", "Arguments": "--out C:\\r & ä", "WorkingDirectory": "C:\\d ä & f"}
    assert xml.count("&") == xml.count("&amp;") + xml.count("&lt;") + xml.count("&gt;")


class Tasks:
    """Stands in for schtasks: on /Create it remembers the folder and what lies in it; on /Run it can say no."""

    def __init__(self, run_ok=True, last_result="267011"):
        self.calls, self.others, self.folder = [], [], None
        self.run_ok, self.name, self.xml, self.last_result = run_ok, None, None, last_result

    def __call__(self, argv, **kw):
        (self.calls if argv[0] in ("schtasks", "taskkill") else self.others).append(list(argv))
        if argv[0] == "icacls":
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[0] == "powershell":
            return subprocess.CompletedProcess(argv, 0, self.last_result, "")
        if argv[1] == "/Create":
            self.folder = Path(argv[argv.index("/XML") + 1]).parent
            self.name = (self.folder / "task").read_text(encoding="utf-8")
            self.xml = (self.folder / "task.xml").read_bytes()
        elif argv[1] == "/Run" and not self.run_ok:
            return subprocess.CompletedProcess(argv, 1, "", "Access is denied.")
        return subprocess.CompletedProcess(argv, 0, "", "")


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds


def test_outer_shows_every_text_whole_and_takes_the_exit_code():
    fake, clock, got = Tasks(), Clock(), []
    raw = "Atlas says ä at the desktop\n".encode("utf-8")
    pieces = iter([raw[:raw.index(0xC3) + 1], raw[raw.index(0xC3) + 1:]])       # the ä falls between two reads

    def sleep(seconds):
        clock.sleep(seconds)
        (fake.folder / "started").write_text("4711", encoding="utf-8")
        piece = next(pieces, None)
        if piece is None:
            with open(fake.folder / "output.txt", "ab") as made:
                made.write(b"the last line\n")               # printed in the same moment in which the check ends
            (fake.folder / "code").write_text("3", encoding="utf-8")
        else:
            with open(fake.folder / "output.txt", "ab") as made:
                made.write(piece)

    assert atd.outer("kit", [], call=fake, sleep=sleep, say=lambda text, end="": got.append(text), clock=clock) == 3
    assert "".join(got) == "Atlas says ä at the desktop\nthe last line\n"
    assert [c[1] for c in fake.calls] == ["/Create", "/Run", "/Delete"]
    assert "/F" not in fake.calls[0] and fake.calls[-1][-1] == "/F"
    assert fake.name.startswith("Atlas check ") and len(fake.name) == len("Atlas check ") + 16
    assert fake.xml.decode("utf-16").startswith("<?xml")
    assert fake.folder.name.startswith("atlas-desktop-") and not fake.folder.exists()


def test_outer_says_blocked_when_nobody_is_logged_in():
    fake, clock, got = Tasks(), Clock(), []
    assert atd.outer("kit", [], call=fake, sleep=clock.sleep, say=lambda text, end="": got.append(text), clock=clock) == 3
    assert got == ["BLOCKED  nobody is logged in at the desktop of this computer with this account; log in there and start again"]
    assert [c[1] for c in fake.calls] == ["/Create", "/Run", "/Delete"]
    assert not fake.folder.exists()


def test_outer_says_blocked_with_the_word_of_windows_when_run_fails():
    fake, clock, got = Tasks(run_ok=False), Clock(), []
    assert atd.outer("kit", [], call=fake, sleep=clock.sleep, say=lambda text, end="": got.append(text), clock=clock) == 3
    assert got == ["BLOCKED  Access is denied."]
    assert [c[1] for c in fake.calls] == ["/Create", "/Run", "/Delete"]
    assert not fake.folder.exists()


def test_outer_ends_and_deletes_and_removes_the_folder_on_ctrl_c():
    fake = Tasks()

    def stop(seconds):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        atd.outer("kit", [], call=fake, sleep=stop, say=lambda text, end="": None, clock=Clock())
    assert [c[1] for c in fake.calls] == ["/Create", "/Run", "/End", "/Delete"]
    assert not fake.folder.exists()


def test_a_check_that_runs_ends_with_everything_it_started_on_ctrl_c():
    fake = Tasks()

    def begin(seconds):
        if (fake.folder / "started").exists():
            raise KeyboardInterrupt
        (fake.folder / "started").write_text("4711", encoding="utf-8")

    with pytest.raises(KeyboardInterrupt):
        atd.outer("kit", [], call=fake, sleep=begin, say=lambda text, end="": None, clock=Clock())
    assert [c[1] for c in fake.calls] == ["/Create", "/Run", "/PID", "/End", "/Delete"]
    assert fake.calls[2] == ["taskkill", "/PID", "4711", "/T", "/F"]
    assert not fake.folder.exists()


def test_inner_really_runs_the_check_and_leaves_its_code(tmp_path, monkeypatch):
    kit = tmp_path / "kit"
    kit.mkdir()
    (kit / "verify.py").write_text("import sys\nprint('hi ä')\nsys.exit(7)\n", encoding="utf-8")
    folder = tmp_path / "folder"
    folder.mkdir()

    class FastTime:
        step = 0.0

        @classmethod
        def monotonic(cls):
            cls.step += 100.0
            return cls.step

        @staticmethod
        def sleep(seconds):
            pass

    monkeypatch.setattr(atd, "time", FastTime)
    assert atd.inner(folder, kit, []) == 7
    assert (folder / "started").is_file()
    assert (folder / "code").read_text(encoding="utf-8") == "7"
    assert not (folder / "code.tmp").exists()
    assert "hi ä" in (folder / "output.txt").read_text(encoding="utf-8")


def test_when_the_connection_broke_the_inner_half_removes_the_task_and_the_folder(tmp_path, monkeypatch):
    folder, called = tmp_path / "atlas-desktop-x", []
    folder.mkdir()
    (folder / "task").write_text("Atlas check 0123456789abcdef", encoding="utf-8")
    monkeypatch.setattr(atd, "time", type("T", (), {"monotonic": staticmethod(iter(range(0, 10000, 100)).__next__), "sleep": staticmethod(lambda s: None)}))
    monkeypatch.setattr(atd.subprocess, "run", lambda argv, **k: called.append(argv))
    atd._hand_over(folder, 0)
    assert called == [["schtasks", "/Delete", "/TN", "Atlas check 0123456789abcdef", "/F"]] and not folder.exists()
    other = tmp_path / "other"                           # no task of ours is named there: nothing is deleted
    other.mkdir()
    (other / "task").write_text("Backup", encoding="utf-8")
    atd._hand_over(other, 0)
    assert len(called) == 1 and other.exists()


def test_the_source_names_no_trick_and_no_rights():
    src = (REPO / "manual" / "windows" / "at_desktop.py").read_text(encoding="utf-8")
    for word in ("/RP", "/RU", "HIGHEST", "password=", "sc.exe", "PsExec", "AutoAdminLogon"):
        assert word not in src


def test_the_rights_are_given_for_the_sid_once_and_before_any_file(monkeypatch):
    fake, clock = Tasks(), Clock()
    sid, seen = "S-1-5-21-7", []
    monkeypatch.setattr(atd, "_sid", lambda: sid)
    real = fake.__call__

    def watch(argv, **kw):
        if argv[0] == "icacls":                           # looked at now: the folder is made and empty
            seen.append((argv[1], sorted(p.name for p in Path(argv[1]).iterdir())))
        return real(argv, **kw)

    assert atd.outer("kit", [], call=watch, sleep=clock.sleep, say=lambda text, end="": None, clock=clock) == 3
    assert len(seen) == 1 and seen[0][1] == []
    assert fake.others[0] == ["icacls", seen[0][0], "/grant", f"*{sid}:(OI)(CI)F"]
    assert f"<UserId>{sid}</UserId>" in fake.xml.decode("utf-16") and not Path(seen[0][0]).exists()


def test_a_refusal_of_icacls_blocks_before_any_task_is_made(monkeypatch):
    fake, clock, got = Tasks(), Clock(), []
    monkeypatch.setattr(atd, "_sid", lambda: "S-1-5-21-7")

    def deny(argv, **kw):
        if argv[0] == "icacls":
            fake.others.append(list(argv))
            return subprocess.CompletedProcess(argv, 1, "", "Access is denied.")
        return fake(argv, **kw)

    assert atd.outer("kit", [], call=deny, sleep=clock.sleep, say=lambda text, end="": got.append(text), clock=clock) == 3
    assert got == ["BLOCKED  Access is denied."] and "/Create" not in [c[1] for c in fake.calls]
    assert fake.others and not Path(fake.others[0][1]).exists()


def test_a_task_that_ran_but_never_answered_fails():
    fake, clock, got = Tasks(last_result="1"), Clock(), []
    assert atd.outer("kit", [], call=fake, sleep=clock.sleep, say=lambda text, end="": got.append(text), clock=clock) == 1
    assert got == ["FAILED  the check was started at the desktop, but it ended before it could answer"]
    assert [c[1] for c in fake.calls] == ["/Create", "/Run", "/Delete"] and not fake.folder.exists()


@pytest.mark.parametrize("answer", ["267011", "", "abc"])
def test_a_task_that_never_ran_stays_blocked(answer):
    fake, clock, got = Tasks(last_result=answer), Clock(), []
    assert atd.outer("kit", [], call=fake, sleep=clock.sleep, say=lambda text, end="": got.append(text), clock=clock) == 3
    assert got == [atd.BLOCKED]


def test_without_a_sid_on_windows_no_rights_are_given(monkeypatch):
    called = []
    monkeypatch.setattr(atd.sys, "platform", "win32")
    assert atd._open_for(Path("C:\\nowhere"), "", lambda argv, **kw: called.append(argv)) == "the account of this connection is not known"
    assert called == []


@pytest.mark.skipif(sys.platform != "win32", reason="Windows decides about these rights")
def test_the_rights_reach_the_account_itself_on_windows(tmp_path):
    folder = Path(tempfile.mkdtemp(prefix="atlas-desktop-"))
    try:
        assert atd._open_for(folder, atd._sid(), subprocess.run) == ""
        saved = tmp_path / "saved.txt"
        subprocess.run(["icacls", str(folder), "/save", str(saved)], capture_output=True)
        assert atd._sid() in saved.read_text(encoding="utf-16")
    finally:
        shutil.rmtree(folder, ignore_errors=True)
