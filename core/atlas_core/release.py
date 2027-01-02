"""Install, verify, activate and remove committed Atlas releases.

Production runs an installed, unchangeable copy of Atlas under ``paths.runtime``
(default ~/.local/share/atlas), never a development checkout:

  versions/<id>/            one installed release; all files and folders read-only
  versions/<id>/RELEASE.json
  current -> versions/<id>  a RELATIVE symlink (Unix) or a junction to the full path (Windows)
  history.json              list of {"id", "activated_at", "previous"}; newest last
  .lock

Nothing here ever touches the user's Atlas home. Subprocesses use argument lists,
timeouts and no shell; modes and deletions never travel through a symlink.
"""
from __future__ import annotations

import contextlib
import io
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import tomllib
from pathlib import Path
from typing import Any, Callable

from .events import now_iso
from .fsutil import file_lock, read_json, sha256_file, write_json
from .paths import AtlasPaths
from . import platforms
from .platforms import is_link, read_link

ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}")      # never "." or "..": ids become folder names
TMP_PREFIX = ".tmp-release-"
SCHEMA_VERSION = 1


class ReleaseError(ValueError):
    """A release operation failed; ``code`` says why (invalid, damaged, environment, ...)."""

    def __init__(self, message: str, code: str = "error"):
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------- helpers

def _ensure_dir(folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    os.chmod(folder, 0o755)


def _versions(paths: AtlasPaths) -> Path:
    return paths.runtime / "versions"


def _release_dir(paths: AtlasPaths, release_id: str) -> Path:
    return _versions(paths) / release_id


def _walk(folder: Path, exclude: frozenset[str]) -> list[Path]:
    """Entries below *folder* without following symlinks; excluded top names pruned."""
    out: list[Path] = []
    for root, dirs, files in os.walk(folder, followlinks=False):
        rp = Path(root)
        dirs[:] = sorted(d for d in dirs if d not in exclude)
        out.extend(rp / name for name in sorted(files))
        out.extend(rp / d for d in dirs if is_link(rp / d))
    return out


def _digest(folder: Path, exclude: frozenset[str]) -> dict[str, str]:
    """{relative posix path: sha256 | "link:<target>"} for real files and symlinks."""
    files: dict[str, str] = {}
    for p in _walk(folder, exclude):
        rel = p.relative_to(folder).as_posix()
        if rel == "RELEASE.json":
            continue
        if is_link(p):
            files[rel] = "link:" + read_link(p)
        elif p.is_file():
            files[rel] = sha256_file(p)
    return files


def _read_only(folder: Path) -> None:
    """Modes of real files and folders only; never through symlinks; keep executable bits."""
    for root, dirs, files in os.walk(folder, followlinks=False):
        rp = Path(root)
        for name in list(files) + list(dirs):
            p = rp / name
            if is_link(p):
                continue
            executable = bool(p.lstat().st_mode & 0o111)
            os.chmod(p, 0o555 if (p.is_dir() or executable) else 0o444)


def _writable(folder: Path) -> None:
    """Inverse of _read_only: real entries only, executable bits become 0o755."""
    for root, dirs, files in os.walk(folder, followlinks=False):
        rp = Path(root)
        for name in list(files) + list(dirs):
            p = rp / name
            if is_link(p):
                continue
            executable = bool(p.lstat().st_mode & 0o111)
            os.chmod(p, 0o755 if (p.is_dir() or executable) else 0o644)


def _discard(folder: Path) -> None:
    """Remove a temporary release folder, making it writable first."""
    if not os.path.lexists(folder):
        return
    with contextlib.suppress(OSError):
        _writable(folder)
    try:
        shutil.rmtree(folder)
    except OSError:
        pass


def _git(repo: Path, args: list[str], *, timeout: int = 120) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=timeout, encoding="utf-8")
    if proc.returncode != 0:
        raise ReleaseError((proc.stderr or proc.stdout or "git failed").strip()[-400:], code="environment")
    return proc.stdout.strip()


def _uv_sync(folder: Path) -> None:
    env = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}
    try:
        proc = subprocess.run(["uv", "sync", "--frozen", "--no-dev", "--no-install-project"], cwd=str(folder), env=env,
                              capture_output=True, text=True, timeout=600, encoding="utf-8")
    except FileNotFoundError:
        raise ReleaseError("uv is not installed", code="environment")
    except subprocess.TimeoutExpired:
        raise ReleaseError("uv sync timed out after 600 seconds", code="environment")
    if proc.returncode != 0:
        raise ReleaseError((proc.stderr or "")[-400:], code="environment")


