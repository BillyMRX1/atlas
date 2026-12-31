"""One TCP server of this computer, reached through one socket file, by one program that has no network."""
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time

USAGE = "usage: relay.py outer PORT -- CMD...   or   relay.py inner PORT SOCKET -- CMD..."

proc = None
pending = []
MOST = 64


def on_signal(signum, frame):
    pending.append(signum)


def pump(a, b):
    try:
        while True:
            data = a.recv(65536)
            if not data:
                break
            b.sendall(data)
    except OSError:
        pass
    try:
        b.shutdown(socket.SHUT_WR)
    except OSError:
        pass


def serve(conn, open_other):
    try:
        other = open_other()
    except OSError:
        conn.close()
        return
    threads = [threading.Thread(target=pump, args=(x, y), daemon=True)
               for x, y in ((conn, other), (other, conn))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    conn.close()
    other.close()


def accept_forever(listener, open_other):
    sem = threading.BoundedSemaphore(MOST)
    while True:
        sem.acquire()                     # at most MOST connections at a time; more wait here
        try:
            conn, _ = listener.accept()
        except OSError:
            sem.release()
            return
        def run(conn=conn):
            try:
                serve(conn, open_other)
            finally:
                sem.release()             # given back when serve has ended, in every case
        threading.Thread(target=run, daemon=True).start()


def tcp_open(port):
    def open_one():
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.connect(("127.0.0.1", port))
        return s
    return open_one


def unix_open(path):
    def open_one():
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.connect(path)
        return s
    return open_one


def usage():
    sys.stderr.write(USAGE + "\n")
    raise SystemExit(2)


def main():
    global proc

    argv = sys.argv[1:]
    if not argv or argv[0] not in ("outer", "inner"):
        usage()
    mode = argv[0]
    try:
        port = int(argv[1])
    except (IndexError, ValueError):
        usage()
    sock_path = None
    if mode == "outer":
        rest = argv[2:]
    else:
        try:
            sock_path = argv[2]
        except IndexError:
            usage()
        rest = argv[3:]
    if len(rest) < 2 or rest[0] != "--":
        usage()
    cmd = rest[1:]

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    folder = None
    try:
        if mode == "outer":
            folder = tempfile.mkdtemp(prefix="atlas-relay-", dir="/tmp")
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            listener.bind(os.path.join(folder, "model.sock"))
            open_other = tcp_open(port)
            cmd = [a.replace("{relay}", folder) for a in cmd]
        else:
            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            listener.bind(("127.0.0.1", port))
            open_other = unix_open(sock_path)
        listener.listen(128)
    except OSError as e:
        sys.stderr.write("relay: cannot listen: %s\n" % e)
        if folder is not None:
            shutil.rmtree(folder, ignore_errors=True)
        raise SystemExit(126)
    threading.Thread(target=accept_forever, args=(listener, open_other), daemon=True).start()

    def cleanup():
        if folder is not None:
            shutil.rmtree(folder, ignore_errors=True)

    if pending:
        cleanup()
        raise SystemExit(128 + pending[0])

    try:
        proc = subprocess.Popen(cmd)
    except OSError as e:
        sys.stderr.write("relay: cannot start %s: %s\n" % (cmd[0], e))
        cleanup()
        raise SystemExit(127)

    sent = False
    since = None
    while True:
        if pending and not sent:
            try:
                proc.send_signal(pending[0])
            except OSError:
                pass
            sent = True
            since = time.monotonic()
        try:
            code = proc.wait(timeout=0.2)
            break
        except subprocess.TimeoutExpired:
            if since is not None and time.monotonic() - since >= 5:
                try:
                    proc.kill()
                except OSError:
                    pass
                proc.wait()
                break

    cleanup()
    if pending:
        raise SystemExit(128 + pending[0])
    raise SystemExit(code if code >= 0 else 128 - code)


if __name__ == "__main__":
    main()
