"""A worker changes a copy of the project; `apply` brings back only the changes that are allowed.

On macOS the kernel refuses writes to `.git` and similar folders by pattern. Linux mounts and Windows access lists
cannot refuse a name that does not exist yet. So the worker works on a copy, and Atlas brings the changes back
through a filter after every process of the worker has ended. Nothing here follows a link, calls git, prints, or
writes into the project before every candidate has been judged."""
from __future__ import annotations

import contextlib
import os
import re
import shutil
import stat
from pathlib import Path

from . import fsutil, platforms
from .owned import SandboxUnavailable
from .paths import canonical

GUARDED = frozenset({".git", ".gitmodules", ".plastic", ".husky", ".claude", ".codex", ".gemini", ".cursor",
                     ".pi", ".agents", ".opencode", ".vscode", ".mcp.json", ".envrc"})

_KEYS = ("project", "copy", "closed", "read_only", "files")


def _is_guarded(part: str) -> bool:
    """Whether part is a guarded name, in any spelling Windows reads as the same name: any letter case,
    a stream after ':', trailing dots and spaces, or a short name such as 'git~1' or 'gitmod~1'."""
    name = part.casefold().split(":", 1)[0].rstrip(" .")
    if name in GUARDED:
        return True
    if "~" in name:
        text, _, digits = name.rpartition("~")
        if text and digits.isdigit():
            return any(g.replace(".", "")[:6] == text for g in GUARDED)
    return False


def guarded(rel: str) -> bool:
    """Whether any part of the relative path is a name the worker must never touch, in any letter case."""
    return any(_is_guarded(part) for part in rel.split("/"))


def _topmost(rel: str) -> str:
    """The path up to and including its first guarded part: '.git', not '.git/config'."""
    parts = rel.split("/")
    for i, part in enumerate(parts):
        if _is_guarded(part):
            return "/".join(parts[: i + 1])
    return rel


MAX_FILES, MAX_BYTES = 200_000, 4 << 30          # of a copy, and of the changes that come back


def _under(rel: str, roots) -> bool:
    if platforms.WINDOWS:                        # there VENDOR/x lands in the project's vendor
        rel, roots = rel.casefold(), [r.casefold() for r in roots if r]
    return any(rel == r or rel.startswith(r + "/") for r in roots if r)


def _state(root: Path, rel: str) -> str | None:
    """The state of rel under root: a file as 'f:<sha256>:<owner may run>', a link as 'l:<text>',
    a folder as 'd', None where the path is missing, '?' for any other kind. Content only, never times."""
    p = root / rel
    if not os.path.lexists(p):
        return None
    if platforms.is_link(p):
        return "l:" + platforms.read_link(p)
    if p.is_file():
        mode = stat.S_IMODE(p.lstat().st_mode)
        return f"f:{fsutil.sha256_file(p)}:{1 if mode & 0o100 else 0}"
    if p.is_dir():
        return "d"
    return "?"


def _ensure_parents(target: Path, root: Path) -> None:
    """Create the missing parent folders of target under root, one by one, with os.mkdir."""
    cur = root
    for part in target.relative_to(root).parts[:-1]:
        cur = cur / part
        if not os.path.lexists(cur):
            os.mkdir(cur)


def _rel_under(p: Path, root: Path) -> str | None:
    """p relative to root as a '/'-separated path, or None when p is not under root."""
    try:
        return Path(p).relative_to(root).as_posix()
    except ValueError:
        try:
            return canonical(p).relative_to(canonical(root)).as_posix()
        except ValueError:
            return None


# Names that Windows opens as another one: a short name (VENDOR~1), a dot or space at the end, a stream, a device.
_OTHER_NAME = re.compile(r"~[0-9]|[. ]$|:|^(con|prn|aux|nul|conin\$|conout\$|com[0-9¹²³]|lpt[0-9¹²³])(\.|$)", re.IGNORECASE)


def _refusal(rel: str, now_copy: str | None, closed, read_only) -> str | None:
    """Why a change to rel may not come back, or None."""
    if guarded(rel):
        return f"'{rel}' carries a guarded name"
    if _under(rel, closed):
        return f"'{rel}' lies in a closed part of the project"
    if _under(rel, read_only):
        return f"'{rel}' lies in a read-only part of the project"
    if platforms.WINDOWS and any(_OTHER_NAME.search(part) for part in rel.split("/")):
        return f"Windows may open '{rel}' under another name"
    if now_copy == "?":
        return f"'{rel}' is neither a file, a link nor a folder"
    if now_copy is not None and now_copy.startswith("l:"):
        if platforms.NAME == "windows":
            return "links are not brought back on Windows"
        text = now_copy[2:]
        if os.path.isabs(text):
            return f"the link '{rel}' has an absolute target"
        if os.path.normpath(os.path.join(os.path.dirname(rel), text)).startswith(".."):
            return f"the link '{rel}' leaves the project"
    return None