def _export(repo: Path, commit: str, dest: Path) -> None:
    """git archive exactly *commit* (never the working tree) and unpack it safely."""
    proc = subprocess.run(["git", "-C", str(repo), "archive", "--format=tar", commit],
                          capture_output=True, timeout=300)
    if proc.returncode != 0:
        raise ReleaseError((proc.stderr or b"").decode(errors="replace").strip()[-400:], code="environment")
    with tarfile.open(fileobj=io.BytesIO(proc.stdout), mode="r:") as tar:
        tar.extractall(dest, filter="data")


def _version_of(folder: Path) -> str:
    pyproject = folder / "pyproject.toml"
    if not pyproject.is_file():
        raise ReleaseError("the committed tree has no pyproject.toml", code="invalid")
    try:
        version = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]["version"]
    except (tomllib.TOMLDecodeError, KeyError, UnicodeDecodeError) as exc:
        raise ReleaseError(f"cannot read the version from pyproject.toml: {exc}", code="invalid")
    if not isinstance(version, str) or not version:
        raise ReleaseError("pyproject.toml has no usable project version", code="invalid")
    return version


def _extract_archive(archive_path: Path, dest: Path) -> None:
    """Safely unpack a verified .tar / .tar.gz source archive, stripping one common top-level directory."""
    with tarfile.open(archive_path, mode="r:*") as tar:
        members = tar.getmembers()
        if not members:
            raise ReleaseError("source archive is empty", code="invalid")
        roots: set[str] = set()
        for m in members:
            name = m.name.lstrip("./") if m.name.startswith("./") else m.name
            if not name or name == ".":
                continue
            if name.startswith("/") or ".." in Path(name).parts:
                raise ReleaseError(f"unsafe archive entry: {m.name!r}", code="unsafe_archive")
            if m.isdev() or m.isfifo():
                raise ReleaseError(f"disallowed special file in archive: {m.name!r}", code="unsafe_archive")
            if (m.issym() or m.islnk()) and (os.path.isabs(m.linkname) or ".." in Path(m.linkname).parts):
                raise ReleaseError(f"unsafe link target in archive: {m.name!r} -> {m.linkname!r}", code="unsafe_archive")
            roots.add(name.split("/", 1)[0])
        # Extract safely using Python 3.12+ data filter
        staging = Path(tempfile.mkdtemp(prefix=".unpack-", dir=dest.parent))
        try:
            tar.extractall(staging, filter="data")
            # Strip a single top-level directory (standard for GitHub sdist/tarball)
            src_root = staging / next(iter(roots)) if len(roots) == 1 and (staging / next(iter(roots))).is_dir() else staging
            for entry in list(src_root.iterdir()):
                shutil.move(str(entry), str(dest / entry.name))
        finally:
            _discard(staging)


def _finalize_install(paths: AtlasPaths, tmp: Path, *, release_id: str, version: str,
                      commit: str | None, source_repo: str, source_ref: str | None = None,
                      archive_sha256: str | None = None,
                      build_env: Callable[[Path], None] | None = None) -> dict:
    """Build environment, check version/existing, compute digest + coverage, freeze read-only, rename into versions/."""
    versions = _versions(paths)
    (build_env or _uv_sync)(tmp)
    found_version = _version_of(tmp)
    if version and found_version != version:
        raise ReleaseError(f"archive version {found_version!r} does not match expected {version!r}", code="invalid")
    _check_id(release_id)
    candidate_files = _digest(tmp, frozenset({".venv"}))
    final = versions / release_id
    if os.path.lexists(final):
        try:
            ok = verify(paths, release_id)["ok"]
        except ReleaseError:
            ok = False
        if not ok:
            raise ReleaseError(f"release {release_id} is already installed but damaged", code="damaged")
        record = _load_record(paths, release_id)
        if archive_sha256 is not None:
            existing_sha = record.get("archive_sha256")
            if isinstance(existing_sha, str) and existing_sha and existing_sha != archive_sha256:
                raise ReleaseError(
                    f"release {release_id} is already installed with a different archive SHA-256 "
                    f"(existing {existing_sha[:12]}, candidate {archive_sha256[:12]})",
                    code="identity_mismatch",
                )
            if not existing_sha and record.get("files") != candidate_files:
                raise ReleaseError(
                    f"release {release_id} is already installed with different file contents",
                    code="identity_mismatch",
                )
        if commit and isinstance(record.get("commit"), str) and record.get("commit") and record.get("commit") != commit:
            raise ReleaseError(
                f"release {release_id} is already installed for commit {record['commit'][:12]}, not {commit[:12]}",
                code="identity_mismatch",
            )
        if source_repo and isinstance(record.get("source_repo"), str) and record.get("source_repo") and record.get("source_repo") != source_repo:
            raise ReleaseError(
                f"release {release_id} is already installed from source {record['source_repo']!r}, not {source_repo!r}",
                code="identity_mismatch",
            )
        _discard(tmp)
        return {**record, "already_installed": True}
    lock_file = tmp / "uv.lock"
    record: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "id": release_id,
        "version": found_version,
        "commit": commit,
        "installed_at": now_iso(),
        "source_repo": source_repo,
        "files": candidate_files,
        "venv_coverage": {
            "excluded": [".venv", "__pycache__"],
            "lock_sha256": sha256_file(lock_file) if lock_file.is_file() else None,
        },
    }
    if archive_sha256 is not None:
        record["archive_sha256"] = archive_sha256
    if source_ref:
        record["source_ref"] = source_ref
    write_json(tmp / "RELEASE.json", record)
    os.chmod(tmp, 0o755)
    _read_only(tmp)
    os.rename(tmp, final)
    os.chmod(final, 0o555)
    return {**record, "already_installed": False}


