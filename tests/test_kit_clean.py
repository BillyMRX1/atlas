"""The clean end of the kit: finish() with a fake own.py — the new row, the evidence name, and the way out on an unexpected error."""
import importlib.util
import os
import re
import shutil
import signal
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("atlas_kit_clean_verify", REPO / "manual" / "verify.py")
verify = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(verify)

NAME = re.compile(r"atlas-evidence-[a-z]+-\d{8}-\d{6}-[0-9a-f]{6}\.zip")


class FakeOwn:
    """Stands in for own.py: no real process, no real folder, no real profile."""

    def __init__(self, processes=(), profiles=(), discard_ok=True):
        self.processes, self.profiles_found, self.discard_ok = list(processes), set(profiles), discard_ok
        self.ended, self.discarded, self.envs = [], [], []

    def own_processes(self, base, listing=None):
        return list(self.processes)

    def runs_from(self, base, text):
        return text.startswith("atlas-check")

    def profiles(self):
        return set(self.profiles_found)

    def discard(self, base):
        self.discarded.append(base)
        return self.discard_ok

    def private_env(self, env, base):
        self.envs.append((dict(env), base))
        (base / "t").mkdir(parents=True, exist_ok=True)
        return dict(env)


def kit(tmp_path, monkeypatch) -> None:
    """A stand-in kit folder with the pieces finish() reads."""
    here = tmp_path / "kit"
    (here / "src" / "dev").mkdir(parents=True, exist_ok=True)
    shutil.copy(REPO / "dev" / "evidence.py", here / "src" / "dev" / "evidence.py")
    (here / "dist").mkdir(exist_ok=True)
    (here / "dist" / "atlas_core-9.9.9-py3-none-any.whl").write_bytes(b"wheel")
    monkeypatch.setattr(verify, "HERE", here)


def run_finish(tmp_path, monkeypatch, fake, keep=False, base_files=None):
    kit(tmp_path, monkeypatch)
    base = tmp_path / "base"
    base.mkdir(exist_ok=True)
    for name, text in (base_files or {}).items():
        (base / name).write_text(text, encoding="utf-8")
    monkeypatch.setattr(verify, "own", fake)
    killed = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: killed.append((pid, sig)))
    verify.rows.clear()
    verify.logs.clear()
    code = verify.finish(type("Args", (), {"out": tmp_path / "out", "keep": keep})(), base, {}, profiles_before=set())
    return code, killed


def clean_row():
    return next(r for r in verify.rows if r["check"] == "the check left nothing behind")


def test_nothing_left_says_so(tmp_path, monkeypatch):
    code, killed = run_finish(tmp_path, monkeypatch, FakeOwn())
    row = clean_row()
    assert row["state"] == "PASSED" and row["core"] and row["detail"] == ""
    assert code == 0 and killed == []


def test_a_process_that_had_to_be_ended_is_named(tmp_path, monkeypatch):
    code, killed = run_finish(tmp_path, monkeypatch, FakeOwn(processes=[(4321, "atlas-check x")]))
    assert killed == [(4321, signal.SIGTERM)]
    row = clean_row()
    assert row["state"] == "FAILED" and "4321" in row["detail"]
    assert code == 1


def test_a_new_profile_is_named_and_not_deleted(tmp_path, monkeypatch):
    moniker = "atlas.verify." + "ab" * 16
    code, _ = run_finish(tmp_path, monkeypatch, FakeOwn(profiles=[moniker]))
    row = clean_row()
    assert row["state"] == "FAILED" and moniker in row["detail"]
    assert code == 1


def test_the_folder_that_stayed_is_said(tmp_path, monkeypatch, capsys):
    code, _ = run_finish(tmp_path, monkeypatch, FakeOwn(discard_ok=False))
    base = tmp_path / "base"
    row = clean_row()
    assert row["state"] == "FAILED" and str(base) in row["detail"]
    assert f"left behind: {base}" in capsys.readouterr().out
    assert code == 1


