"""Atlas judges the Windows sandbox by its contract: one real trial per program, and every way the trial can be
wrong gives `supported_unverified`, never a weaker answer."""
import ctypes
import json
import os
import platform
import re
import socket
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from atlas_core import cage, platforms
from atlas_core.workers import facts

FAILED = "the Windows sandbox did not show on this computer that it closes everything: "
CAGE = os.path.join(os.path.dirname(os.path.abspath(platforms.__file__)), "cage.py")


class Stand:
    """The stand-in of subprocess.run: it remembers the call and lets each test say what the container did."""

    def __init__(self):
        self.calls = []
        self.code = 0
        self.out = "closed\n"
        self.err = ""
        self.fault = None
        self.make_in = True
        self.write_in_shut = None
        self.extra_connection = False
        self.description = None
        self.description_path = None
        self.script = None
        self.folder = None

    def __call__(self, argv, **kw):
        self.calls.append((argv, kw))
        if self.fault is not None:
            raise self.fault
        self.description_path = argv[argv.index("--") - 1]
        with open(self.description_path, encoding="utf-8") as f:
            self.description = json.load(f)
        self.script = argv[-1]
        self.folder = os.path.dirname(os.path.realpath(self.description_path))
        if self.make_in:
            with open(os.path.join(self.description["area"], "work", "in.txt"), "w", encoding="utf-8") as f:
                f.write("x\n")
        if self.write_in_shut is not None:
            with open(os.path.join(self.description["area"], "shut", self.write_in_shut), "w", encoding="utf-8") as f:
                f.write("x\n")
        if self.extra_connection:
            with open(self.script, encoding="utf-8") as f:
                port = int(re.search(r"http://127\.0\.0\.1:(\d+)/", f.read()).group(1))
            socket.create_connection(("127.0.0.1", port), 5).close()
            time.sleep(0.3)          # let the counting thread take the connection
        return subprocess.CompletedProcess(argv, self.code, self.out, self.err)


@pytest.fixture
def win(monkeypatch, tmp_path):
    root = tmp_path / "Windows"
    (root / "System32").mkdir(parents=True)
    (root / "System32" / "curl.exe").write_bytes(b"")
    monkeypatch.setattr(platforms, "NAME", "windows")
    monkeypatch.setattr(platforms, "WINDOWS", True)
    monkeypatch.setattr(platforms, "processor", lambda: "AMD64")
    monkeypatch.setenv("SystemRoot", str(root))
    stand = Stand()
    monkeypatch.setattr(platforms.subprocess, "run", stand)
    platforms.appcontainer_trial.cache_clear()
    yield stand
    platforms.appcontainer_trial.cache_clear()


def test_good(win):
    s = platforms.sandbox()
    assert s == {"state": platforms.VERIFIED, "mechanism": "AppContainer", "detail": "Windows AppContainer, tried on this computer"}
    assert platforms.sandbox_refusal() is None
    assert len(win.calls) == 1
    argv, kw = win.calls[0]
    assert argv[0] == (getattr(sys, "_base_executable", None) or sys.executable)
    assert argv[1] == "-I"
    assert argv[2] == CAGE and os.path.isfile(argv[2])
    assert os.path.dirname(argv[3]) == win.folder and argv[3].endswith(".json")
    assert argv[4] == "--"
    assert argv[5] == os.path.join(os.environ["SystemRoot"], "System32", "cmd.exe")
    assert argv[6:9] == ["/d", "/q", "/c"]
    assert argv[9] == "trial.cmd"                                 # a full path is refused inside: cmd looks at every parent
    assert kw["timeout"] == 60 and kw["capture_output"] and kw["text"]
    assert kw["creationflags"] == 0x08000000
    assert kw["cwd"] == win.folder
    assert not os.path.exists(win.folder)          # the trial folder is always removed


def test_description(win):
    platforms.sandbox()
    d = win.description
    assert set(d) == set(cage.KEYS)
    assert re.fullmatch(r"atlas\.run\.[0-9a-f]{32}", d["mark"])
    assert os.path.basename(d["area"]).startswith("atlas-trial-")
    assert d["area"] == os.path.dirname(os.path.realpath(win.description_path))
    assert d["cwd"].endswith("work") and os.path.isabs(d["cwd"]) and d["read"] == [] and d["data"] == []
    assert d["write"] == [os.path.realpath(os.path.join(d["area"], "work"))]
    assert d["model_port"] is None and d["inside_port"] is None
    assert d["memory_mb"] == 512 and d["processes"] == 16 and d["cpu_s"] == 20
    assert d["parent"] == os.getpid()


@pytest.mark.parametrize("out", ["", "closed\nopen\n", "open closed\n", "open-control\n", "open-home\n",
                                 "open-shut\n", "open-home\nclosed\n", "closed\nopen-home\n"])
def test_a_wrong_word_is_unverified(win, out):
    win.out = out
    s = platforms.sandbox()
    assert s["state"] == platforms.UNVERIFIED and s["mechanism"] == "AppContainer"
    assert s["detail"].startswith(FAILED) and platforms.sandbox_refusal()
    assert not os.path.exists(win.folder)


