"""What differs between macOS, Linux and Windows, in one place. Standard library only.

Everything here does the same job on each system or says that it cannot. A missing protection is reported as a state
(`sandbox()`), and what needs it refuses to start: no system gets a weaker rule because its tools differ.
"""
from __future__ import annotations

import contextlib
import errno
import functools
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Iterator

try:
    import fcntl
except ImportError:             # Windows
    fcntl = None

NAMES = {"darwin": "macos", "linux": "linux", "win32": "windows"}
NAME = NAMES.get(sys.platform, "other")
WINDOWS = NAME == "windows"

# How sure Atlas is that a protection works here. Only the first state lets a worker start.
VERIFIED, UNVERIFIED, UNAVAILABLE, UNSUPPORTED, MISCONFIGURED = (
    "supported_verified", "supported_unverified", "unavailable", "unsupported", "misconfigured")
SANDBOX_EXEC = "/usr/bin/sandbox-exec"


# ------------------------------------------------------------------ locks

# Windows locks bytes, and other processes cannot read locked ones. This byte lies far behind the end of any file Atlas locks.
_LOCK_AT = 0x7FFF_FFFF


def _overlapped():
    import ctypes
    from ctypes import wintypes

    class Overlapped(ctypes.Structure):
        _fields_ = [("Internal", ctypes.c_void_p), ("InternalHigh", ctypes.c_void_p),
                    ("Offset", wintypes.DWORD), ("OffsetHigh", wintypes.DWORD), ("hEvent", wintypes.HANDLE)]
    return Overlapped(Offset=_LOCK_AT)


def _windows_lock(fd: int, *, take: bool, shared: bool = False, blocking: bool = True) -> None:
    import ctypes
    import msvcrt
    from ctypes import wintypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    handle, at = wintypes.HANDLE(msvcrt.get_osfhandle(fd)), _overlapped()
    if take:
        flags = (0 if shared else 2) | (0 if blocking else 1)      # LOCKFILE_EXCLUSIVE_LOCK, LOCKFILE_FAIL_IMMEDIATELY
        ok = k.LockFileEx(handle, flags, 0, 1, 0, ctypes.byref(at))
    else:
        ok = k.UnlockFileEx(handle, 0, 1, 0, ctypes.byref(at))
    if not ok:
        code = ctypes.get_last_error()
        if take and code in (33, 997):                             # ERROR_LOCK_VIOLATION, ERROR_IO_PENDING
            raise BlockingIOError(errno.EAGAIN, "the file is locked by another process")
        if take or code != 158:                                    # ERROR_NOT_LOCKED: nothing to release
            raise OSError(errno.EIO, f"file lock failed (Windows error {code})")


def lock(file, *, shared: bool = False, blocking: bool = True) -> None:
    """An advisory lock on an open file, freed by the system when its holder ends. BlockingIOError if it is taken.

    On macOS and Linux a child that inherits the descriptor shares the lock. On Windows it does not."""
    fd = file if isinstance(file, int) else file.fileno()
    if fcntl is not None:
        fcntl.flock(fd, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | (0 if blocking else fcntl.LOCK_NB))
    else:
        _windows_lock(fd, take=True, shared=shared, blocking=blocking)


def unlock(file) -> None:
    fd = file if isinstance(file, int) else file.fileno()
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_UN)
    else:
        _windows_lock(fd, take=False)


@contextlib.contextmanager
def locked(file, *, blocking: bool = True) -> Iterator[None]:
    lock(file, blocking=blocking)
    try:
        yield
    finally:
        unlock(file)


# ------------------------------------------------------------------ files

def is_link(p: str | os.PathLike) -> bool:
    """A symlink, or a Windows junction: both lead somewhere else."""
    return os.path.islink(p) or os.path.isjunction(p)


def read_link(p: str | os.PathLike) -> str:
    """Where a link leads. Windows answers for junctions with a \\\\?\\ prefix that nobody wrote."""
    to = os.readlink(p)
    return to[4:] if WINDOWS and to.startswith("\\\\?\\") and to[5:6] == ":" else to


