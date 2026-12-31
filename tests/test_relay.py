"""The relay: a program that has no network reaches exactly one server of this computer, through a socket file."""
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

RELAY = Path(__file__).resolve().parents[1] / "core" / "atlas_core" / "relay.py"
pytestmark = pytest.mark.skipif(not hasattr(socket, "AF_UNIX") or sys.platform == "win32", reason="Unix sockets")
RUN = [sys.executable, "-I", "-S", str(RELAY)]


def server(handle):
    s = socket.create_server(("127.0.0.1", 0))

    def loop():
        while True:
            try:
                c, _ = s.accept()
            except OSError:
                return
            threading.Thread(target=handle, args=(c,), daemon=True).start()
    threading.Thread(target=loop, daemon=True).start()
    return s, s.getsockname()[1]


def free_port():
    with socket.create_server(("127.0.0.1", 0)) as s:
        return s.getsockname()[1]


def chain(real, inside, code, **kw):
    """outer relay -> inner relay -> python code that talks to 127.0.0.1:inside"""
    return subprocess.run([*RUN, "outer", str(real), "--", *RUN, "inner", str(inside), "{relay}/model.sock", "--", sys.executable, "-c", code],
                          capture_output=True, text=True, timeout=60, **kw)


def test_a_request_and_its_answer_pass_unchanged():
    def echo(c):
        data = b""
        while chunk := c.recv(65536):           # until the other side says that it has sent everything
            data += chunk
        c.sendall(data[::-1])
        c.close()
    s, real = server(echo)
    port = free_port()
    r = chain(real, port, f"""
import os, socket
data = os.urandom(3_000_000)
c = socket.create_connection(("127.0.0.1", {port})); c.sendall(data); c.shutdown(socket.SHUT_WR)
got = b""
while x := c.recv(65536): got += x
assert got == data[::-1], len(got)
print("same")""")
    assert r.stdout == "same\n", r.stderr


def test_an_answer_arrives_piece_by_piece():
    def stream(c):
        c.recv(100)
        for n in range(3):
            c.sendall(b"%d" % n)
            time.sleep(0.6)
        c.close()
    s, real = server(stream)
    port = free_port()
    r = chain(real, port, f"""
import socket, time
c = socket.create_connection(("127.0.0.1", {port})); c.sendall(b"go"); t = time.monotonic()
assert c.recv(100) == b"0"; assert time.monotonic() - t < 0.55, time.monotonic() - t
assert c.recv(100) == b"1"; print("streamed")""")
    assert r.stdout == "streamed\n", r.stderr


def test_many_connections_at_once():
    def slow(c):
        d = c.recv(100)
        time.sleep(0.5)
        c.sendall(d)
        c.close()
    s, real = server(slow)
    port = free_port()
    r = chain(real, port, f"""
import socket, threading, time
ok = []
def one(n):
    c = socket.create_connection(("127.0.0.1", {port})); c.sendall(b"%d" % n); ok.append(c.recv(100) == b"%d" % n)
t = time.monotonic(); ts = [threading.Thread(target=one, args=(n,)) for n in range(20)]
[x.start() for x in ts]; [x.join() for x in ts]
assert ok == [True] * 20 and time.monotonic() - t < 4; print("all")""")
    assert r.stdout == "all\n", r.stderr


def test_a_server_that_is_down_closes_the_connection():
    port = free_port()
    r = chain(free_port(), port, f"""
import socket
c = socket.create_connection(("127.0.0.1", {port})); c.settimeout(5)
try: assert c.recv(10) == b""
except ConnectionResetError: pass
print("closed")""")
    assert r.stdout == "closed\n", r.stderr


def test_the_programs_exit_code_input_and_output_are_its_own():
    r = chain(free_port(), free_port(), "import sys; print(sys.stdin.read()); print('e', file=sys.stderr); sys.exit(7)", input="hello")
    assert (r.returncode, r.stdout, r.stderr) == (7, "hello\n", "e\n")
    r = chain(free_port(), free_port(), "import os; os.kill(os.getpid(), 9)")
    assert r.returncode == 128 + 9


def test_a_program_that_does_not_exist():
    r = subprocess.run([*RUN, "outer", str(free_port()), "--", "/no/such/program"], capture_output=True, text=True, timeout=30)
    assert r.returncode == 127 and "/no/such/program" in r.stderr and "Traceback" not in r.stderr


def test_the_socket_is_private_and_removed(tmp_path):
    out = tmp_path / "seen"
    code = "import os, sys; d = sys.argv[1]; print(d, oct(os.stat(d).st_mode & 0o777), sorted(os.listdir(d)))"
    r = subprocess.run([*RUN, "outer", str(free_port()), "--", sys.executable, "-c", code, "{relay}"], capture_output=True, text=True, timeout=30)
    folder, mode, names = r.stdout.split(" ", 2)
    assert mode == "0o700" and names.strip() == "['model.sock']" and not os.path.exists(folder), r.stderr
    assert len(folder) < 60          # socket paths may have about 100 characters


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
def test_a_signal_ends_the_program_and_cleans_up(sig):
    code = "import sys, time; print(sys.argv[1], flush=True); time.sleep(60)"
    p = subprocess.Popen([*RUN, "outer", str(free_port()), "--", sys.executable, "-c", code, "{relay}"], stdout=subprocess.PIPE, text=True)
    folder = p.stdout.readline().strip()
    p.send_signal(sig)
    assert p.wait(timeout=10) == 128 + sig and not os.path.exists(folder)


def test_a_program_that_ignores_the_signal_is_killed():
    code = "import signal, sys, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print(sys.argv[1], flush=True); time.sleep(60)"
    p = subprocess.Popen([*RUN, "outer", str(free_port()), "--", sys.executable, "-c", code, "{relay}"], stdout=subprocess.PIPE, text=True)
    folder = p.stdout.readline().strip()
    t = time.monotonic()
    p.send_signal(signal.SIGTERM)
    assert p.wait(timeout=15) == 128 + signal.SIGTERM and 4 < time.monotonic() - t < 9 and not os.path.exists(folder)


@pytest.mark.parametrize("wait", [0.0, 0.02, 0.05, 0.08, 0.12, 0.2])
def test_a_signal_at_any_moment_of_the_start_ends_it(wait):
    """Before Python has installed the handler the system ends the program itself; afterwards the relay does. It never goes on running."""
    p = subprocess.Popen([*RUN, "outer", str(free_port()), "--", "/bin/sleep", "60"])
    time.sleep(wait)
    p.send_signal(signal.SIGTERM)
    assert p.wait(timeout=15) in (-signal.SIGTERM, 128 + signal.SIGTERM)


def test_a_port_that_is_taken_is_an_error_and_not_a_traceback():
    with socket.create_server(("127.0.0.1", 0)) as s:
        r = subprocess.run([*RUN, "inner", str(s.getsockname()[1]), "/tmp/none.sock", "--", "/bin/sleep", "60"], capture_output=True, text=True, timeout=30)
    assert r.returncode == 126 and r.stderr.startswith("relay: ") and "Traceback" not in r.stderr


def test_only_two_addresses_exist_in_the_code():
    """It is the only hole in the sandbox: it may name this computer and nothing else."""
    text = RELAY.read_text()
    assert "127.0.0.1" in text and "0.0.0.0" not in text and "getaddrinfo" not in text and "::" not in text.replace("[::-1]", "")
    assert not [line for line in text.splitlines() if line.startswith(("from .", "from atlas_core", "import atlas_core"))]
