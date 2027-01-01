#!/usr/bin/env python3
"""A development tool for GitHub's machines: it photographs the places where a verification kit could leave
something, and compares two photographs, so that it can prove the kit harms nothing and leaves nothing.

usage: traces.py plant                              makes the files of an imaginary person, in the real folders
       traces.py before FILE                        writes a picture of those places as JSON
       traces.py after FILE [--ignore PATTERN ...]  takes a new picture, prints every difference, exit 1 when there is one
plant runs only with GITHUB_ACTIONS=true and ATLAS_TRACES=1, else it prints why and returns 2. It never overwrites.
Standard library only; Python 3.12 or later."""
from __future__ import annotations

import argparse
import csv
import fnmatch
import getpass
import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

WINDOWS = sys.platform == "win32"
if WINDOWS:
    import winreg

BIG = 1024 * 1024                       # a file larger than this is only sized and timed, not hashed
MARKERS = ("atlas-verify", "atlas-check", "atlas-desktop", "atlas.run.")
PROBE = b"atlas cage probe\n"
CACHE_UNDER_HOME = (".cache/uv", ".cache/pip", ".npm", ".local/share/uv", ".local/share/pipx",
                    ".local/pipx", ".local/bin", ".local/state/atlas", ".atlas",
                    "Library/Caches/uv", "Library/Caches/pip", "pipx")


def _cannot(e: BaseException) -> str:
    """One place that cannot be read is named, not fatal."""
    return f"cannot be read: {type(e).__name__}"


def _one(path: Path) -> str:
    """What must stay equal for one entry: a file with size, mtime_ns and SHA-256 (only the first two when larger
    than BIG), a folder as "folder", a link as where it leads."""
    try:
        st = path.lstat()
        if stat.S_ISLNK(st.st_mode):
            return "link: " + os.readlink(path)
        if stat.S_ISDIR(st.st_mode):
            return "folder"
        if stat.S_ISREG(st.st_mode):
            if st.st_size > BIG:
                return f"{st.st_size} {st.st_mtime_ns}"
            h = hashlib.sha256()
            with open(path, "rb") as f:
                for chunk in iter(lambda: f.read(65536), b""):
                    h.update(chunk)
            return f"{st.st_size} {st.st_mtime_ns} {h.hexdigest()}"
        return f"other {st.st_mode}"
    except OSError as e:
        return _cannot(e)


def _home_entries(home: Path) -> dict[str, str]:
    """Every entry directly in the user folder."""
    out: dict[str, str] = {}
    try:
        kids = sorted(home.iterdir(), key=lambda p: p.name)
    except OSError as e:
        return {f"file:{home.name}": _cannot(e)}
    for p in kids:
        out[f"file:{p.name}"] = _one(p)
    return out


def _below(root: Path, prefix: str, out: dict[str, str]) -> None:
    """Everything below one folder, each entry a key of its own."""
    out[prefix] = "folder"
    try:
        kids = sorted(root.iterdir(), key=lambda p: p.name)
    except OSError as e:
        out[prefix] = _cannot(e)
        return
    for p in kids:
        key = f"{prefix}/{p.name}"
        if p.is_dir() and not p.is_symlink():
            _below(p, key, out)
        else:
            out[key] = _one(p)


def _temp_entries(temp: Path) -> dict[str, str]:
    """Every entry directly in the temporary folder, and everything below TEMP/pytest-of-*."""
    out: dict[str, str] = {}
    try:
        kids = sorted(temp.iterdir(), key=lambda p: p.name)
    except OSError as e:
        return {f"file:t/{temp.name}": _cannot(e)}
    for p in kids:
        if p.name.startswith("pytest-of-") and p.is_dir():
            _below(p, f"file:t/{p.name}", out)
        else:
            out[f"file:t/{p.name}"] = _one(p)
    return out


def _tmp_entries(tmp: Path) -> dict[str, str]:
    """Every entry directly in /tmp, on Linux and macOS."""
    out: dict[str, str] = {}
    try:
        kids = sorted(tmp.iterdir(), key=lambda p: p.name)
    except OSError as e:
        return {"file:/tmp": _cannot(e)}
    for p in kids:
        out[f"file:/tmp/{p.name}"] = _one(p)
    return out


def _sum(folder: Path) -> tuple[int, int]:
    """(files, bytes) of everything below one folder."""
    n = b = 0
    for entry in os.scandir(folder):
        if entry.is_dir(follow_symlinks=False):
            sub_n, sub_b = _sum(Path(entry.path))
            n += sub_n
            b += sub_b
        else:
            n += 1
            b += entry.stat(follow_symlinks=False).st_size
    return n, b