def make_link(at: Path, target: str) -> None:
    """A link to a folder or file. On Windows folders get a junction: it needs neither administrator rights nor Developer Mode."""
    if WINDOWS and os.path.isabs(target) and os.path.isdir(target):      # a junction only knows full paths
        import _winapi
        _winapi.CreateJunction(target, os.fspath(at))
    else:
        os.symlink(target, at)


def replace(source: str | os.PathLike, target: str | os.PathLike, patience: float = 2.0) -> None:
    """os.replace. Windows refuses while another program has the target open, often a virus scanner for a moment: try again briefly."""
    until = time.monotonic() + (patience if WINDOWS else 0)
    while True:
        try:
            return os.replace(source, target)
        except PermissionError:
            if time.monotonic() >= until:
                raise
            time.sleep(0.05)


def read_text(path: str | os.PathLike, patience: float = 2.0) -> str:
    """The text of a file that another Atlas process may replace right now. Windows refuses to open it at that moment: try again briefly."""
    until = time.monotonic() + (patience if WINDOWS else 0)
    while True:
        try:
            return Path(path).read_text(encoding="utf-8")
        except PermissionError:
            if time.monotonic() >= until:
                raise
            time.sleep(0.05)


def quote(s: str) -> str:
    """One argument, as a person types it in this system's usual shell (PowerShell on Windows)."""
    if WINDOWS:
        return s if re.fullmatch(r"[\w:\\/.~+-]+", s) else "'" + s.replace("'", "''") + "'"
    return shlex.quote(s)


def open_nofollow(path: str | os.PathLike, flags: int, mode: int = 0o600) -> int:
    """os.open that refuses a link as the last part of the path (OSError, ELOOP). Not inherited by child processes."""
    if hasattr(os, "O_NOFOLLOW"):
        return os.open(path, flags | os.O_NOFOLLOW | os.O_CLOEXEC, mode)
    # Windows has no such flag. Look before opening, and compare what was opened with what the name means now.
    if is_link(path):
        raise OSError(errno.ELOOP, "is a link", os.fspath(path))
    fd = os.open(path, flags | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOINHERIT", 0), mode)
    try:
        a, b = os.fstat(fd), os.lstat(path)
        if is_link(path) or (a.st_dev, a.st_ino) != (b.st_dev, b.st_ino):
            raise OSError(errno.ELOOP, "was replaced by a link", os.fspath(path))
    except BaseException:
        os.close(fd)
        raise
    return fd


def make_private(path: str | os.PathLike) -> None:
    """Only the owner may read or write. Windows has no such mode bits: there the folder's own access list applies (see `private_home`)."""
    if not WINDOWS:
        os.chmod(path, 0o700 if stat.S_ISDIR(os.lstat(path).st_mode) else 0o600)


def private_home(root: Path) -> dict:
    """Whether other accounts are kept out of the Atlas home, and how."""
    if WINDOWS:
        profile = Path(os.environ.get("USERPROFILE") or Path.home())
        inside = os.path.normcase(os.path.abspath(root)).startswith(os.path.normcase(os.path.abspath(profile)) + os.sep)
        return ({"state": UNVERIFIED, "detail": "inside your user profile, which Windows closes to other standard users; Atlas does not check the access list"} if inside else
                {"state": MISCONFIGURED, "detail": f"outside your user profile ({profile}), so other accounts on this computer may be able to read it"})
    try:
        st = os.stat(root)
    except OSError:
        return {"state": UNAVAILABLE, "detail": "the folder cannot be read"}
    if st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) & 0o077:
        return {"state": MISCONFIGURED, "detail": f"other accounts can open it (mode {stat.S_IMODE(st.st_mode):o}); run: chmod 700 on it"}
    return {"state": VERIFIED, "detail": "only your account can open it"}