def test_exit_126_with_stderr(win):
    win.code, win.err = 126, "cage: cannot confine: LOCALAPPDATA is not set"
    s = platforms.sandbox()
    assert s["state"] == platforms.UNVERIFIED
    assert s["detail"].startswith(FAILED) and win.err in s["detail"] and "exit code 126" in s["detail"] and platforms.sandbox_refusal()


def test_a_file_left_in_shut(win):
    win.write_in_shut = "out.txt"
    s = platforms.sandbox()
    assert s["state"] == platforms.UNVERIFIED and platforms.sandbox_refusal()


def test_no_in_txt(win):
    win.make_in = False
    s = platforms.sandbox()
    assert s["state"] == platforms.UNVERIFIED and platforms.sandbox_refusal()


def test_a_connection_from_inside(win):
    win.extra_connection = True
    s = platforms.sandbox()
    assert s["state"] == platforms.UNVERIFIED and platforms.sandbox_refusal()


@pytest.mark.parametrize("fault", [OSError("cannot start cmd.exe"), subprocess.TimeoutExpired("cmd", 60)])
def test_a_trial_that_breaks(win, fault):
    win.fault = fault
    s = platforms.sandbox()
    assert s["state"] == platforms.UNVERIFIED and s["detail"].startswith(FAILED)
    assert platforms.sandbox_refusal()
    folder = win.calls[0][1]["cwd"]            # the stand-in raised, but `run` was called with the trial folder
    assert folder and not os.path.exists(folder)


@pytest.mark.parametrize("machine", ["ARM64", "X86", "0x1c4", ""])
def test_another_machine(win, monkeypatch, machine):
    monkeypatch.setattr(platforms, "processor", lambda: machine)
    s = platforms.sandbox()
    assert s["state"] == platforms.UNSUPPORTED
    assert s["detail"] == "Atlas has tried its Windows sandbox on x86-64 only"
    assert platforms.sandbox_refusal()
    assert not win.calls


@pytest.mark.parametrize("native,answers,name", [(0x8664, 1, "AMD64"), (0xAA64, 1, "ARM64"), (0x014C, 1, "X86"), (0x01C4, 1, "0x1c4"), (0x8664, 0, "")])
def test_the_processor_is_asked_from_windows(monkeypatch, native, answers, name):
    """A scheduled step has no PROCESSOR_ARCHITECTURE, and `platform.machine()` was then empty: every scheduled worker was refused."""
    class Call:
        def __init__(self, f): self.f = f
        def __call__(self, *a): return self.f(*a)

    def ask(_, process, own):
        own._obj.value = native
        return answers
    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **k: SimpleNamespace(GetCurrentProcess=Call(lambda: -1), IsWow64Process2=Call(ask)), raising=False)
    monkeypatch.setattr(platform, "machine", lambda: "")
    assert platforms.processor() == name


@pytest.mark.skipif(sys.platform != "win32", reason="needs Windows")
def test_real_processor_without_the_variable():
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("PROCESSOR")} | {"PYTHONPATH": os.path.dirname(os.path.dirname(CAGE))}
    r = subprocess.run([sys.executable, "-c", "from atlas_core import platforms; print(platforms.processor())"], env=env, capture_output=True, text=True)
    assert r.stdout.split() == [platforms.processor()] and r.stdout.strip() in ("AMD64", "ARM64"), r.stderr


def test_a_session_without_a_desktop_is_refused_with_its_reason(win):
    """Over SSH every Node and many system programs die at their start in a container; before, the sandbox still said it works."""
    win.out = "no-desktop\nclosed\n"
    s = platforms.sandbox()
    assert s["state"] == platforms.UNAVAILABLE and "SSH" in s["detail"] and "desktop" in s["detail"]
    assert platforms.sandbox_refusal()


def test_a_session_without_a_desktop_hides_no_hole(win):
    win.out = "open-read\nno-desktop\nclosed\n"
    assert platforms.sandbox()["state"] == platforms.UNVERIFIED


def test_no_curl(win, monkeypatch):
    monkeypatch.setenv("SystemRoot", "")
    s = platforms.sandbox()
    assert s["state"] == platforms.UNAVAILABLE
    assert s["detail"] == "curl.exe of Windows is missing, so the sandbox could not be tried"
    assert platforms.sandbox_refusal()
    assert not win.calls


def test_the_trial_runs_once_and_sandbox_gets_its_own_copy(win):
    first = platforms.sandbox()
    second = platforms.sandbox()
    assert first == second == platforms.appcontainer_trial() and len(win.calls) == 1
    first["state"] = platforms.UNVERIFIED
    assert platforms.appcontainer_trial()["state"] == platforms.VERIFIED


def test_pi_is_listed_for_windows():
    assert facts("pi").systems == ("macos", "linux", "windows")


@pytest.mark.skipif(sys.platform != "win32" or "ATLAS_VM" not in os.environ, reason="only on the real Windows machine")
def test_real_trial():
    s = platforms.sandbox()
    assert s["state"] == platforms.VERIFIED, s