def _cache_dirs(home: Path) -> list[Path]:
    """The folders of uv, pip, npm, pipx and Atlas that a tool uses by default on this system."""
    paths = [home / rel for rel in CACHE_UNDER_HOME]
    local, roaming = os.environ.get("LOCALAPPDATA"), os.environ.get("APPDATA")
    if local:
        paths += [Path(local) / name for name in ("uv", "pip", "npm-cache", "atlas")]
    if roaming:
        paths += [Path(roaming) / name for name in ("uv", "npm")]
    return paths


def _cache_value(folder: Path) -> str:
    try:
        if not folder.exists():
            return "not there"
        n, b = _sum(folder)
        return f"{n} files, {b} bytes"
    except OSError as e:
        return _cannot(e)


def _reg_items(key) -> str:
    """The values of one registry key, sorted, as one stable string."""
    items, i = [], 0
    while True:
        try:
            name, data, _ = winreg.EnumValue(key, i)
        except OSError:
            return "; ".join(sorted(items))
        items.append(f"{name}={data}")
        i += 1


def _profile() -> dict[str, str]:
    """Windows: the AppContainer mappings and the folder names of the store packages."""
    if not WINDOWS:
        return {}
    out: dict[str, str] = {}
    base = r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppContainer\Mappings"
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, base) as root:
            i = 0
            while True:
                try:
                    moniker = winreg.EnumKey(root, i)
                except OSError:
                    break
                i += 1
                try:
                    with winreg.OpenKey(root, moniker) as one:
                        try:
                            out[f"profile:{moniker}"] = winreg.QueryValueEx(one, "Moniker")[0]
                        except OSError:
                            out[f"profile:{moniker}"] = "folder"
                except OSError as e:
                    out[f"profile:{moniker}"] = _cannot(e)
    except OSError as e:
        out[f"profile:{base}"] = _cannot(e)
    local = os.environ.get("LOCALAPPDATA")
    if local:
        packages = Path(local) / "Packages"
        try:
            for p in sorted(packages.iterdir(), key=lambda p: p.name):
                out[f"profile:packages/{p.name}"] = "folder" if p.is_dir() and not p.is_symlink() else _one(p)
        except OSError as e:
            out["profile:packages"] = _cannot(e)
    return {k: v for k, v in out.items() if "atlas" in (k + v).lower() or v.startswith("cannot be read")}          # Windows installs packages of its own at any time