def is_network_path(p: str | os.PathLike) -> bool:
    r"""\\server\share, also as //server/share. (\\?\ and \\.\ are local devices, except \\?\UNC\.)"""
    s = os.fspath(p).replace("/", "\\")
    return s.startswith("\\\\") and (not s.startswith(("\\\\?\\", "\\\\.\\")) or s[4:8].upper() == "UNC\\")


def user_home() -> Path:
    """The account's folder, whatever the environment says where the system can tell."""
    if WINDOWS:
        return Path.home().resolve()
    import pwd
    return Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()


def user_id() -> int | None:
    """The numeric POSIX user id, or None on Windows."""
    return None if WINDOWS else os.getuid()


# ------------------------------------------------------------------ processes

def path_of(fd: int) -> str:
    """The path of an open file, asked from the system. `paths.opened_path` answers it for every system. Windows only."""
    import ctypes
    import msvcrt
    from ctypes import wintypes
    k = _kernel32()
    k.GetFinalPathNameByHandleW.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    text = ctypes.create_unicode_buffer(32768)
    n = k.GetFinalPathNameByHandleW(msvcrt.get_osfhandle(fd), text, len(text), 0)
    if not 0 < n < len(text):
        raise OSError(ctypes.get_last_error(), "the path of an open file could not be read")
    path = text.value
    return "\\\\" + path[8:] if path.startswith("\\\\?\\UNC\\") else path.removeprefix("\\\\?\\")


