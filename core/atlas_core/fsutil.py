"""Atomic writes, locks and digests. No network, no shell."""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Iterator

import yaml
from . import platforms
from .platforms import is_link, read_link


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def sha256_file(p: Path) -> str | None:
    if is_link(p):
        return "symlink:" + read_link(p)
    if not p.is_file():
        return None
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_tree(d: Path, skip: tuple[str, ...] = ()) -> str | None:
    """Deterministic digest of a directory tree (paths + contents + symlink targets). `skip`: file names that do not count."""
    if is_link(d):
        return "symlink:" + read_link(d)
    if not d.is_dir():
        return sha256_file(d)
    h = hashlib.sha256()
    for p in sorted(d.rglob("*"), key=lambda p: p.relative_to(d).parts):     # Windows would sort paths without regard to case
        if p.name in skip:
            continue
        rel = p.relative_to(d).as_posix()
        if is_link(p):
            h.update(f"L {rel} {read_link(p)}\n".encode())
        elif p.is_file():
            h.update(f"F {rel} {sha256_file(p)}\n".encode())
        elif p.is_dir():
            h.update(f"D {rel}\n".encode())
    return h.hexdigest()


def same_but_line_endings(a: Path, b: Path) -> bool:
    """Whether two folders differ in nothing but CRLF against LF in text files."""
    def content(d: Path) -> dict[str, bytes | str]:
        return {p.relative_to(d).as_posix(): read_link(p) if is_link(p) else p.read_bytes().replace(b"\r\n", b"\n")
                for p in d.rglob("*") if is_link(p) or p.is_file()}
    try:
        return a.is_dir() and b.is_dir() and content(a) == content(b)
    except OSError:
        return False


def digest_path(p: Path) -> str | None:
    if is_link(p):
        return "symlink:" + read_link(p)
    if p.is_dir():
        return "tree:" + (sha256_tree(p) or "")
    return sha256_file(p)


def atomic_write(path: Path, data: bytes | str, mode: int = 0o644) -> None:
    if isinstance(data, str):
        data = data.encode()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        platforms.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


def write_json(path: Path, obj: Any, mode: int = 0o600) -> None:
    atomic_write(path, json.dumps(obj, indent=2, sort_keys=True) + "\n", mode)


def read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def read_yaml(path: Path, default: Any = None) -> Any:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return default
    data = parse_yaml(text, path)
    return default if data is None else data


def parse_yaml(text: str, where: Path | str) -> Any:
    """safe_load whose error names the file and the line."""
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        raise ValueError(f"{where} is not valid YAML" + (f" (line {mark.line + 1}: {getattr(e, 'problem', None) or 'syntax error'})" if mark else "")) from e


def dump_yaml(obj: Any) -> str:
    return yaml.safe_dump(obj, sort_keys=False, allow_unicode=True)


@contextlib.contextmanager
def file_lock(path: Path, blocking: bool = True) -> Iterator[None]:
    """Advisory exclusive lock — serialises writers across CLI/MCP/GUI."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a+", encoding="utf-8", newline="\n")
    try:
        with platforms.locked(fh, blocking=blocking):
            yield
    finally:
        fh.close()
