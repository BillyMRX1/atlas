"""dev/try_autostart.py tries `atlas scheduler plan` for real and only on a machine that asks for it. The tests
replace its one `call` with a fake that answers as the atlas program and as systemctl, schtasks and launchctl answer."""
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location("try_autostart", Path(__file__).resolve().parents[1] / "dev" / "try_autostart.py")
ta = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ta)


def done(code: int, out: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=None, returncode=code, stdout=out, stderr="")


def plan_for(system: str, file: str, content: str) -> dict:
    """The shape of serviceplan.plan(): system, file, content, enable, disable, notes."""
    if system == "linux":
        return {"system": "linux", "file": file, "content": content,
                "enable": ["systemctl --user daemon-reload", "systemctl --user enable --now atlas-scheduler.service"],
                "disable": ["systemctl --user disable --now atlas-scheduler.service"], "notes": []}
    return {"system": "windows", "file": file, "content": content,
            "enable": [f'schtasks /Create /TN "Atlas scheduler" /XML "{file}"', 'schtasks /Run /TN "Atlas scheduler"'],
            "disable": ['schtasks /Delete /TN "Atlas scheduler"'], "notes": []}


class Fake:
    """Records every call and answers as the real ones: the atlas program gives JSON, the system knows what it registered."""

    def __init__(self, plan: dict, never_running: bool = False):
        self.plan, self.never_running = plan, never_running
        self.calls, self.registered, self.running, self.written = [], False, False, None

    def __call__(self, argv_or_text, **kw):
        self.calls.append((argv_or_text, kw))
        return self._program(argv_or_text, kw) if isinstance(argv_or_text, list) else self._shell(argv_or_text, kw)

    def _program(self, argv, kw):
        if argv[-2:] == ["setup", "--yes"]:
            return done(0)
        if "plan" in argv:
            return done(0, json.dumps(self.plan))
        if "status" in argv:
            return done(0, json.dumps({"daemon": {"running": self.running, "pid": 7 if self.running else None}}))
        return done(1)

    def _shell(self, text, kw):
        if "is-enabled" in text:
            return done(0, "enabled\n") if self.registered else done(1, "disabled\n")
        if "/Query" in text or "launchctl print" in text:
            return done(0, "known\n") if self.registered else done(1, "not found\n")
        if "disable" in text or "bootout" in text or "/Delete" in text:
            if "/Delete" in text:
                assert kw.get("input") == "Y\n", "schtasks /Delete needs the answer a person gives at the terminal"
            self.registered = self.running = False
            return done(0)
        if any(w in text for w in ("enable", "bootstrap", "/Create", "/Run", "daemon-reload")):
            self.written = Path(self.plan["file"]).read_bytes()          # the file must exist by now
            self.registered, self.running = True, not self.never_running
            return done(0)
        return done(1)


