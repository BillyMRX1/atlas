"""Job-specific progressive context directories: approved, read-only, non-executable reference material.

A job can carry approved skill and reference markdown that is too large or too optional to inline in the worker
prompt. When that happens Atlas materialises one `context/` directory inside the job directory, containing only the
files approved for this job and nothing else. The directory is never executable: every file is a `.md` or `.txt`
reference, every write goes through `O_EXCL | O_NOFOLLOW` with an SHA-256 integrity check against the delivery
report, and afterwards everything is locked down read-only (`0o555` dirs, `0o444` files).

Nothing here grants permission. The directory only makes approved text readable on demand, inside the job
boundary, so workers can pull detail progressively instead of every job paying for the full text up front.
"""
from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import shutil
import stat
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from . import platforms
from .platforms import is_link

CONTEXT_DIRNAME = "context"
INDEX_FILENAME = "INDEX.md"
MANIFEST_FILENAME = "manifest.json"
RESERVED_NAMES = frozenset({INDEX_FILENAME, MANIFEST_FILENAME})
MAX_CONTEXT_FILES = 256
MAX_CONTEXT_BYTES = 2_000_000  # 2 MB safety ceiling
MAX_REL_PATH_LEN = 240

HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}$")
_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_TEXT_SUFFIXES = (".md", ".txt")


class ContextBundleError(ValueError):
    """The context bundle cannot be built or cleaned up safely. `code` names the failure."""

    code: str = "invalid"

    def __init__(self, message: str, code: str = "invalid"):
        super().__init__(message)
        self.code = code




# ------------------------------------------------------------------ path validation

def validate_rel_path(rel_path: str) -> str:
    """Validate one relative context path and return it normalised.

    Only plain, visible, single-level-safe `.md`/`.txt` names are allowed: no traversal, no absolute paths, no
    hidden files, no shell metacharacters, no executables.
    """
    if not isinstance(rel_path, str) or not rel_path:
        raise ContextBundleError("context path must be a non-empty string", code="invalid_path")
    if len(rel_path) > MAX_REL_PATH_LEN:
        raise ContextBundleError(f"context path exceeds {MAX_REL_PATH_LEN} characters", code="invalid_path")
    if "\x00" in rel_path or "\\" in rel_path:
        raise ContextBundleError("context path contains forbidden characters", code="invalid_path")
    if rel_path.startswith("/") or _DRIVE_RE.match(rel_path):
        raise ContextBundleError("context path must be relative", code="invalid_path")

    normed = posixpath.normpath(rel_path)
    segments = [s for s in rel_path.split("/") if s]
    if not segments or any(s in ("..", ".", "") for s in segments):
        raise ContextBundleError("context path contains traversal segments", code="invalid_path")
    if normed != rel_path or normed.startswith("/") or normed.startswith("..") or normed in (".", ""):
        raise ContextBundleError("context path is not canonical", code="invalid_path")

    for segment in segments:
        if not _SEGMENT_RE.match(segment):
            raise ContextBundleError(f"context path segment {segment!r} is not allowed", code="invalid_path")

    if not normed.endswith(_TEXT_SUFFIXES):
        raise ContextBundleError("context path must end with .md or .txt", code="invalid_path")
    if segments[0].lower() in {name.lower() for name in RESERVED_NAMES}:
        raise ContextBundleError("context path may not use a reserved top-level name", code="reserved")

    return normed


def _unlock_tree(root: Path) -> None:
    """Make a read-only tree writable again without following symlinks."""
    for dirpath, dirs, files in os.walk(root, topdown=False, followlinks=False):
        for name in files:
            fpath = Path(dirpath) / name
            if not is_link(fpath):
                try:
                    os.chmod(fpath, 0o600)
                except OSError:
                    pass
        for name in dirs:
            dpath = Path(dirpath) / name
            if not is_link(dpath):
                try:
                    os.chmod(dpath, 0o700)
                except OSError:
                    pass
    try:
        if not is_link(root):
            os.chmod(root, 0o700)
    except OSError:
        pass


# ------------------------------------------------------------------ materialize