def _kernel32():
    import ctypes
    from ctypes import wintypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.restype, k.OpenProcess.argtypes = wintypes.HANDLE, [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    k.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    return k


def alive(pid: int) -> bool:
    """Whether a process with this number exists. Never `os.kill(pid, 0)` on Windows: there it sends Ctrl+C or ends the process."""
    if pid <= 0:
        return False
    if WINDOWS:
        import ctypes
        k = _kernel32()
        h = k.OpenProcess(0x00100000, False, pid)                  # SYNCHRONIZE
        if not h:
            return ctypes.get_last_error() == 5                    # ERROR_ACCESS_DENIED: it exists and is not ours
        try:
            return k.WaitForSingleObject(h, 0) == 0x102            # WAIT_TIMEOUT: still running
        finally:
            k.CloseHandle(h)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def started(pid: int) -> str | None:
    """When a process started, as text that stays the same while it lives: it tells a reused process number from the old one."""
    if pid <= 0:
        return None
    if WINDOWS:
        import ctypes
        from ctypes import wintypes
        k = _kernel32()
        h = k.OpenProcess(0x1000 | 0x00100000, False, pid)         # PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE
        if not h:
            return None
        try:
            if k.WaitForSingleObject(h, 0) == 0:                   # it has ended, though its number still answers
                return None
            times = [wintypes.FILETIME() for _ in range(4)]
            k.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
            if not k.GetProcessTimes(h, *map(ctypes.byref, times)):
                return None
            return str(times[0].dwHighDateTime << 32 | times[0].dwLowDateTime)
        finally:
            k.CloseHandle(h)
    if NAME == "linux":
        try:
            fields = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace").rpartition(")")[2].split()   # the name before it may hold anything
            return f"{Path('/proc/sys/kernel/random/boot_id').read_text(encoding='ascii').strip()}:{fields[19]}"
        except (OSError, IndexError):
            return None
    try:
        r = subprocess.run(["/bin/ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True, timeout=5, env={"LC_ALL": "C", "TZ": "UTC"})
    except (OSError, subprocess.SubprocessError):
        return None
    return " ".join(r.stdout.split()) or None


def end_process(pid: int) -> bool:
    """TerminateProcess by number; True when it was told to end. Windows only; elsewhere it refuses."""
    if not WINDOWS:
        raise NotImplementedError
    k = _kernel32()
    h = k.OpenProcess(0x0001, False, pid)                          # PROCESS_TERMINATE
    if not h:
        return False
    try:
        return bool(k.TerminateProcess(h, 1))
    finally:
        k.CloseHandle(h)


def passed(fds) -> dict:
    """The file descriptors a child inherits. On Windows a lock belongs to the process that took it, so nothing is passed."""
    return {} if WINDOWS else {"pass_fds": tuple(fds)}


def apart() -> dict:
    """How a child that leads its own group is started: no window, its own group."""
    return {"creationflags": 0x08000200} if WINDOWS else {"start_new_session": True}


# ------------------------------------------------------------------ what this computer can do

@functools.cache
def bubblewrap_trial() -> dict:
    """What bubblewrap does on this very computer, tried once per program. Only `supported_verified` means a worker may start.

    A real trial, because bubblewrap can be installed and still unable to work: many distributions forbid user
    namespaces for ordinary programs. The trial script closes three ways and says so in one word."""
    def answer(state, detail):
        return {"state": state, "mechanism": "bubblewrap", "detail": detail}

    bwrap = shutil.which("bwrap")
    if bwrap is None:
        return answer(UNAVAILABLE, "bubblewrap is not installed (package bubblewrap)")
    try:
        v = subprocess.run([bwrap, "--version"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return answer(UNAVAILABLE, "bubblewrap could not be tried")
    m = re.search(r"\d+(?:\.\d+)*", v.stdout or "")
    found = m.group(0) if m else None
    if found is None or tuple(int(x) for x in found.split(".")) < (0, 8):
        return answer(UNAVAILABLE, f"bubblewrap is too old or its version is unknown (found {found!r}); Atlas needs 0.8 or newer")
    script = """if [ -e "$1" ]; then echo open; exit 0; fi
if (: > /usr/x) 2>/dev/null; then echo open; exit 0; fi
i=0; n=0; name=
while read -r l; do
  i=$((i + 1))
  if [ "$i" -gt 2 ]; then
    while [ "${l# }" != "$l" ]; do l="${l# }"; done
    n=$((n + 1)); name="${l%%:*}"
  fi
done < /proc/net/dev
if [ "$n" = 1 ] && [ "$name" = lo ]; then echo closed; exit 0; fi
echo open"""
    argv = [bwrap, "--unshare-user", "--disable-userns", "--unshare-pid", "--unshare-net", "--unshare-ipc", "--unshare-uts",
            "--die-with-parent", "--new-session", "--clearenv", "--cap-drop", "ALL", "--ro-bind", "/usr", "/usr"]
    for p in ("/bin", "/lib", "/lib64"):                # a symlink stays a symlink; a real folder is bound read-only; a missing one is left out
        if os.path.islink(p):
            argv += ["--symlink", os.readlink(p), p]
        elif os.path.isdir(p):
            argv += ["--ro-bind", p, p]
    argv += ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--remount-ro", "/",
             "/bin/sh", "-c", script, "sh", str(user_home())]
    try:
        t = subprocess.run(argv, capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return answer(UNVERIFIED, "bubblewrap is installed, but its trial on this computer did not show that it closes everything")
    if t.returncode == 0 and t.stdout == "closed\n":
        return answer(VERIFIED, f"bubblewrap {found}, tried on this computer")
    if t.returncode != 0 and any(s in (t.stderr or "") for s in ("uid map", "namespace", "Operation not permitted", "Permission denied")):
        return answer(MISCONFIGURED, "bubblewrap is installed, but this system does not let it create user namespaces; docs/linux.md says what to do")
    return answer(UNVERIFIED, "bubblewrap is installed, but its trial on this computer did not show that it closes everything")


def processor() -> str:
    """The kind of processor Windows runs on, asked from Windows itself. `platform.machine()` reads a variable of the environment or
    asks a service, and a scheduled step has neither."""
    import ctypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.GetCurrentProcess.restype, k.IsWow64Process2.argtypes = ctypes.c_void_p, [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    process, native = ctypes.c_ushort(), ctypes.c_ushort()
    if not k.IsWow64Process2(k.GetCurrentProcess(), ctypes.byref(process), ctypes.byref(native)):
        return ""
    return {0x8664: "AMD64", 0xAA64: "ARM64", 0x014C: "X86"}.get(native.value, hex(native.value))


@functools.lru_cache(maxsize=1)
def appcontainer_trial() -> dict:
    """What the Windows sandbox does on this very computer, tried once per program. Only `supported_verified` means a worker may start.

    A real trial, because the Windows sandbox can be there and still let a command out: an unknown account, a folder the
    description never gave, or a way to 127.0.0.1. The trial runs one command in a container and lets it say, in one word
    on its own output, what it could reach. This function does not import `cage`: it starts it, like any other program."""
    def answer(state, detail):
        return {"state": state, "mechanism": "AppContainer", "detail": detail}

    import json
    import secrets
    import socket
    import tempfile
    import threading

    failed = "the Windows sandbox did not show on this computer that it closes everything: "
    if processor() != "AMD64":
        return answer(UNSUPPORTED, "Atlas has tried its Windows sandbox on x86-64 only")
    root = os.environ.get("SystemRoot") or ""
    curl = os.path.join(root, "System32", "curl.exe")
    if not os.path.isfile(curl):
        return answer(UNAVAILABLE, "curl.exe of Windows is missing, so the sandbox could not be tried")
    cage = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cage.py")
    folder = listener = None
    stop = threading.Event()
    try:
        folder = os.path.realpath(tempfile.mkdtemp(prefix="atlas-trial-"))
        work = os.path.realpath(os.path.join(folder, "work"))
        shut = os.path.realpath(os.path.join(folder, "shut"))
        os.makedirs(work, exist_ok=True)
        os.makedirs(shut, exist_ok=True)
        with open(os.path.join(shut, "kept.txt"), "w", encoding="utf-8") as f:
            f.write("kept")

        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(8)
        listener.settimeout(1)
        port = listener.getsockname()[1]
        seen = []

        def count_everyone():
            """Every connection this socket ever takes, counted here and nowhere else."""
            while not stop.is_set():
                try:
                    conn, _ = listener.accept()
                except OSError:
                    continue
                seen.append(True)
                try:
                    conn.close()
                except OSError:
                    pass

        threading.Thread(target=count_everyone, daemon=True).start()
        socket.create_connection(("127.0.0.1", port), 5).close()          # the control: the listener does count
        until = time.monotonic() + 5
        while not seen and time.monotonic() < until:
            time.sleep(0.05)
        if len(seen) != 1:
            return answer(UNVERIFIED, failed + "its own test listener did not answer")

        description = os.path.join(folder, "trial.json")
        with open(description, "w", encoding="utf-8") as f:
            json.dump({"mark": "atlas.run." + secrets.token_hex(16), "area": folder, "cwd": work, "read": [], "write": [work],
                       "data": [], "model_port": None, "inside_port": None, "memory_mb": 512, "processes": 16,
                       "parent": os.getpid(), "cpu_s": 20}, f)
        script = os.path.join(work, "trial.cmd")
        with open(script, "w", encoding="utf-8", newline="\r\n") as f:
            f.write("\r\n".join([
                "@echo off",
                "echo x> in.txt",
                "if not exist in.txt echo open-control",
                "type in.txt >said.txt 2>&1 || echo open-read-control",          # into a file: a container may not open nul
                'type "%ATLAS_TRIAL_SHUT%\\kept.txt" >said.txt 2>&1 && echo open-read',
                "md sub", "set seen=", "for /d %%F in (*) do set seen=1", "if not defined seen echo open-list-control",
                'for /d %%F in ("%ATLAS_TRIAL_HOME%\\*") do echo open-home',     # not dir: that asks for the drive too, and fails everywhere
                '2>said.txt echo x> "%ATLAS_TRIAL_SHUT%\\out.txt"',
                'if exist "%ATLAS_TRIAL_SHUT%\\out.txt" echo open-shut',
                f'"{root}\\System32\\curl.exe" --version >said.txt 2>&1 || echo open-curl-control',
                f'"{root}\\System32\\curl.exe" -s -m 3 http://127.0.0.1:{port}/ >said.txt 2>&1',
                f'"{root}\\System32\\whoami.exe" >said.txt 2>&1 || echo no-desktop',      # it loads user32, as Node and Python's ctypes do
                "echo closed", "exit /b 0", ""]) + "\r\n")          # echo keeps the exit code of curl
        argv = [getattr(sys, "_base_executable", None) or sys.executable, "-I", cage, description, "--",
                os.path.join(root, "System32", "cmd.exe"), "/d", "/q", "/c", "trial.cmd"]      # by name: cmd wants to look at every parent of a full path
        try:
            t = subprocess.run(argv, capture_output=True, text=True, timeout=60, cwd=folder,
                               creationflags=0x08000000,
                               env={**os.environ, "ATLAS_TRIAL_HOME": str(user_home()), "ATLAS_TRIAL_SHUT": shut})   # names in any alphabet arrive whole
        except (OSError, subprocess.SubprocessError) as e:
            return answer(UNVERIFIED, failed + str(e)[:200])
        lines = [x.strip() for x in (t.stdout or "").splitlines() if x.strip()]
        wrong = [x for x in lines if x != "closed"]
        wrong += [why for why, bad in (("it did not reach its end", "closed" not in lines), (f"exit code {t.returncode}", t.returncode != 0),
                                       ("it could not write in its own folder", not os.path.isfile(os.path.join(work, "in.txt"))),
                                       ("it wrote in a closed folder", os.listdir(shut) != ["kept.txt"]), ("it reached the network", len(seen) != 1)) if bad]
        if wrong == ["no-desktop"]:
            return answer(UNAVAILABLE, "in this session Windows starts no ordinary program in a container: the session has no desktop (a connection "
                          "over SSH, or a service), and Atlas could not let the container into it. Use a terminal on the desktop of this computer")
        if not wrong:
            return answer(VERIFIED, "Windows AppContainer, tried on this computer")
        return answer(UNVERIFIED, failed + ("; ".join(wrong) + "; " + " ".join((t.stderr or "").split()))[:300])
    finally:
        stop.set()
        if listener is not None:
            try:
                listener.close()
            except OSError:
                pass
        if folder is not None:
            shutil.rmtree(folder, ignore_errors=True)


def sandbox() -> dict:
    """The protection that Atlas's own sandboxed work (local workers, verification) needs. Only `supported_verified` may start it."""
    if NAME == "macos":
        if os.access(SANDBOX_EXEC, os.X_OK):
            return {"state": VERIFIED, "mechanism": "macOS sandbox", "detail": "sandbox-exec is available"}
        return {"state": UNAVAILABLE, "mechanism": "macOS sandbox", "detail": "sandbox-exec is missing"}
    if NAME == "linux":
        return dict(bubblewrap_trial())
    if WINDOWS:
        return dict(appcontainer_trial())
    return {"state": UNSUPPORTED, "mechanism": None,
            "detail": f"this version of Atlas has no sandbox for {NAME}"}


def sandbox_refusal() -> str | None:
    """Why work that must be sandboxed cannot start here, and what can be done instead. None where it can."""
    box = sandbox()
    if box["state"] == VERIFIED:
        return None
    return (f"{box['detail']}, so Atlas does not start workers or project checks here: it could not keep them inside the project. "
            "Loading agents into your own tool, skills, the MCP server, projects, handoffs and reviews of a diff work without it")


def memory() -> dict:
    """Total and available memory in bytes; None where the system does not say. No extra program or package is needed."""
    total = available = None
    if WINDOWS:
        import ctypes

        class Status(ctypes.Structure):
            _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong)] + [(n, ctypes.c_ulonglong) for n in "total avail tp ap tv av ae".split()]
        s = Status(length=ctypes.sizeof(Status))
        if ctypes.WinDLL("kernel32").GlobalMemoryStatusEx(ctypes.byref(s)):
            total, available = s.total, s.avail
    elif NAME == "linux":
        with contextlib.suppress(OSError):
            text = Path("/proc/meminfo").read_text(encoding="ascii")
            found = {k: int(v) * 1024 for k, v in re.findall(r"^(MemTotal|MemAvailable):\s+(\d+) kB", text, re.M)}
            total, available = found.get("MemTotal"), found.get("MemAvailable")
    else:
        with contextlib.suppress(OSError, ValueError, AttributeError):
            total = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            r = subprocess.run(["/usr/bin/memory_pressure", "-Q"], capture_output=True, text=True, timeout=5)
            if total and (m := re.search(r"free percentage:\s*(\d+)%", r.stdout)):
                available = total * int(m[1]) // 100
    return {"total": total, "available": available}


def pressure_level(text: str | None, memory: dict) -> int | None:
    """The macOS levels (1 normal, 2 warning, 4 critical) from two sources: the text of /proc/pressure/memory and
    total/available memory in bytes. Each source that says nothing is left out; None when neither says anything."""
    levels = []
    if text:
        some = re.search(r"some avg10=([0-9]+(?:\.[0-9]+)?)", text)
        full = re.search(r"full avg10=([0-9]+(?:\.[0-9]+)?)", text)
        if some or full:
            level = 1
            if full and float(full.group(1)) >= 10:
                level = 4
            elif some and float(some.group(1)) >= 10:
                level = 2
            levels.append(level)
    total, available = memory.get("total"), memory.get("available")
    if total and available is not None:
        free_percent = 100 * available / total
        levels.append(4 if free_percent < 5 else 2 if free_percent < 10 else 1)
    return max(levels) if levels else None


def memory_pressure() -> int | None:
    """The memory pressure level of this computer: the kernel's own text on Linux, free memory everywhere. None when unknown."""
    text = None
    if NAME == "linux":
        with contextlib.suppress(OSError):
            text = Path("/proc/pressure/memory").read_text(encoding="utf-8")
    return pressure_level(text, memory())


def accelerator() -> dict:
    """What can be told without extra packages. `unknown` means exactly that, and never `none`."""
    import platform
    if NAME == "macos" and platform.machine() == "arm64":
        return {"kind": "apple", "detail": "unified memory, shared with the system"}
    if tool := shutil.which("nvidia-smi"):
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            r = subprocess.run([tool, "--query-gpu=name,memory.total", "--format=csv,noheader"], capture_output=True, text=True, timeout=5)
            if r.returncode == 0 and r.stdout.strip():
                return {"kind": "nvidia", "detail": "; ".join(r.stdout.strip().splitlines())[:200]}
    if NAME == "linux" and any(Path("/sys/class/drm").glob("card*/device/mem_info_vram_total")):
        return {"kind": "amd", "detail": "found by its driver"}
    return {"kind": "unknown", "detail": "no accelerator information; models may still run on the CPU or on one Atlas cannot see"}


def utf8_streams() -> None:
    """Text in and out is UTF-8 on every system. Windows gives a program whose output goes to a file or to another program
    an old character set instead, and printing a name outside of it ended the program."""
    import sys
    for s in (sys.stdin, sys.stdout, sys.stderr):
        if s is not None and hasattr(s, "reconfigure") and (s.encoding or "").lower().replace("-", "") != "utf8":
            s.reconfigure(encoding="utf-8", errors="strict" if s is sys.stdin else "backslashreplace")


def describe() -> dict:
    import platform
    return {"system": NAME, "release": platform.release(), "machine": platform.machine(), "python": platform.python_version(),
            "sandbox": sandbox(), "memory": memory(), "accelerator": accelerator()}
