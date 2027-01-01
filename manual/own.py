"""manual/own.py — the private world of the verification kit: a clean environment, a removal that never follows a link, the processes and profiles of a base folder, the end of a command that ran too long. Standard library only; Python 3.12 or later."""
import contextlib, json, os, re, shutil, signal, subprocess, sys, time
from pathlib import Path

WINDOWS = sys.platform == "win32"
DROPPED = ("atlas_", "python", "uv_", "pip_", "pytest_", "npm_config_")
MONIKER = re.compile(r"atlas\.(run|verify)\.[0-9a-f]{32}")
EDGE = r"(?=$|[^A-Za-z0-9_.-])"                       # the path ends here; base + "x" is another folder


def _chmod(path, mode) -> None:
    with contextlib.suppress(OSError):
        os.chmod(path, mode)


def private_env(env: dict, base: Path) -> dict:
    """A copy of env without the user's own settings; every new place is below base. Does not change env."""
    out = {k: v for k, v in env.items() if not k.lower().startswith(DROPPED) and k.lower() != "virtual_env"}
    t = base / "t"
    t.mkdir(parents=True, exist_ok=True)
    out.update({"TEMP": str(t), "TMP": str(t), "TMPDIR": str(t), "UV_PYTHON_DOWNLOADS": "never", "PYTHONDONTWRITEBYTECODE": "1",
                "UV_CACHE_DIR": str(base / "uv-cache"), "PIP_CACHE_DIR": str(base / "pip-cache"), "UV_PYTHON_INSTALL_DIR": str(base / "uv-python"),
                "npm_config_cache": str(base / "npm-cache"), "npm_config_userconfig": str(base / "npmrc"),
                "ATLAS_TARGET_HOME": str(base / "user"), "ATLAS_COORDINATION_DIR": str(base / "coordination")})
    return out


def discard(base: Path) -> bool:
    """Removes the whole temporary folder and nothing else, never following a link. True when base is gone."""
    if not base.exists():
        return True

    def fix(func, path, _):
        parent = os.path.dirname(path)
        p = Path(parent)
        if p == base or base in p.parents:
            _chmod(parent, 0o700)
        if not (os.path.islink(path) or (WINDOWS and os.path.isjunction(path))):
            if os.path.isdir(path):
                _chmod(path, 0o700)
            elif WINDOWS:                                  # only there a write-protected file cannot be deleted
                _chmod(path, 0o600)
        with contextlib.suppress(OSError):
            func(path)

    _chmod(base, 0o700)
    for top, folders, _files in os.walk(base):             # write-protected folders may lie in each other; a link is not entered
        for name in folders:
            if not (os.path.islink(os.path.join(top, name)) or os.path.isjunction(os.path.join(top, name))):
                _chmod(os.path.join(top, name), 0o700)
    rounds = 10 if WINDOWS else 2
    for n in range(rounds):
        shutil.rmtree(base, onexc=fix)
        if not base.exists():
            return True
        if n + 1 < rounds:
            time.sleep(1)
    return not base.exists()


def _listed() -> list[tuple[int, int, str]]:
    """(pid, ppid, program and command line) of every process, from the tool of this system; OSError when it has no answer."""
    if WINDOWS:
        argv = ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                "Get-CimInstance Win32_Process | Select-Object ProcessId,ParentProcessId,ExecutablePath,CommandLine | ConvertTo-Json -Compress"]
    else:
        argv = ["ps", "-axww", "-o", "pid=", "-o", "ppid=", "-o", "args="]          # one -o each: on macOS the text after "=" is a heading
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise OSError(f"cannot list the processes: {e}") from e
    if r.returncode or not r.stdout.strip():
        raise OSError("the process tool gave no answer")
    if WINDOWS:
        try:
            data = json.loads(r.stdout)
        except ValueError as e:
            raise OSError("the process tool gave no answer") from e
        rows = data if isinstance(data, list) else [data]
        return [(int(d["ProcessId"]), int(d.get("ParentProcessId") or 0),
                 f"{d.get('ExecutablePath') or ''} {d.get('CommandLine') or ''}".strip()) for d in rows]
    out = []
    for line in r.stdout.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) == 3 and parts[0].isdigit():
            out.append((int(parts[0]), int(parts[1]), parts[2]))
    return out


def own_processes(base: Path, listing: list[tuple[int, int, str]] | None = None) -> list[tuple[int, str]]:
    """The processes that run from base, without this process and its parents."""
    needle = "(?:" + "|".join(sorted({re.escape(str(base)), re.escape(os.path.realpath(base))})) + ")"      # as given, and as the system writes it
    if WINDOWS:
        needle = needle.casefold()
    if listing is None:
        listing = _listed()
    skip = {os.getpid(), os.getppid()}
    parent = {pid: ppid for pid, ppid, _ in listing}
    cur = os.getppid()
    while cur in parent and parent[cur] not in skip:
        cur = parent[cur]
        skip.add(cur)
    edge, found = re.compile(needle + EDGE), []
    for pid, _ppid, text in listing:
        if pid not in skip and edge.search(text.casefold() if WINDOWS else text):
            found.append((pid, text))
    return found


def runs_from(base: Path, text: str) -> bool:
    """Whether the program itself lies in base. A process that only names base in its arguments may be a person's."""
    fold = str.casefold if WINDOWS else str
    return any(fold(text).lstrip('"').startswith(fold(f"{b}{os.sep}")) for b in (base, os.path.realpath(base)))


def stop(process) -> None:
    """Ends a command that ran into its time limit together with its children; started with start_new_session elsewhere."""
    pid = process.pid if hasattr(process, "pid") else int(process)
    if WINDOWS:
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
    else:
        with contextlib.suppress(OSError):
            os.killpg(os.getpgid(pid), signal.SIGKILL)


def profiles() -> set[str]:
    """The AppContainer profiles of this user that this kit made; empty elsewhere."""
    if not WINDOWS:
        return set()
    import winreg
    found: set[str] = set()
    root = r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppContainer\Mappings"
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, root) as key:
            i = 0
            while True:
                try:
                    name = winreg.EnumKey(key, i)
                except OSError:
                    break
                i += 1
                try:
                    with winreg.OpenKey(key, name) as sub:
                        moniker = winreg.QueryValueEx(sub, "Moniker")[0]
                    if MONIKER.fullmatch(moniker):
                        found.add(moniker)
                except OSError:
                    pass
    except OSError:
        pass
    return found