def make(project: Path, copy: Path, manifest: Path, *, closed=(), read_only=(),
         max_files: int = MAX_FILES, max_bytes: int = MAX_BYTES) -> list[str]:
    """Copy project to copy without following links and record every copied file and link in manifest.
    Returns the skipped guarded paths, only the topmost of each. Raises SandboxUnavailable before anything is
    copied when the project is too large."""
    project, copy, manifest = Path(project), Path(copy), Path(manifest)
    root = canonical(project)
    for c in closed:
        if root.is_relative_to(canonical(c)):
            raise SandboxUnavailable("the project lies in a closed folder")
    closed_in = [r for r in (_rel_under(c, project) for c in closed) if r]
    read_only_in = [r for r in (_rel_under(r, project) for r in read_only) if r]

    entries: list[tuple[str, str]] = []          # (relative path, "f" or "l")
    skipped: set[str] = set()
    n_files = n_bytes = 0
    for dirpath, dirnames, filenames in os.walk(project, followlinks=False):
        base = Path(dirpath)
        relbase = base.relative_to(project).as_posix()
        keep = []
        for d in dirnames:
            rel = d if relbase == "." else f"{relbase}/{d}"
            if _under(rel, closed_in):
                continue
            if guarded(rel):
                skipped.add(_topmost(rel))
                continue
            if platforms.is_link(base / d):
                entries.append((rel, "l"))       # a link to a folder stays a link, never walked through
                continue
            keep.append(d)
        dirnames[:] = keep
        for f in filenames:
            rel = f if relbase == "." else f"{relbase}/{f}"
            if _under(rel, closed_in):
                continue
            if guarded(rel):
                skipped.add(_topmost(rel))
                continue
            p = base / f
            if platforms.is_link(p):
                entries.append((rel, "l"))
                n_files += 1
            elif p.is_file():
                entries.append((rel, "f"))
                n_files += 1
                n_bytes += p.stat().st_size
    if n_files > max_files or n_bytes > max_bytes:
        raise SandboxUnavailable(f"the project is too large to stage: {n_files} files and {n_bytes} bytes are "
                                 f"above the limits of {max_files} files and {max_bytes} bytes")

    os.mkdir(copy)                               # FileExistsError when it is already there
    states: dict[str, str] = {}
    for rel, kind in sorted(entries):
        src, dst = project / rel, copy / rel
        _ensure_parents(dst, copy)
        if kind == "f":
            fd = os.open(src, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
            with os.fdopen(fd, "rb") as a, open(dst, "xb") as b:
                shutil.copyfileobj(a, b)
                mode = os.fstat(a.fileno()).st_mode
            os.chmod(dst, stat.S_IMODE(mode) & 0o777)
            mode = stat.S_IMODE(dst.lstat().st_mode) & 0o777
            states[rel] = f"f:{fsutil.sha256_file(dst)}:{1 if mode & 0o100 else 0}"
        else:
            text = platforms.read_link(src)
            try:
                platforms.make_link(dst, text)
            except OSError:
                if not platforms.WINDOWS:
                    raise
                skipped.add(rel)            # Windows lets most accounts make no such link; the worker does without it
                continue
            states[rel] = "l:" + text
    fsutil.write_json(manifest, {"project": str(project), "copy": str(copy),
                                 "closed": sorted(closed_in), "read_only": sorted(read_only_in),
                                 "files": states}, 0o600)
    return sorted(skipped)


def apply(manifest: Path, *, only=None, max_files: int = MAX_FILES, max_bytes: int = MAX_BYTES) -> dict:
    """Bring the worker's allowed changes from the copy back into the project. Compares the manifest, the copy and
    the project for every candidate, judges all of them, and only then writes: deletions first, then files, then
    links. Empty folders do not count and are not brought over. Changes over max_files or max_bytes are refused as a
    whole: a worker must not fill the project's disk."""
    manifest = Path(manifest)
    data = fsutil.read_json(manifest)
    if not isinstance(data, dict) or any(k not in data for k in _KEYS) or not isinstance(data["files"], dict):
        raise ValueError(f"{manifest} is not a staging manifest written by staging.make")
    project, copy = Path(data["project"]), Path(data["copy"])
    closed = [str(c) for c in data["closed"]]
    read_only = [str(r) for r in data["read_only"]]
    before_all: dict[str, str] = data["files"]

    candidates: set[str] = set(before_all)
    for dirpath, dirnames, filenames in os.walk(copy, followlinks=False):
        base = Path(dirpath)
        relbase = base.relative_to(copy).as_posix()
        keep = []
        for d in dirnames:
            rel = d if relbase == "." else f"{relbase}/{d}"
            if platforms.is_link(base / d):
                candidates.add(rel)              # a link is not a folder, however it leads
            else:
                keep.append(d)
        dirnames[:] = keep
        for f in filenames:
            candidates.add(f if relbase == "." else f"{relbase}/{f}")

    only_names = [o.strip("/") for o in only] if only is not None else None

    refused: list[dict] = []
    conflicts: list[str] = []
    deleted: list[str] = []
    written: list[str] = []
    links: list[str] = []
    replacing: list[tuple[str, str]] = []       # a file or link takes the place of a project folder
    for rel in sorted(candidates):
        before = before_all.get(rel)
        now_copy = _state(copy, rel)
        if now_copy == "d":
            now_copy = None                     # a folder in the copy counts as the deletion of a file or link
        if now_copy == before:
            continue
        if only_names is not None and not _under(rel, only_names):
            continue                             # thrown away, as in a disposable copy; it is no attempt
        why = _refusal(rel, now_copy, closed, read_only)
        if why:
            refused.append({"path": rel, "why": why})
            continue
        now_project = _state(project, rel)
        if now_copy is not None and now_project == now_copy:
            continue                             # somebody made the same change
        # a file or link where the project has a folder is no conflict: the folder's files are deleted first
        if now_project != before and not (now_copy is not None and now_project == "d" and now_copy.startswith(("f:", "l:"))):
            conflicts.append(rel)
            continue
        if now_copy is None:
            deleted.append(rel)
        elif now_project == "d":
            replacing.append((rel, "l" if now_copy.startswith("l:") else "f"))
        elif now_copy.startswith("l:"):
            links.append(rel)
        elif now_copy.startswith("f:"):
            written.append(rel)
        # a folder now stands where the manifest had a file: folders are not brought over

    deleted_set = set(deleted)

    def behind(rel: str) -> str | None:
        cur = project
        for part in rel.split("/")[:-1]:
            cur = cur / part
            if platforms.is_link(cur):
                if cur.relative_to(project).as_posix() not in deleted_set:
                    return "lies behind a link"
            if cur.is_file() and cur.relative_to(project).as_posix() not in deleted_set:
                return "lies behind a file"
        return None

    def judge_parents(items: list[str]) -> list[str]:
        ok = []
        for rel in items:
            why = behind(rel)
            if why:
                refused.append({"path": rel, "why": why})
            else:
                ok.append(rel)
        return ok

    deleted = judge_parents(deleted)
    deleted_set = set(deleted)                   # a deletion refused here no longer frees what lies behind it
    for rel, kind in replacing:
        base = project / rel
        below = [_rel_under(Path(dirpath) / name, project)
                 for dirpath, dirnames, filenames in os.walk(base, followlinks=False)
                 for name in dirnames + filenames]
        if any(sub not in deleted_set for sub in below):
            conflicts.append(rel)
            continue
        why = behind(rel)
        if why:
            refused.append({"path": rel, "why": why})
        elif kind == "l":
            links.append(rel)
        else:
            written.append(rel)
    written = judge_parents(written)
    links = judge_parents(links)

    size = sum((copy / rel).lstat().st_size for rel in written)
    if len(written) + len(links) > max_files or size > max_bytes:
        too_much = f"the changes are more than Atlas brings back at once ({len(written) + len(links)} files, {size} bytes)"
        refused += [{"path": rel, "why": too_much} for rel in (*deleted, *written, *links)]
        deleted, written, links = [], [], []

    for rel in deleted:                          # deletions first, then the folders they leave empty
        target = project / rel
        with contextlib.suppress(FileNotFoundError):
            os.unlink(target)
        parent = target.parent
        while parent != project:
            if platforms.is_link(parent) or not parent.is_dir() or next(os.scandir(parent), None) is not None:
                break
            side = copy / parent.relative_to(project).as_posix()
            if platforms.is_link(side) or side.is_dir():
                break                            # the copy still wants this folder
            try:
                os.rmdir(parent)
            except OSError:
                break
            parent = parent.parent

    def clear(target: Path) -> None:
        """What the project has where the worker's file or link now stands: a link, or an empty folder."""
        if not os.path.lexists(target):
            return
        if platforms.is_link(target):
            os.unlink(target)
        elif target.is_dir():
            os.rmdir(target)

    for rel in written:
        target = project / rel
        _ensure_parents(target, project)
        clear(target)
        runs = 1 if stat.S_IMODE((copy / rel).lstat().st_mode) & 0o100 else 0
        ran_before = bool(before_all.get(rel, "").endswith(":1"))
        if os.path.lexists(target):
            mode = stat.S_IMODE(target.lstat().st_mode) & 0o777
            if runs and not ran_before:
                mode |= 0o111
            elif ran_before and not runs:
                mode &= ~0o111
        else:
            mode = 0o755 if runs else 0o644
        fsutil.atomic_write(target, (copy / rel).read_bytes(), mode)

    for rel in links:
        target = project / rel
        _ensure_parents(target, project)
        clear(target)
        platforms.make_link(target, _state(copy, rel)[2:])

    return {"written": sorted(written + links), "deleted": sorted(deleted),
            "refused": sorted(refused, key=lambda item: item["path"]), "conflicts": sorted(conflicts)}
