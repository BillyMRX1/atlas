"""The Windows sandbox: one `Fence` becomes one folder inside the area and one description for `cage.py`.

The launcher gives rights only inside one folder, the area, so everything a program may read has to lie there:
`prepare` copies it in, translates the paths the program sees, and writes the description the launcher reads.
Every rule of the fence is kept or refused (`SandboxUnavailable`); no link is ever followed, and nothing is
written outside the area.
"""
from __future__ import annotations

import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

from . import cage, fsutil, paths, platforms
from .fence import Fence
from .owned import SandboxUnavailable

MOST = 4 << 30
LEAN = frozenset({"test", "tests", "__pycache__", "site-packages", "tcl", "Doc", "Tools", "idlelib", "tkinter", "ensurepip"})
_SYSTEM_VARS = ("SystemRoot",)               # not ProgramFiles: what an installer puts there, a container may often not start


@dataclass(frozen=True)
class Boxed:
    argv: list[str]
    env: dict[str, str]
    cwd: str
    places: dict[str, str]


def free_port() -> int:
    """A number that is free on 127.0.0.1 now: a socket bound to port 0, its number read, then closed."""
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _covers(text: str, roots) -> bool:
    """Whether text is one of roots or lies below one, on either separator, without case on Windows."""
    if platforms.WINDOWS:
        text = text.casefold()
        roots = [str(r).casefold() for r in roots]
    else:
        roots = [str(r) for r in roots]
    return any(text == root or text.startswith(root + "\\") or text.startswith(root + "/") for root in roots)


def inside(places: dict[str, str], text: str) -> str:
    """A path as the program finds it in the area: the longest of the places that it is or lies in is replaced, once."""
    for seen in sorted(places, key=len, reverse=True):
        if _covers(text, [seen]):
            return places[seen] + text[len(seen):]
    return text


def _link_free(p: Path) -> None:
    """Refuse a path that is a link or junction, or lies behind one at any part: no link is ever followed."""
    for part in (p, *p.parents):
        if platforms.is_link(part):
            raise SandboxUnavailable(f"the path {p} lies behind a link")


def _copy(source: Path, to: Path, closed, left: list[int], skip: frozenset = frozenset()) -> None:
    """Copy a folder tree to `to`: links and junctions are left out, and so is every path in `closed` or below one.
    `left` is the bytes still allowed for all copies together; a file that would pass MOST is a refusal."""
    lower = {name.casefold() for name in skip} if platforms.WINDOWS else skip
    to.mkdir(parents=True)
    with os.scandir(source) as entries:
        for entry in entries:
            name = entry.name
            if name in skip or (platforms.WINDOWS and name.casefold() in lower):
                continue
            path = entry.path
            if platforms.is_link(path):
                continue
            if _covers(path, closed):
                continue
            child = to / name
            if entry.is_dir(follow_symlinks=False):
                _copy(Path(path), child, closed, left, skip)
            elif entry.is_file(follow_symlinks=False):
                size = entry.stat(follow_symlinks=False).st_size
                if left[0] < size:
                    raise SandboxUnavailable(f"{source} is too large to copy")
                shutil.copyfile(path, child)
                left[0] -= size


def prepare(fence: Fence, target: list[str], env: dict[str, str], area: Path, *,
            memory_mb: int = 8192, processes: int = 256, cpu_s: int | None = None,
            inside_port: int | None = None) -> Boxed:
    """Everything the fence allows, moved into the area and described for `cage.py`. Never a weaker sandbox."""
    area = paths.canonical(area)
    if not area.is_dir():
        raise SandboxUnavailable(f"the area is not a folder that exists: {area}")
    box = area / "box"
    try:
        os.mkdir(box)
    except FileExistsError:
        raise SandboxUnavailable(f"the box already exists: {box}") from None
    try:
        return _boxed(fence, target, env, area, box, memory_mb, processes, cpu_s, inside_port)
    except OSError as e:
        shutil.rmtree(box, ignore_errors=True)
        raise SandboxUnavailable("the sandbox could not be prepared: " + str(e)) from e
    except BaseException:
        shutil.rmtree(box, ignore_errors=True)
        raise