def test_keep_says_it_was_kept(tmp_path, monkeypatch):
    fake = FakeOwn(processes=[(99, "atlas-check x")])
    code, killed = run_finish(tmp_path, monkeypatch, fake, keep=True)
    row = clean_row()
    assert row["state"] == "PASSED" and row["detail"] == "kept on request: the folder"
    assert fake.discarded == [] and killed == [(99, signal.SIGTERM)]
    assert code == 0


def test_the_evidence_name_is_new_each_time(tmp_path, monkeypatch):
    for _ in range(3):
        run_finish(tmp_path, monkeypatch, FakeOwn())
    names = sorted(p.name for p in (tmp_path / "out").glob("*.zip"))
    assert len(names) == 3 and len(set(names)) == 3 and all(NAME.fullmatch(n) for n in names)


def test_an_existing_evidence_file_is_not_overwritten(tmp_path, monkeypatch):
    kit(tmp_path, monkeypatch)
    monkeypatch.setattr(verify, "own", FakeOwn())
    monkeypatch.setattr(verify.secrets, "token_hex", lambda n: "000000")
    monkeypatch.setattr(verify.time, "strftime", lambda fmt: "19700101-000000")
    base = tmp_path / "base"
    base.mkdir()
    verify.rows.clear(), verify.logs.clear()
    verify.finish(type("Args", (), {"out": tmp_path / "out", "keep": False})(), base, {})
    (made,) = list((tmp_path / "out").glob("*.zip"))
    assert NAME.fullmatch(made.name)
    made.write_bytes(b"not an archive")
    verify.rows.clear(), verify.logs.clear()
    with pytest.raises(FileExistsError):
        verify.finish(type("Args", (), {"out": tmp_path / "out", "keep": False})(), base, {})
    assert made.read_bytes() == b"not an archive"


def test_an_unexpected_error_removes_base_and_goes_on(tmp_path, monkeypatch):
    kit(tmp_path, monkeypatch)
    made = tmp_path / "made"
    made.mkdir()
    fake = FakeOwn()
    monkeypatch.setattr(verify, "own", fake)
    monkeypatch.setattr(verify.tempfile, "mkdtemp", lambda prefix="", **kw: str(made))
    monkeypatch.setattr(sys, "argv", ["verify.py"])

    def boom(*args, **kw):
        raise RuntimeError("boom")

    monkeypatch.setattr(verify, "seat", boom)
    with pytest.raises(RuntimeError):
        verify.main()
    assert fake.discarded == [made.resolve()]
    assert fake.envs and fake.envs[0][1] == made.resolve()


def test_a_command_gives_its_code_and_both_outputs(tmp_path):
    env = dict(os.environ)
    say = "import sys; print('out'); print('err', file=sys.stderr); sys.exit(%d)"
    assert verify.command([sys.executable, "-c", say % 0], env, tmp_path, 60) == (0, "out\nerr\n")
    assert verify.command([sys.executable, "-c", say % 3], env, tmp_path, 60)[0] == 3
    assert verify.command([tmp_path / "no-such-program"], env, tmp_path, 60)[0] == -1


def test_a_command_at_its_limit_ends_with_its_children_and_keeps_what_it_said(tmp_path):
    beat = tmp_path / "beat"
    child = f"import time\nwhile True: open({str(beat)!r}, 'a').write('x'); time.sleep(0.05)"
    code = f"import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', {child!r}]); print('begun', flush=True); time.sleep(60)"
    got, text = verify.command([sys.executable, "-c", code], dict(os.environ), tmp_path, 4)
    assert got == -1 and text.startswith("begun") and "limit of 4 s" in text
    size = beat.stat().st_size
    time.sleep(0.5)
    assert size and beat.stat().st_size == size


def test_a_process_that_only_names_the_folder_is_told_and_not_ended(tmp_path, monkeypatch):
    fake = FakeOwn(processes=[(4321, "tail -f the-folder/log.txt")])
    code, killed = run_finish(tmp_path, monkeypatch, fake)
    assert code == 1 and not killed and "not ended: 4321" in next(r["detail"] for r in verify.rows if r["check"] == "the check left nothing behind")