def install_archive(paths: AtlasPaths, archive_path: Path, *, version: str, source_ref: str,
                    source_name: str, expected_commit: str | None = None,
                    build_env: Callable[[Path], None] | None = None) -> dict:
    """Install a verified source archive (.tar.gz / .tar) as its own read-only managed release folder.

    Reuses the exact same staging, environment build, RELEASE.json recording, read-only freezing,
    and atomic rename semantics as `install()`.
    """
    if not archive_path.is_file():
        raise ReleaseError(f"archive not found: {archive_path}", code="not_found")
    if not isinstance(version, str) or not version:
        raise ReleaseError(f"invalid version: {version!r}", code="invalid")
    archive_sha256 = sha256_file(archive_path)
    suffix = (expected_commit[:12] if expected_commit and re.fullmatch(r"[0-9a-fA-F]{12,40}", expected_commit)
              else archive_sha256[:12])
    release_id = f"{version}-{suffix.lower()}"
    _check_id(release_id)
    versions = _versions(paths)
    _ensure_dir(versions)
    tmp = Path(tempfile.mkdtemp(prefix=TMP_PREFIX, dir=versions))
    try:
        _extract_archive(archive_path, tmp)
        return _finalize_install(
            paths, tmp, release_id=release_id, version=version, commit=expected_commit,
            source_repo=source_name, source_ref=source_ref, archive_sha256=archive_sha256,
            build_env=build_env,
        )
    except BaseException:
        _discard(tmp)
        raise


def history(paths: AtlasPaths) -> list[dict]:
    """Return activation history entries (newest last), never mutating disk."""
    data = read_json(paths.runtime / "history.json", [])
    if not isinstance(data, list):
        return []
    return [entry for entry in data if isinstance(entry, dict)]


def verify_coverage(paths: AtlasPaths, release_id: str) -> dict:
    """Describe exactly what release.verify covers and what it excludes for *release_id*."""
    _check_id(release_id)
    folder = _release_dir(paths, release_id)
    if is_link(folder) or not folder.is_dir():
        raise ReleaseError(f"release {release_id} is not installed", code="not_found")
    record = _load_record(paths, release_id)
    lock_file = folder / "uv.lock"
    vc = record.get("venv_coverage") if isinstance(record.get("venv_coverage"), dict) else {}
    recorded_lock = vc.get("lock_sha256")
    actual_lock = sha256_file(lock_file) if lock_file.is_file() else None
    return {
        "id": release_id,
        "covered": "committed_tree_files",
        "excluded": [".venv", "__pycache__"],
        "file_count": len(record.get("files") or {}),
        "venv_present": (folder / ".venv").is_dir(),
        "venv_verified": False,
        "venv_note": "release.verify checks committed/archive source files and uv.lock hash only; individual packages inside .venv are not hashed.",
        "uv_lock_present": lock_file.is_file(),
        "uv_lock_recorded_sha256": recorded_lock,
        "uv_lock_actual_sha256": actual_lock,
        "uv_lock_matches": (recorded_lock == actual_lock) if (recorded_lock and actual_lock) else None,
    }


