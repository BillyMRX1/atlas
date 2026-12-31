"""Atlas says that Linux can hold a worker only after it tried it on this very computer."""
import subprocess
import sys

import pytest

from atlas_core import platforms


@pytest.fixture
def linux(monkeypatch):
    monkeypatch.setattr(platforms, "NAME", "linux")
    monkeypatch.setattr(platforms, "WINDOWS", False)
    monkeypatch.setattr(platforms.shutil, "which", lambda n, **k: "/usr/bin/bwrap" if n == "bwrap" else None)
    platforms.bubblewrap_trial.cache_clear()
    yield monkeypatch
    platforms.bubblewrap_trial.cache_clear()


def answers(monkeypatch, version="bubblewrap 0.11.1", code=0, out="", err=""):
    asked = []

    def run(argv, **kw):
        asked.append(argv)
        assert kw.get("timeout") and not kw.get("shell")
        if argv[1:] == ["--version"]:
            return subprocess.CompletedProcess(argv, 0, version + "\n", "")
        return subprocess.CompletedProcess(argv, code, out, err)
    monkeypatch.setattr(platforms.subprocess, "run", run)
    return asked


def test_not_installed(linux):
    linux.setattr(platforms.shutil, "which", lambda n, **k: None)
    s = platforms.sandbox()
    assert s["state"] == platforms.UNAVAILABLE and "bubblewrap" in s["detail"] and platforms.sandbox_refusal()


def test_works(linux):
    asked = answers(linux, out="closed\n")
    s = platforms.sandbox()
    assert s["state"] == platforms.VERIFIED and s["mechanism"] == "bubblewrap" and "0.11.1" in s["detail"] and platforms.sandbox_refusal() is None
    trial = asked[1]
    assert trial[0] == "/usr/bin/bwrap" and "--unshare-net" in trial and "--unshare-pid" in trial and "--unshare-user" in trial and "--disable-userns" in trial
    assert not [i for i, x in enumerate(trial) if x in ("--bind", "--ro-bind") and trial[i + 1] in ("/", "/home")]
    platforms.sandbox()
    assert len(asked) == 2          # tried once in the life of a program


@pytest.mark.parametrize("out", ["", "open\n", "closed", "closed\nopen\n", "open closed\n"])
def test_a_control_that_fails_is_never_called_verified(linux, out):
    answers(linux, out=out)
    s = platforms.sandbox()
    assert s["state"] == platforms.UNVERIFIED and platforms.sandbox_refusal()


@pytest.mark.parametrize("err", ["bwrap: setting up uid map: Permission denied", "bwrap: No permissions to create new namespace, likely because the kernel does not allow non-privileged user namespaces.",
                                 "bwrap: Creating new namespace failed: Operation not permitted", "bwrap: loopback: Failed RTM_NEWADDR: Operation not permitted"])
def test_a_system_that_forbids_namespaces_is_named(linux, err):
    answers(linux, code=1, err=err)
    s = platforms.sandbox()
    assert s["state"] == platforms.MISCONFIGURED and "namespace" in s["detail"] and "docs/linux.md" in s["detail"] and platforms.sandbox_refusal()
    assert "sysctl" not in s["detail"] and "sudo" not in s["detail"]          # Atlas never suggests to switch a protection off


@pytest.mark.parametrize("version", ["bubblewrap 0.6.1", "bubblewrap 0.7.0", "something", ""])
def test_too_old_or_unknown_versions_are_refused(linux, version):
    asked = answers(linux, version=version, out="closed\n")
    s = platforms.sandbox()
    assert s["state"] == platforms.UNAVAILABLE and "0.8" in s["detail"] and len(asked) == 1


@pytest.mark.parametrize("version", ["bubblewrap 0.8.0", "bubblewrap 0.10.0", "bubblewrap 1.0"])
def test_versions_are_compared_as_numbers(linux, version):
    answers(linux, version=version, out="closed\n")
    assert platforms.sandbox()["state"] == platforms.VERIFIED


@pytest.mark.parametrize("fault", [OSError("x"), subprocess.TimeoutExpired("bwrap", 1)])
def test_a_trial_that_breaks_is_a_refusal(linux, fault):
    def run(argv, **kw):
        raise fault
    linux.setattr(platforms.subprocess, "run", run)
    s = platforms.sandbox()
    assert s["state"] != platforms.VERIFIED and platforms.sandbox_refusal()


@pytest.mark.parametrize("name", ["windows", "other"])
def test_other_systems_stay_refused(linux, name):
    linux.setattr(platforms, "NAME", name)
    assert platforms.sandbox()["state"] == platforms.UNSUPPORTED and platforms.sandbox_refusal()


@pytest.mark.skipif("ATLAS_VM" not in __import__("os").environ, reason="only in the real Linux machine")
def test_real():
    assert sys.platform == "linux"
    s = platforms.sandbox()
    assert s["state"] == platforms.VERIFIED, s