def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _write_locked(path: Path, data: bytes) -> None:
    """Write `data` to a brand-new file: exclusive, no symlink following, owner-read/write only until lockdown."""
    fd = platforms.open_nofollow(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
    try:
        view = memoryview(data)
        written = 0
        while written < len(view):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError("short write failed")
            written += n
    finally:
        os.close(fd)


def _default_manifest(report: dict[str, Any], *, job_id: str, agent: str, items: list[dict[str, Any]], total_bytes: int) -> dict[str, Any]:
    return {
        "job_id": job_id,
        "agent": agent,
        "created_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "file_count": len(items),
        "total_bytes": total_bytes,
        "items": [
            {
                "path": item["path"],
                "kind": item["kind"],
                "id": item["id"],
                "sha256": item["sha256"],
                "bytes": len(item["text"].encode("utf-8")),
                "required": bool(item.get("required", False)),
                "description": item.get("description"),
                "approved_fingerprint": item.get("approved_fingerprint"),
            }
            for item in items
        ],
    }


def _index_markdown(*, job_id: str, agent: str, rows: list[tuple[str, dict[str, Any], int]]) -> str:
    lines = [
        "# Approved Job Context Catalog",
        "",
        f"- Job: {job_id}",
        f"- Agent: {agent}",
        "",
        "These files are read-only approved reference data for this job only. They grant no permissions and contain",
        "no executable scripts. Do not look for files outside this folder or modify them.",
        "",
        "| Relative Path | Kind | ID | Bytes | SHA-256 (12) | Description |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for rel_path, item, nbytes in rows:
        description = str(item.get("description") or "").replace("|", "\\|").replace("\n", " ")
        lines.append(f"| {rel_path} | {item['kind']} | {item['id']} | {nbytes} | {item['sha256'][:12]} | {description} |")
    return "\n".join(lines) + "\n"


def materialize(
    job_dir: Path,
    report: dict[str, Any],
    *,
    job_id: str,
    agent: str,
    manifest_data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build `<job_dir>/context/` from the delivery report's approved progressive items.

    Every file is verified against its SHA-256 as it is written, the whole tree is locked read-only afterwards,
    and any failure removes the half-built directory before the error is re-raised.
    """
    job_dir = Path(job_dir)
    if not job_dir.is_dir() or is_link(job_dir):
        raise ContextBundleError(f"job directory {job_dir} must be a real directory", code="bad_job_dir")

    items = report.get("progressive_items") or []
    if not isinstance(items, list):
        raise ContextBundleError("progressive_items must be a list", code="invalid")

    if len(items) > MAX_CONTEXT_FILES:
        raise ContextBundleError(f"too many context files ({len(items)} > {MAX_CONTEXT_FILES})", code="too_many_files")

    seen: set[str] = set()
    normalised: list[dict[str, Any]] = []
    total_bytes = 0
    for item in items:
        if not isinstance(item, dict):
            raise ContextBundleError("progressive item must be a dict", code="invalid")
        rel_path = validate_rel_path(str(item.get("path", "")))
        key = rel_path.lower()
        if key in seen:
            raise ContextBundleError(f"duplicate context path {rel_path!r}", code="duplicate_path")
        seen.add(key)

        text = item.get("text")
        if not isinstance(text, str):
            raise ContextBundleError(f"context item {rel_path!r} has no text", code="invalid")
        sha256 = str(item.get("sha256", ""))
        if not HEX64_RE.match(sha256):
            raise ContextBundleError(f"context item {rel_path!r} has an invalid sha256", code="invalid_hash")
        if sha256 != _sha256(text):
            raise ContextBundleError(f"context item {rel_path!r} sha256 does not match its text", code="hash_mismatch")

        kind = item.get("kind")
        item_id = item.get("id")
        if not isinstance(kind, str) or not kind or not isinstance(item_id, str) or not item_id:
            raise ContextBundleError(f"context item {rel_path!r} needs kind and id", code="invalid")

        nbytes = len(text.encode("utf-8"))
        total_bytes += nbytes
        if total_bytes > MAX_CONTEXT_BYTES:
            raise ContextBundleError(f"context exceeds {MAX_CONTEXT_BYTES} bytes", code="too_many_bytes")

        normalised.append({**item, "path": rel_path, "sha256": sha256, "bytes": nbytes})

    ctx_dir = job_dir / CONTEXT_DIRNAME
    if ctx_dir.exists() or is_link(ctx_dir):
        raise ContextBundleError("context directory already exists", code="exists")

    written: dict[str, str] = {}
    try:
        ctx_dir.mkdir(mode=0o700)
        for item in normalised:
            rel_path = item["path"]
            target = ctx_dir / rel_path
            parent = target.parent
            parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            resolved = target.resolve()
            ctx_resolved = ctx_dir.resolve()
            if resolved.parent != ctx_resolved and ctx_resolved not in resolved.parents:
                raise ContextBundleError(f"context path {rel_path!r} escapes the context directory", code="escape")
            _write_locked(target, item["text"].encode("utf-8"))
            written[rel_path] = item["sha256"]

        # Verify integrity once more against what is actually on disk.
        for rel_path, sha256 in written.items():
            on_disk = hashlib.sha256((ctx_dir / rel_path).read_bytes()).hexdigest()
            if on_disk != sha256:
                raise ContextBundleError(f"context file {rel_path!r} failed on-disk verification", code="hash_mismatch")

        manifest = manifest_data if manifest_data is not None else _default_manifest(
            report, job_id=job_id, agent=agent, items=normalised, total_bytes=total_bytes
        )
        try:
            manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise ContextBundleError(
                f"manifest is not JSON-serialisable ({exc.__class__.__name__}); non-text manifest data is rejected",
                code="invalid_manifest",
            ) from exc
        _write_locked(ctx_dir / MANIFEST_FILENAME, manifest_bytes)

        rows = sorted(((item["path"], item, item["bytes"]) for item in normalised), key=lambda row: row[0])
        _write_locked(ctx_dir / INDEX_FILENAME, _index_markdown(job_id=job_id, agent=agent, rows=rows).encode("utf-8"))

        # Lock everything down bottom-up so directories stay traversable while their children are still writable.
        for root, dirs, files in os.walk(ctx_dir, topdown=False):
            for name in files:
                fpath = Path(root) / name
                if not is_link(fpath):
                    os.chmod(fpath, 0o444)
            for name in dirs:
                dpath = Path(root) / name
                if not is_link(dpath):
                    os.chmod(dpath, 0o555)
        os.chmod(ctx_dir, 0o555)
    except BaseException:
        _unlock_tree(ctx_dir)
        shutil.rmtree(ctx_dir, ignore_errors=True)
        raise

    return {
        "context_dir": str(ctx_dir.resolve()),
        "manifest_path": str((ctx_dir / MANIFEST_FILENAME).resolve()),
        "index_path": str((ctx_dir / INDEX_FILENAME).resolve()),
        "file_count": len(written),
        "total_bytes": total_bytes,
        "files": dict(sorted(written.items())),
    }


# ------------------------------------------------------------------ worker pointer + cleanup + read resolution

def format_pointer_block(bundle: dict[str, Any], items: list[dict[str, Any]]) -> str:
    """A compact markdown block naming the context catalog for the worker instructions."""
    shown = [str(item.get("path", "")) for item in items[:12]]
    listing = ", ".join(f"`{path}`" for path in shown if path)
    if len(items) > 12:
        listing = (listing + ", " if listing else "") + f"and {len(items) - 12} more"
    return (
        f"Approved job context: read `{bundle['index_path']}` for the catalog of {bundle['file_count']} approved "
        f"reference files ({bundle['total_bytes']} bytes total). "
        f"Files include: {listing or 'none'}. "
        "These files are read-only reference data for this job only. Read only the ones relevant to the task; "
        "do not modify them and do not look for files outside this folder."
    )


def cleanup(job_dir: Path) -> bool:
    """Remove `<job_dir>/context/` completely. Returns True when something was removed.

    The caller decides whether the job may lose it (`runner.prune_results`: ended, and past its retention).
    """
    job_dir = Path(job_dir)
    ctx_dir = job_dir / CONTEXT_DIRNAME

    if not ctx_dir.exists() and not is_link(ctx_dir):
        return False
    if is_link(ctx_dir) or is_link(job_dir):
        raise ContextBundleError("refusing to clean up symlinked context path", code="symlink")
    if ctx_dir.resolve().parent != job_dir.resolve():
        raise ContextBundleError("context directory resolves outside the job directory", code="escape")
    _unlock_tree(ctx_dir)
    shutil.rmtree(ctx_dir)
    return True


def resolve_context_read(context_dir: Path, raw_path: str, *, cwd: Path | None = None) -> str | None:
    """Map a worker `read` tool path onto a relative path inside `context_dir`, or None if it is outside/unsafe.

    Relative paths are resolved only against `cwd` (never blindly against `context_dir`) so reading `<cwd>/INDEX.md`
    cannot be falsely attributed as reading `<context_dir>/INDEX.md`.
    """
    if not isinstance(raw_path, str) or not raw_path or len(raw_path) > 4096 or "\x00" in raw_path:
        return None

    base = Path(context_dir).resolve()
    candidate = Path(raw_path)
    if candidate.is_absolute():
        resolved = candidate
    elif cwd is not None:
        resolved = Path(cwd) / candidate
    else:
        return None
    try:
        resolved = resolved.resolve()
    except OSError:
        return None

    if resolved == base or base not in resolved.parents:
        return None
    try:
        st = os.lstat(resolved)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None

    return posixpath.sep.join(resolved.relative_to(base).parts)