def _check_id(release_id: str) -> None:
    if not isinstance(release_id, str) or not ID_RE.fullmatch(release_id):
        raise ReleaseError(f"invalid release id: {release_id!r}", code="invalid")


def _load_record(paths: AtlasPaths, release_id: str) -> dict[str, Any]:
    record = read_json(_release_dir(paths, release_id) / "RELEASE.json")
    if not isinstance(record, dict):
        raise ReleaseError(f"release {release_id} is not installed", code="not_found")
    return record


# ---------------------------------------------------------------- public API

def install(paths: AtlasPaths, repo: Path, ref: str = "HEAD", *,
            build_env: Callable[[Path], None] | None = None) -> dict:
    """Install the commit *ref* of *repo* as its own read-only release folder.

    Only committed content is exported; uncommitted files are never installed.
    Returns the RELEASE.json record (plus "already_installed").
    """
    if not isinstance(ref, str) or not ref or ref.startswith("-"):
        raise ReleaseError(f"invalid ref: {ref!r}", code="invalid")
    versions = _versions(paths)
    _ensure_dir(versions)
    try:
        commit = _git(repo, ["rev-parse", "--verify", f"{ref}^{{commit}}"])
    except ReleaseError:
        try:
            _git(repo, ["rev-parse", "--git-dir"])
        except ReleaseError:
            raise ReleaseError(f"{repo} is not a git repository; a managed release needs a git clone (or install the package instead)", code="not_a_repository")
        if ref == "HEAD":
            raise ReleaseError(f"{repo} has no commit yet", code="not_found")
        raise ReleaseError(f"ref not found: {ref}", code="not_found")

    tmp = Path(tempfile.mkdtemp(prefix=TMP_PREFIX, dir=versions))
    try:
        _export(repo, commit, tmp)
        (build_env or _uv_sync)(tmp)
        version = _version_of(tmp)
        release_id = f"{version}-{commit[:12]}"
        _check_id(release_id)
        final = versions / release_id
        if os.path.lexists(final):
            try:
                ok = verify(paths, release_id)["ok"]
            except ReleaseError:
                ok = False
            if not ok:
                raise ReleaseError(f"release {release_id} is already installed but damaged", code="damaged")
            record = _load_record(paths, release_id)
            _discard(tmp)
            return {**record, "already_installed": True}
        record = {
            "schema_version": SCHEMA_VERSION,
            "id": release_id,
            "version": version,
            "commit": commit,
            "installed_at": now_iso(),
            "source_repo": Path(repo).name,
            "files": _digest(tmp, frozenset({".venv"})),
        }
        write_json(tmp / "RELEASE.json", record)
        os.chmod(tmp, 0o755)
        _read_only(tmp)
        os.rename(tmp, final)
        os.chmod(final, 0o555)
        return {**record, "already_installed": False}
    except BaseException:
        _discard(tmp)
        raise


def verify(paths: AtlasPaths, release_id: str) -> dict:
    """Compare an installed release against its RELEASE.json record."""
    _check_id(release_id)
    folder = _release_dir(paths, release_id)
    if is_link(folder) or not folder.is_dir():
        raise ReleaseError(f"release {release_id} is not installed", code="not_found")
    record = _load_record(paths, release_id)
    expected = record.get("files")
    expected = expected if isinstance(expected, dict) else {}
    actual = _digest(folder, frozenset({".venv", "__pycache__"}))
    changed = sorted(rel for rel in expected if rel in actual and actual[rel] != expected[rel])
    missing = sorted(set(expected) - set(actual))
    added = sorted(set(actual) - set(expected))
    return {"id": release_id, "ok": not (changed or missing or added),
            "changed": changed, "missing": missing, "added": added}


def installed(paths: AtlasPaths) -> list[dict]:
    """Records without "files", plus "active": bool, sorted by installed_at."""
    versions = _versions(paths)
    if not versions.is_dir():
        return []
    current = active(paths)
    out: list[dict] = []
    for entry in versions.iterdir():
        if not entry.is_dir() or is_link(entry) or entry.name.startswith(TMP_PREFIX):
            continue
        record = read_json(entry / "RELEASE.json")
        if not isinstance(record, dict):
            continue
        record.pop("files", None)
        record["active"] = entry.name == current
        out.append(record)
    out.sort(key=lambda rec: str(rec.get("installed_at", "")))
    return out