def ask_for_it(monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("ATLAS_AUTOSTART", "1")
    monkeypatch.setattr(ta, "WAIT", 0.05)
    monkeypatch.setattr(ta, "POLL", 0)


# ------------------------------------------------------------------ the guard

@pytest.mark.parametrize("env", [{}, {"GITHUB_ACTIONS": "true"}, {"ATLAS_AUTOSTART": "1"},
                                 {"GITHUB_ACTIONS": "false", "ATLAS_AUTOSTART": "1"}, {"GITHUB_ACTIONS": "true", "ATLAS_AUTOSTART": "0"}],
                         ids=["nothing", "only github", "only autostart", "github false", "autostart 0"])
def test_it_refuses_everywhere_but_a_machine_that_asks(monkeypatch, env, capsys):
    for name in ("GITHUB_ACTIONS", "ATLAS_AUTOSTART"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    def never(*a, **kw):
        raise AssertionError("nothing may be called")

    monkeypatch.setattr(ta, "call", never)
    assert ta.main(["--atlas", "atlas", "--home", "somewhere"]) == 2
    said = capsys.readouterr().out.strip()
    assert said and len(said.splitlines()) == 1


def test_every_call_goes_through_one_function_with_a_timeout(monkeypatch):
    seen = {}

    def fake_run(argv, **kw):
        seen["argv"], seen["kw"] = argv, kw
        return done(0)

    monkeypatch.setattr(ta.subprocess, "run", fake_run)
    ta.call("do a thing", input="Y\n")
    assert seen["kw"]["timeout"] == 60 and seen["kw"]["input"] == "Y\n" and seen["kw"]["capture_output"] and seen["kw"]["text"]
    assert seen["argv"] == ("do a thing" if sys.platform == "win32" else ["/bin/sh", "-c", "do a thing"])
    ta.call(["atlas", "status"])
    assert seen["argv"] == ["atlas", "status"]


# ------------------------------------------------------------------ the run

def test_linux_registers_runs_stops_and_leaves_nothing(monkeypatch, tmp_path, capsys):
    ask_for_it(monkeypatch)
    home = tmp_path / "home"
    f = home / ".config" / "systemd" / "user" / "atlas-scheduler.service"
    plan = plan_for("linux", str(f), content="[Unit]\nDescription=Atlas scheduler\n")
    fake = Fake(plan)
    monkeypatch.setattr(ta, "call", fake)
    assert ta.main(["--atlas", "atlas", "--home", str(home)]) == 0
    out = capsys.readouterr().out
    assert "FAILED" not in out and all(x in out for x in ("1.", "2.", "3.", "4.", "5.", "6.", "7."))
    assert fake.written == plan["content"].encode("utf-8")
    assert not f.exists() and not fake.registered and not fake.running
    setup = [kw for argv, kw in fake.calls if isinstance(argv, list) and argv[-2:] == ["setup", "--yes"]]
    assert setup and setup[0]["env"]["ATLAS_HOME"] == str(home)


def test_windows_writes_utf16_with_a_bom_and_removes_the_task(monkeypatch, tmp_path, capsys):
    ask_for_it(monkeypatch)
    home = tmp_path / "home"
    f = home / "atlas-scheduler.xml"
    content = '<?xml version="1.0" encoding="UTF-16"?>\n<Task version="1.2"/>\n'
    fake = Fake(plan_for("windows", str(f), content))
    monkeypatch.setattr(ta, "call", fake)
    assert ta.main(["--atlas", "atlas", "--home", str(home)]) == 0
    assert "FAILED" not in capsys.readouterr().out
    assert fake.written[:2] in (b"\xff\xfe", b"\xfe\xff")          # a BOM
    assert fake.written.decode("utf-16") == content
    assert not f.exists() and not fake.registered


def test_a_failure_at_step_4_still_removes_and_gives_exit_code_1(monkeypatch, tmp_path, capsys):
    ask_for_it(monkeypatch)
    f = tmp_path / "home" / "atlas-scheduler.service"
    fake = Fake(plan_for("linux", str(f), content="[Unit]\n"), never_running=True)
    monkeypatch.setattr(ta, "call", fake)
    assert ta.main(["--atlas", "atlas", "--home", str(tmp_path / "home")]) == 1
    out = capsys.readouterr().out
    assert "FAILED" in out and "4." in out
    assert not f.exists()                                          # the removal ran even so
    assert not fake.registered and not fake.running
    assert any(isinstance(t, str) and "disable" in t for t, _ in fake.calls)


def test_an_existing_file_is_not_touched(monkeypatch, tmp_path, capsys):
    ask_for_it(monkeypatch)
    f = tmp_path / "atlas-scheduler.service"
    f.write_text("old\n", encoding="utf-8")
    fake = Fake(plan_for("linux", str(f), content="new\n"))
    monkeypatch.setattr(ta, "call", fake)
    assert ta.main(["--atlas", "atlas", "--home", str(tmp_path / "home")]) == 1
    assert f.read_text(encoding="utf-8") == "old\n"
    assert not [argv for argv, _ in fake.calls if isinstance(argv, str)]     # no enable and no disable was run
    assert "FAILED" in capsys.readouterr().out


def test_no_plan_is_a_failure(monkeypatch, tmp_path):
    monkeypatch.setattr(ta, "call", lambda argv, **kw: subprocess.CompletedProcess(argv, 3, "", "no"))
    assert ta.run("atlas", str(tmp_path / "home"), {}) == 1
