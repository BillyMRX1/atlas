"""Atomic writes, locks and digests. No network, no shell."""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Iterator

import yaml


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def sha256_file(p: Path) -> str | None:
    if p.is_symlink():
        return "symlink:" + os.readlink(p)
    if not p.is_file():
        return None
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_tree(d: Path) -> str | None:
    """Deterministic digest of a directory tree (paths + contents + symlink targets)."""
    if d.is_symlink():
        return "symlink:" + os.readlink(d)
    if not d.is_dir():
        return sha256_file(d)
    h = hashlib.sha256()
    for p in sorted(d.rglob("*")):
        rel = p.relative_to(d).as_posix()
        if p.is_symlink():
            h.update(f"L {rel} {os.readlink(p)}\n".encode())
        elif p.is_file():
            h.update(f"F {rel} {sha256_file(p)}\n".encode())
        elif p.is_dir():
            h.update(f"D {rel}\n".encode())
    return h.hexdigest()


def digest_path(p: Path) -> str | None:
    if p.is_symlink():
        return "symlink:" + os.readlink(p)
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
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


def write_json(path: Path, obj: Any, mode: int = 0o600) -> None:
    atomic_write(path, json.dumps(obj, indent=2, sort_keys=True) + "\n", mode)


def read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return default


def read_yaml(path: Path, default: Any = None) -> Any:
    try:
        text = path.read_text()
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
    """Advisory exclusive lock (fcntl) — serialises writers across CLI/MCP/GUI."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a+")
    try:
        flags = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
        fcntl.flock(fh, flags)
        yield
    finally:
        fcntl.flock(fh, fcntl.LOCK_UN)
        fh.close()