def _boxed(fence: Fence, target: list[str], env: dict[str, str], area: Path, box: Path,
           memory_mb: int, processes: int, cpu_s: int | None, inside_port: int | None) -> Boxed:
    places: dict[str, str] = {}
    read_list: list[str] = []
    write_list: list[str] = []
    copied: list[str] = []                 # places inside the box that are copies
    kept: list[str] = []                   # write and read folders that stayed where they are
    left = [MOST]
    closed_roots = [str(c) for c in fence.closed]

    # 2. what the program sees under a name of its own really lies in the area
    for seen, real in fence.shown_as.items():
        real_path = paths.canonical(real)
        if real_path == area or not paths.is_within(real_path, area):
            raise SandboxUnavailable(f"a shown folder does not lie in the area: {real}")
        places[str(seen)] = str(real_path)
        if seen in fence.writable_views:
            write_list.append(str(real_path))
        else:
            read_list.append(str(real_path))

    # 3. write folders stay where they are, inside the area
    for path in fence.write:
        raw = Path(path)
        _link_free(raw)
        p = paths.canonical(raw)
        if not p.is_dir() or p == area or not paths.is_within(p, area):
            raise SandboxUnavailable(f"a folder that may be written lies outside the area: {path}")
        write_list.append(str(p))
        kept.append(str(p))

    # 4. read folders: stay, are covered by a shown copy, are system, or are copied into the box
    system_roots = [s for s in (os.environ.get(name) for name in _SYSTEM_VARS) if s]
    shown_roots = [str(k) for k in fence.shown_as]
    for number, path in enumerate(fence.read):
        raw = Path(path)
        _link_free(raw)
        p = paths.canonical(raw)
        if p != area and paths.is_within(p, area):
            if p.is_file():
                raise SandboxUnavailable(f"a read path that is a file lies in the area: {path}")
            read_list.append(str(p))
            kept.append(str(p))
            continue
        text = str(p)
        if _covers(text, shown_roots):
            continue
        if _covers(text, system_roots):
            if any(_covers(c, [text]) and os.path.lexists(c) for c in closed_roots):
                raise SandboxUnavailable(f"a closed path lies in {path}, which every program of this system may read")
            continue
        if not p.exists():
            raise SandboxUnavailable(f"the read path {path} does not exist")
        dest_folder = box / str(number)
        dest = dest_folder / p.name
        if p.is_dir():
            _copy(p, dest, closed_roots, left)
        else:
            os.mkdir(dest_folder)
            size = p.stat().st_size
            if left[0] < size:
                raise SandboxUnavailable(f"the read path {path} is too large to copy")
            shutil.copyfile(p, dest)
            left[0] -= size
        places[str(path)] = str(dest)
        read_list.append(str(dest_folder))
        copied.append(str(dest_folder))

    # 5. a closed path below a copy is already gone; one in a folder that stayed the launcher cannot close
    for c in fence.closed:
        if _covers(str(c), copied):
            continue
        p = paths.canonical(c)
        if p != area and paths.is_within(p, area) and _covers(str(p), kept):
            if os.path.lexists(c):
                raise SandboxUnavailable(f"the closed path {c} lies in a folder of the area that the launcher cannot close")

    # 6. the Python of the model port, copied lean, is the first read folder
    if fence.model_port is None:
        inside_port = None
    else:
        _copy(paths.canonical(sys.base_prefix), box / "port" / "python", closed_roots, left, skip=LEAN)
        read_list.insert(0, str(box / "port"))
        inside_port = inside_port if inside_port is not None else free_port()

    # 7. programs may only run from the folders that no program folder covers
    data: list[str] = []
    if fence.programs is not None:
        program_places = [inside(places, str(p)) for p in fence.programs]
        for folder in dict.fromkeys(read_list + write_list):
            if not _covers(folder, program_places):
                data.append(folder)

    boxed_target = [inside(places, t) for t in target]
    boxed_env: dict[str, str] = {}
    for name, value in env.items():
        if os.pathsep in value:
            boxed_env[name] = os.pathsep.join(inside(places, part) for part in value.split(os.pathsep))
        else:
            boxed_env[name] = inside(places, value)
    boxed_cwd = inside(places, str(fence.cwd))
    for p in fence.read_only:                    # a read entry below a write entry: the launcher denies every change there
        kept = inside(places, str(p))
        if os.path.lexists(kept) and _covers(kept, write_list):
            read_list.append(kept)
    if not _covers(boxed_cwd, read_list + write_list):
        raise SandboxUnavailable(f"the cwd does not lie in a folder that may be read: {boxed_cwd}")

    # 9. the description the launcher reads
    description = {"mark": fence.mark, "area": str(area), "cwd": boxed_cwd,
                   "read": list(dict.fromkeys(read_list)), "write": list(dict.fromkeys(write_list)),
                   "data": data, "model_port": fence.model_port, "memory_mb": memory_mb,
                   "processes": processes, "parent": os.getpid(), "cpu_s": cpu_s,
                   "inside_port": inside_port}
    fsutil.write_json(area / "box.json", description, 0o600)

    # 10. the command the launcher runs, and the environment it passes
    py = getattr(sys, "_base_executable", None) or sys.executable
    argv = [py, "-I", cage.__file__, str(area / "box.json"), "--", *boxed_target]
    boxed_out = dict(boxed_env)
    for name in ("SystemRoot", "LOCALAPPDATA"):
        value = os.environ.get(name)
        if value:
            boxed_out[name] = value
    return Boxed(argv=argv, env=boxed_out, cwd=str(area), places=places)
