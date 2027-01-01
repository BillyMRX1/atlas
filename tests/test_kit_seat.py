"""The seat of the check: what Windows itself says about the session (desktop_session, seat), and the --at-desktop door into windows/at_desktop.py."""
import importlib.util
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("atlas_kit_seat_verify", REPO / "manual" / "verify.py")
verify = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(verify)

BLOCKED_DETAIL = "no person sees this session; start the kit at the desktop, or with --at-desktop while you are logged in there"


@pytest.fixture(autouse=True)
def no_kit_started(monkeypatch):
    monkeypatch.delenv("ATLAS_KIT_STARTED", raising=False)


def test_seat_has_no_row_on_other_systems():
    assert verify.seat("linux", {"visible": True, "id": 1}) is None
    assert verify.seat("macos", {"visible": True, "id": 1}) is None


def test_seat_passes_when_a_person_sees_the_session():
    assert verify.seat("windows", {"visible": True, "id": 7}) == ("PASSED", "session 7, started by a person")


def test_seat_says_so_when_a_task_started_the_kit_over_a_connection(monkeypatch):
    monkeypatch.setenv("ATLAS_KIT_STARTED", "task")
    assert verify.seat("windows", {"visible": True, "id": 7}) == ("PASSED", "session 7, started by a task over a connection")


@pytest.mark.parametrize("session", [{"visible": False, "id": 7}, {"visible": True, "id": 0}, {"visible": False, "id": 0}, {}])
def test_seat_blocks_when_no_person_sees_the_session(session):
    assert verify.seat("windows", session) == ("BLOCKED", BLOCKED_DETAIL)


def test_seat_blocks_with_the_error_when_a_call_failed():
    assert verify.seat("windows", {"error": "ask whether a person sees this session"}) == ("BLOCKED", "ask whether a person sees this session")


class Outer:
    """Stands in for the outer() of windows/at_desktop.py: remembers the call and gives back a code."""

    def __init__(self, code):
        self.calls, self.code = [], code

    def __call__(self, kit, arguments):
        self.calls.append((kit, arguments))
        return self.code


def test_at_desktop_calls_outer_with_the_other_arguments_and_an_absolute_out(tmp_path, monkeypatch):
    outer, argv = Outer(4), ["verify.py", "--at-desktop", "--out", "rel", "--wheels", "w"]
    monkeypatch.setattr(verify, "WINDOWS", True)
    monkeypatch.setattr(verify, "HERE", tmp_path)
    monkeypatch.setattr("runpy.run_path", lambda path: {"outer": outer})
    monkeypatch.setattr(sys, "argv", argv)
    assert verify.main() == 4
    assert outer.calls == [(tmp_path, ["--out", str(Path("rel").resolve()), "--wheels", "w"])]


def test_at_desktop_makes_the_out_of_the_equals_form_absolute_and_keeps_the_order(tmp_path, monkeypatch):
    outer = Outer(0)
    monkeypatch.setattr(verify, "WINDOWS", True)
    monkeypatch.setattr(verify, "HERE", tmp_path)
    monkeypatch.setattr("runpy.run_path", lambda path: {"outer": outer})
    monkeypatch.setattr(sys, "argv", ["verify.py", "--wheels", "w", "--at-desktop", "--out=here"])
    assert verify.main() == 0
    assert outer.calls == [(tmp_path, ["--wheels", "w", "--out=" + str(Path("here").resolve())])]


def test_at_desktop_without_an_out_names_the_folder_of_the_caller(tmp_path, monkeypatch):
    outer = Outer(1)
    monkeypatch.setattr(verify, "WINDOWS", True)
    monkeypatch.setattr(verify, "HERE", tmp_path)
    monkeypatch.setattr("runpy.run_path", lambda path: {"outer": outer})
    monkeypatch.setattr(sys, "argv", ["verify.py", "--at-desktop", "--keep", "--with-pi"])
    assert verify.main() == 1
    assert outer.calls == [(tmp_path, ["--keep", "--with-pi", "--out", str(Path.cwd())])]


def test_at_desktop_on_another_system_says_so_and_returns_3(capsys, monkeypatch):
    monkeypatch.setattr(verify, "WINDOWS", False)
    monkeypatch.setattr(sys, "argv", ["verify.py", "--at-desktop", "--out", "x"])
    assert verify.main() == 3
    assert "Windows" in capsys.readouterr().out
