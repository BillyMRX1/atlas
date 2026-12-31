"""What an independent review of the Linux sandbox found, one test for each finding."""
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from atlas_core import bubble, relay, staging
from atlas_core.owned import SandboxUnavailable
from test_bubble import REAL, after, fence, w  # noqa: F401
from test_staging import UNIX, make, p  # noqa: F401


def places(c):
    return [v[1] for o in ("--bind", "--ro-bind") for _, v in after(c, o)] + [v[0] for _, v in after(c, "--tmpfs")]


def test_the_folder_of_the_relay_is_not_writable_inside(w):
    c = bubble.command(fence(w, model_port=5000), ["true"])
    i = c.index("/run/atlas")
    assert c[i - 2] == "--ro-bind" and c.count("/run/atlas") == 1


@REAL
def test_real_the_relay_still_works_and_its_folder_is_closed(w):
    s = socket.create_server(("127.0.0.1", 0))

    def serve():
        while True:
            c, _ = s.accept()
            c.sendall(b"model")
            c.close()
    threading.Thread(target=serve, daemon=True).start()
    port = s.getsockname()[1]
    code = f"""
import os, socket
print(socket.create_connection(("127.0.0.1", {port}), 5).recv(9).decode())
for f in (lambda: open("/run/atlas/x", "w"), lambda: os.unlink("/run/atlas/model.sock")):
    try: f(); print("open")
    except OSError: print("closed")
"""
    r = subprocess.run(bubble.command(fence(w, model_port=port), ["/usr/bin/python3", "-c", code]), capture_output=True, text=True, timeout=60)
    assert r.stdout.split() == ["model", "closed", "closed"], r.stderr


def test_closed_wins_over_everything_inside_it(w):
    pr = w / "project"
    c = bubble.command(fence(w, cwd=w / "job", read=(pr / "sub",), write=(w / "job", pr / "ro"), read_only=(pr / "sub",), closed=(pr,)), ["true"])
    assert not [x for x in places(c) if x.startswith(str(pr) + "/")], c
    with pytest.raises(SandboxUnavailable):
        bubble.command(fence(w, closed=(Path("/"),)), ["true"])


def test_read_only_never_shows_something_new(w):
    c = bubble.command(fence(w, read_only=(w / "other",)), ["true"])
    assert str(w / "other") not in c
    copy = w / "copy"
    copy.mkdir()
    pr = w / "project"          # the copy does not hold `ro`: the real one must not appear in its place
    c = bubble.command(fence(w, read=(), shown_as={pr: copy}, writable_views=frozenset({pr}), read_only=(pr / "ro",)), ["true"])
    assert str(pr / "ro") not in c
    (copy / "ro").mkdir()
    c = bubble.command(fence(w, read=(), shown_as={pr: copy}, writable_views=frozenset({pr}), read_only=(pr / "ro",)), ["true"])
    i = c.index(str(pr / "ro"))
    assert c[i - 2:i] == ["--ro-bind", str(copy / "ro")]


def test_the_views_come_after_the_interpreter(w):
    """A closed folder stays closed even if the interpreter lies in it: the run fails, and nothing is opened."""
    c = bubble.command(fence(w, closed=(w / "project/closed",), programs=()), ["true"])
    first = min(i for i, x in enumerate(c) if x == str(w / "project"))
    inside = c.index("--chdir")
    assert bubble._ONLYRUN in c[:first] and bubble._ONLYRUN not in c[first:inside]


def test_the_relay_limits_connections():
    opened, lock = [], threading.Lock()
    listener = socket.create_server(("127.0.0.1", 0), backlog=300)

    def open_other():
        a, b = socket.socketpair()
        with lock:
            opened.append(b)
        return a
    threading.Thread(target=relay.accept_forever, args=(listener, open_other), daemon=True).start()
    clients = [socket.create_connection(listener.getsockname()) for _ in range(100)]          # macOS lets 128 wait
    time.sleep(1.5)
    assert len(opened) == relay.MOST == 64
    for c in clients[:64]:
        c.close()
    for b in list(opened)[:64]:
        b.close()
    time.sleep(1.5)
    assert len(opened) > 64          # places that became free are used again
    listener.close()


def test_a_folder_where_a_file_was_is_a_conflict(p):
    copy, manifest, _ = make(p)
    (copy / "a.txt").unlink()
    (p / "a.txt").unlink()
    (p / "a.txt").mkdir()
    (p / "a.txt/mine").write_text("m")
    r = staging.apply(manifest)
    assert r["conflicts"] == ["a.txt"] and (p / "a.txt/mine").read_text() == "m"


@UNIX
def test_the_copy_never_follows_a_link_that_appears_late(p, tmp_path, monkeypatch):
    (tmp_path / "outside").write_text("SECRET")
    real, done = os.open, []

    def swap(path, flags, *a, **k):
        if str(path).endswith("sub/b.txt") and not done:
            done.append(1)
            os.unlink(p / "sub/b.txt")
            os.symlink(tmp_path / "outside", p / "sub/b.txt")
        return real(path, flags, *a, **k)
    monkeypatch.setattr(staging.os, "open", swap)
    with pytest.raises((OSError, SandboxUnavailable)):
        make(p)
    assert done and not any(f.is_file() and "SECRET" in f.read_text() for f in (tmp_path / "copy").rglob("*"))


@UNIX
def test_the_copy_reads_what_it_opened(p, tmp_path, monkeypatch):
    """The same, one step later: the link appears after the file was opened."""
    (tmp_path / "outside").write_text("SECRET")
    real, done = os.open, []

    def swap(path, flags, *a, **k):
        fd = real(path, flags, *a, **k)
        if str(path) == str(p / "sub/b.txt"):
            done.append(1)
            os.unlink(p / "sub/b.txt")
            os.symlink(tmp_path / "outside", p / "sub/b.txt")
        return fd
    monkeypatch.setattr(staging.os, "open", swap)
    copy, _, _ = make(p)
    assert done and (copy / "sub/b.txt").read_text() == "b"


@UNIX
def test_windows_gets_no_links_back(p, monkeypatch):
    monkeypatch.setattr(staging.platforms, "NAME", "windows")
    copy, manifest, _ = make(p)
    os.symlink("b.txt", copy / "sub/link")
    r = staging.apply(manifest)
    assert [x["path"] for x in r["refused"]] == ["sub/link"] and not os.path.lexists(p / "sub/link") and sys.platform
