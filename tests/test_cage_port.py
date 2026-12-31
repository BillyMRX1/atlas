"""The model port of the Windows launcher: what can be tried on every system. The pipe itself is tried on Windows, in tests/test_cage.py."""
import multiprocessing
import socket
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from atlas_core import cage

SID = "S-1-15-2-1-2-3"


def ends():
    """A socket pair and a message pipe; on Windows the real named pipe, elsewhere one with the same methods."""
    a, b = socket.socketpair()
    p, q = multiprocessing.Pipe()
    return a, b, p, q


def test_both_directions_end_apart():
    """A client says that it has sent everything and still gets its whole answer: this is how HTTP/1.0 and many tools talk."""
    client, inner, p, q = ends()
    outer, server = socket.socketpair()
    for x, y in ((p, inner), (q, outer)):
        threading.Thread(target=cage._relay, args=(x, y), daemon=True).start()

    def serve():
        got = b""
        while chunk := server.recv(65536):
            got += chunk
        time.sleep(0.2)
        server.sendall(b"answer to %d bytes" % len(got) + b"." * 300000)
        server.close()
    threading.Thread(target=serve, daemon=True).start()
    client.settimeout(10)
    client.sendall(b"x" * 200000)
    client.shutdown(socket.SHUT_WR)
    got = b""
    while chunk := client.recv(65536):
        got += chunk
    assert got == b"answer to 200000 bytes" + b"." * 300000


def test_a_side_that_breaks_off_ends_the_other():
    client, inner, p, q = ends()
    t = threading.Thread(target=cage._relay, args=(p, inner), daemon=True)
    t.start()
    q.close()
    client.settimeout(5)
    assert client.recv(10) == b""
    client.close()
    t.join(5)
    assert not t.is_alive()


@pytest.fixture
def world(tmp_path, monkeypatch):
    (tmp_path / "tools/python").mkdir(parents=True)
    (tmp_path / "tools/python/python.exe").write_bytes(b"")
    w = SimpleNamespace(made=[], sddl=[], waited=[], closed=[], home=tmp_path / "tools", spec={"model_port": 18080, "inside_port": 18081, "read": [str(tmp_path / "tools")]}, fail=False, stop=threading.Event())

    class Win:
        def __init__(self, *names):
            self.names = names

        def __getattr__(self, name):
            if name not in self.names:
                raise AttributeError(name)         # each function has one home, as on Windows

            def call(*a):
                if name == "CreateNamedPipeW":
                    if w.fail:
                        return 2 ** 64 - 1
                    w.made.append(a)
                    return 700 + len(w.made)
                if name.startswith("ConvertString"):
                    w.sddl.append(a[0])
                if name == "CloseHandle":
                    w.closed.append(a[0])
                return 1
            return call
    k32, adv = Win("CreateNamedPipeW", "CloseHandle", "LocalFree"), Win("ConvertStringSecurityDescriptorToSecurityDescriptorW")
    w.api = SimpleNamespace(kernel32=k32, userenv=Win(), advapi32=adv)
    monkeypatch.setattr(cage, "_api", lambda: w.api)
    import ctypes
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 5, raising=False)

    class Overlapped:             # as _winapi gives it: event is a number and has no wait()
        event = 4711

        def GetOverlappedResult(self, wait):
            return 0, 0

    def wait(handles, all_, ms):
        w.waited.append(list(handles))
        w.stop.wait(20)           # nobody connects
        raise OSError("ended")
    monkeypatch.setitem(sys.modules, "_winapi", SimpleNamespace(ConnectNamedPipe=lambda h, overlapped: Overlapped(), WaitForMultipleObjects=wait, INFINITE=0xFFFFFFFF, CloseHandle=lambda h: w.closed.append(h),
                                                                ERROR_NO_DATA=232, ERROR_PIPE_CONNECTED=535))
    import multiprocessing.connection as c
    monkeypatch.setattr(c, "PipeConnection", lambda h: SimpleNamespace(), raising=False)
    yield w
    w.stop.set()


def test_the_pipe_is_there_before_the_command_and_for_this_container_only(world):
    with cage._port(world.spec, ["pi", "-p"], SID) as cmd:
        assert len(world.made) >= 1 and 701 not in world.closed          # the first pipe stays open: a client may come at once
        name = world.made[0][0]
        assert name.startswith("\\\\.\\pipe\\atlas-") and len(name) == len("\\\\.\\pipe\\atlas-") + 32
        assert cmd == [str(world.home / "python" / "python.exe"), "-I", str(world.home / "cage.py"), "--inner", "18081", name, "--", "pi", "-p"]
        assert (world.home / "cage.py").read_bytes() == open(cage.__file__, "rb").read()
        assert world.sddl == [f"D:P(A;;GA;;;OW)(A;;GRGW;;;{SID})S:(ML;;NW;;;LW)"] * len(world.sddl) and world.sddl
        assert world.made[0][3] == cage.MOST                             # as many instances as connections
        end = time.monotonic() + 5
        while not world.waited and time.monotonic() < end:
            time.sleep(0.01)
        assert world.waited == [[4711]] and len(world.made) == 1


def test_without_a_port_nothing_is_made(world):
    with cage._port({**world.spec, "model_port": None, "inside_port": None}, ["pi"], SID) as cmd:
        assert cmd == ["pi"] and not world.made and not (world.home / "cage.py").exists()


def test_no_pipe_or_no_python_is_a_refusal(world):
    world.fail = True
    with pytest.raises(cage.Refused):
        with cage._port(world.spec, ["pi"], SID):
            pytest.fail("started")
    world.fail = False
    (world.home / "python/python.exe").unlink()
    with pytest.raises(cage.Refused):
        with cage._port(world.spec, ["pi"], SID):
            pytest.fail("started")


def test_the_server_outlives_a_full_house_and_a_client_that_left(world, monkeypatch):
    """64 connections at once, or one that broke off, must not end the way to the model for the rest of the run."""
    import _winapi
    full, served, steps = [3], [], iter(["left", "error", "ok", "ok", "ok"])

    def instance(api, name, sa):
        if served and full[0]:
            full[0] -= 1                 # all instances are taken for a moment
            return None
        return 800 + len(served)

    class Ov:
        event = 1

        def __init__(self, step):
            self.step = step

        def GetOverlappedResult(self, wait):
            return 0, 233 if self.step == "error" else 0

    def connect(handle, overlapped):
        step = next(steps, None)
        if step is None:
            world.stop.wait(20)
            raise OSError("ended")
        if step == "left":
            raise OSError(232, "no data")
        return Ov(step)
    monkeypatch.setattr(cage, "_instance", instance)
    monkeypatch.setattr(cage, "_outer_serve", lambda conn, port: served.append(port))
    monkeypatch.setattr(_winapi, "ConnectNamedPipe", connect)
    monkeypatch.setattr(_winapi, "WaitForMultipleObjects", lambda *a: 0)
    threading.Thread(target=cage._pipe_server, args=(world.api, "n", 18080, 799, SID), daemon=True).start()
    end = time.monotonic() + 10
    while len(served) < 3 and time.monotonic() < end:
        time.sleep(0.01)
    assert served == [18080] * 3 and full == [0]