def active(paths: AtlasPaths) -> str | None:
    """The release id current points at, or None when nothing is activated."""
    current = paths.runtime / "current"
    if is_link(current):
        return Path(read_link(current)).name
    return None


def _remove_link(p: Path) -> None:
    """Remove one link and never what it leads to: a junction goes by os.rmdir, a symlink by os.unlink."""
    if os.path.isjunction(p):
        os.rmdir(p)
    else:
        os.unlink(p)


def _switch(paths: AtlasPaths, folder: Path) -> str | None:
    """Point `current` at *folder* on Windows, where it is a junction and os.replace cannot replace it.

    Leftover links of interrupted switches are removed first; a switch that died between its two
    renames (current gone, a `.previous.*.tmp` link left) is repaired before anything else.
    Returns the id that was active before this switch, or None.
    """
    runtime = paths.runtime
    current = runtime / "current"
    if not os.path.lexists(current):
        for old in sorted(runtime.glob(".previous.*.tmp")):
            if is_link(old):
                os.rename(old, current)
                break
    for name in (".previous.*.tmp", ".current.*.tmp"):
        for p in sorted(runtime.glob(name)):
            if is_link(p):
                _remove_link(p)
    previous = active(paths)
    tmp = runtime / f".current.{os.getpid()}.tmp"
    platforms.make_link(tmp, str(folder))
    old = runtime / f".previous.{os.getpid()}.tmp"
    had_current = os.path.lexists(current)
    if had_current:
        os.rename(current, old)
    try:
        os.rename(tmp, current)
    except OSError as exc:
        if had_current:
            os.rename(old, current)
        raise ReleaseError(f"cannot point current at the release: {exc}", code="environment")
    if had_current:
        _remove_link(old)
    return previous


def activate(paths: AtlasPaths, release_id: str) -> dict:
    """Point `current` at *release_id* atomically and append to history.json."""
    _check_id(release_id)
    _ensure_dir(paths.runtime)
    with file_lock(paths.runtime / ".lock"):
        folder = _release_dir(paths, release_id)
        if is_link(folder) or not folder.is_dir():
            raise ReleaseError(f"release {release_id} is not installed", code="not_found")
        if not verify(paths, release_id)["ok"]:
            raise ReleaseError(f"release {release_id} does not verify", code="damaged")
        current = paths.runtime / "current"
        if os.path.lexists(current) and not is_link(current):
            raise ReleaseError(f"{current} exists and is not a symbolic link", code="conflict")
        if platforms.WINDOWS:
            previous = _switch(paths, folder)             # a junction: two renames, never os.replace
        else:
            previous = active(paths)
            tmp = paths.runtime / f".current.{os.getpid()}.tmp"
            if os.path.lexists(tmp):
                os.unlink(tmp)
            platforms.make_link(tmp, f"versions/{release_id}")
            os.replace(tmp, current)
        history = read_json(paths.runtime / "history.json", [])
        if not isinstance(history, list):
            history = []
        history.append({"id": release_id, "activated_at": now_iso(), "previous": previous})
        write_json(paths.runtime / "history.json", history)
        return {"id": release_id, "previous": previous}


def rollback(paths: AtlasPaths) -> dict:
    """Activate the release that was active before the current one (skipping removed ones)."""
    current = active(paths)
    history = read_json(paths.runtime / "history.json", [])
    if not isinstance(history, list):
        history = []
    for entry in reversed(history):
        if not isinstance(entry, dict):
            continue
        candidate = entry.get("id")
        if candidate == current:
            continue
        try:
            _check_id(candidate)
        except ReleaseError:
            continue
        folder = _release_dir(paths, candidate)
        if is_link(folder) or not folder.is_dir():
            continue
        return activate(paths, candidate)
    raise ReleaseError("there is no previous release to roll back to", code="no_previous")


def remove(paths: AtlasPaths, release_id: str) -> None:
    """Delete one non-active release folder (writable first, nothing else)."""
    _check_id(release_id)
    with file_lock(paths.runtime / ".lock"):             # not while another process activates it
        if release_id == active(paths):
            raise ReleaseError(f"release {release_id} is active", code="active")
        folder = _release_dir(paths, release_id)
        if is_link(folder) or not folder.is_dir():
            raise ReleaseError(f"release {release_id} is not installed", code="not_found")
        os.chmod(folder, 0o755)
        _writable(folder)
        shutil.rmtree(folder)