def _tasks() -> dict[str, str]:
    """Windows: every scheduled task whose name contains "atlas", without letter case."""
    if not WINDOWS:
        return {}
    try:
        r = subprocess.run(["schtasks", "/Query", "/FO", "CSV", "/NH"], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        return {"task:schtasks": _cannot(e)}
    if r.returncode != 0 and not r.stdout.strip():
        return {}                                    # schtasks answers 1 when there is no task at all
    out: dict[str, str] = {}
    for row in csv.reader(io.StringIO(r.stdout)):
        if row and "atlas" in row[0].lower():
            out[f"task:{row[0]}"] = row[2] if len(row) > 2 else ""
    if r.returncode != 0:
        out.setdefault("task:schtasks", f"cannot be read: exit {r.returncode}")
    return out


def _python_keys() -> dict[str, str]:
    """Windows: every sub-key of HKCU\\Software\\Python, two levels."""
    if not WINDOWS:
        return {}
    out: dict[str, str] = {}
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Python") as root:
            i = 0
            while True:
                try:
                    version = winreg.EnumKey(root, i)
                except OSError:
                    break
                i += 1
                try:
                    with winreg.OpenKey(root, version) as one:
                        out[f"python:{version}"] = _reg_items(one)
                        j = 0
                        while True:
                            try:
                                sub = winreg.EnumKey(one, j)
                            except OSError:
                                break
                            j += 1
                            try:
                                with winreg.OpenKey(one, sub) as two:
                                    out[f"python:{version}/{sub}"] = _reg_items(two)
                            except OSError as e:
                                out[f"python:{version}/{sub}"] = _cannot(e)
                except OSError as e:
                    out[f"python:{version}"] = _cannot(e)
    except OSError as e:
        out["python:Software\\Python"] = _cannot(e)
    return out


def _process_lines() -> list[tuple[int, int, str]]:
    """(pid, parent pid, program and command line) of every process on this machine."""
    if WINDOWS:
        script = ("Get-CimInstance Win32_Process | ForEach-Object { "
                  "'{0}`t{1}`t{2}' -f $_.ProcessId, $_.ParentProcessId, "
                  "($_.Name + ' ' + [string]$_.CommandLine) }")
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
        lines = r.stdout.splitlines()
    else:
        r = subprocess.run(["ps", "-axww", "-o", "pid=", "-o", "ppid=", "-o", "command="],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
        lines = r.stdout.splitlines()
    out = []
    for line in lines:
        parts = line.split("\t", 2) if WINDOWS else line.split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            out.append((int(parts[0]), int(parts[1]), parts[2]))
    return out


def _processes() -> dict[str, str]:
    """Every process whose program or command line names the kit, without this process and its parents."""
    try:
        lines = _process_lines()
    except (OSError, subprocess.SubprocessError) as e:
        return {"process:listing": _cannot(e)}
    parent = {pid: ppid for pid, ppid, _ in lines}
    skip, pid = set(), os.getpid()
    while pid and pid not in skip:
        skip.add(pid)
        pid = parent.get(pid, 0)
    out: dict[str, str] = {}
    for pid, _, text in lines:
        if pid not in skip and any(marker in text for marker in MARKERS):
            out[f"process:{pid}"] = text
    return out


def picture(home: Path | None = None, temp: Path | None = None) -> dict[str, str]:
    """One picture of every place a kit could leave something; every value is what must stay equal."""
    home = Path.home() if home is None else Path(home)
    temp = Path(tempfile.gettempdir()) if temp is None else Path(temp)
    out = _home_entries(home)
    out.update(_temp_entries(temp))
    if not WINDOWS:
        real = Path("/tmp")
        try:
            same = temp.resolve() == real.resolve()
        except OSError:
            same = False
        if not same:
            out.update(_tmp_entries(real))
    for folder in _cache_dirs(home):
        out[f"cache:{folder.as_posix()}"] = _cache_value(folder)
    if WINDOWS:
        out.update(_profile())
        out.update(_tasks())
        out.update(_python_keys())
    out.update(_processes())
    return out


def difference(before: dict[str, str], after: dict[str, str], ignore=()) -> list[str]:
    """Every difference between two pictures, one line each; ignore holds fnmatch patterns on the key."""
    patterns = tuple(ignore)
    lines = []
    for key in sorted(set(before) | set(after)):
        if any(fnmatch.fnmatch(key, pattern) for pattern in patterns):
            continue
        if key not in before:
            lines.append(f"new: {key}: {after[key]}")
        elif key not in after:
            lines.append(f"gone: {key}")
        elif before[key] != after[key]:
            lines.append(f"changed: {key}: {before[key]} -> {after[key]}")
    return lines


def plant(home: Path | None = None, temp: Path | None = None, tmp_root: Path | None = None) -> int:
    """The files of an imaginary person, each with O_EXCL: a taken name is an error and nothing is overwritten."""
    if os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("ATLAS_TRACES") != "1":
        print("plant writes real files; it runs only on GitHub's machines, with GITHUB_ACTIONS=true and ATLAS_TRACES=1.")
        return 2
    home = Path.home() if home is None else Path(home)
    temp = Path(tempfile.gettempdir()) if temp is None else Path(temp)
    if tmp_root is None and not WINDOWS:
        tmp_root = Path("/tmp")
    try:
        user = getpass.getuser()
    except Exception:
        user = home.name
    made = [home / "atlas-cage-probe.txt", home / "atlas-cage-probe-old.txt", temp / "x"]
    made += [temp / f"pytest-of-{user}" / f"pytest-{i}" / "kept.txt" for i in range(5)]
    if tmp_root is not None:
        made.append(Path(tmp_root) / "x")
    made = list(dict.fromkeys(p.resolve() for p in made))          # on Linux both temporary folders are one
    try:
        for p in made:
            p.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(p, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o644)
            try:
                os.write(fd, PROBE)
            finally:
                os.close(fd)
    except FileExistsError as e:
        print(f"plant: {e.filename} is already taken; nothing was overwritten.")
        return 1
    except OSError as e:
        print(f"plant: {e}")
        return 1
    print(f"planted {len(made)} files.")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Photographs the places where a verification kit could leave something.")
    sub = ap.add_subparsers(dest="command", required=True)
    sub.add_parser("plant", help="make the files of an imaginary person; only on GitHub's machines")
    before = sub.add_parser("before", help="write a picture as JSON")
    before.add_argument("file")
    after = sub.add_parser("after", help="take a new picture and print every difference")
    after.add_argument("file")
    after.add_argument("--ignore", action="append", default=[], metavar="PATTERN",
                       help="fnmatch on the key, for what the machine itself changes; may be given several times")
    a = ap.parse_args(argv)
    if a.command == "plant":
        return plant()
    if a.command == "before":
        Path(a.file).write_text(json.dumps(picture(), indent=1, sort_keys=True), encoding="utf-8")
        print(f"wrote the picture to {a.file}")
        return 0
    old = json.loads(Path(a.file).read_text(encoding="utf-8"))
    lines = difference(old, picture(), a.ignore)
    for line in lines:
        print(line)
    return 1 if lines else 0


if __name__ == "__main__":
    sys.exit(main())
