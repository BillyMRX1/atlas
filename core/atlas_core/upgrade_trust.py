"""Trust, integrity, authenticity and archive safety checks for Atlas upgrades.

Distinguishes five separate properties:
  1. origin                     (trusted HTTPS host and exact official repository)
  2. download_integrity         (SHA-256 verification against SHA256SUMS / pinned digest)
  3. publisher_authenticity     (cryptographic provenance such as GitHub Artifact Attestation / Sigstore)
  4. release_authorization      (non-draft, channel, no downgrade, no breaking migration without approval)
  5. installed_and_dependency   (release.verify coverage including honest .venv exclusion note)

A SHA256SUMS file fetched from the same GitHub release proves transfer integrity,
NOT independent publisher authenticity. Unattended activation fails closed unless
publisher authenticity is cryptographically verified.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Callable

from .fsutil import sha256_file
from .upgrade_versions import TRUSTED_REPO, is_trusted_download_url

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
MAX_DOWNLOAD_BYTES = 200 * 1024 * 1024
MAX_ARCHIVE_FILES = 20_000
MAX_UNCOMPRESSED_BYTES = 500 * 1024 * 1024
DEFAULT_SIGNER_WORKFLOW = ".github/workflows/release.yml"


class TrustError(ValueError):
    """Raised when an upgrade trust, integrity or safety check fails."""

    def __init__(self, message: str, code: str = "trust_failed", report: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.report = report


def parse_sha256sums(text: str) -> dict[str, str]:
    """Strictly parse a SHA256SUMS file into ``{filename: lowercase_sha256}``.

    Rejects malformed lines, duplicate filenames, invalid hex lengths, and path separators.
    """
    out: dict[str, str] = {}
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) != 2:
            raise TrustError(f"malformed SHA256SUMS line {lineno}: expected '<sha256> <filename>'", code="invalid_checksum_file")
        digest, name = parts[0].lower(), parts[1].lstrip("*")
        if not _SHA256_RE.fullmatch(digest):
            raise TrustError(f"invalid SHA-256 digest on line {lineno}", code="invalid_checksum_file")
        if "/" in name or "\\" in name or name in ("", ".", ".."):
            raise TrustError(f"unsafe filename in SHA256SUMS line {lineno}: {name!r}", code="invalid_checksum_file")
        if name in out:
            raise TrustError(f"duplicate filename in SHA256SUMS: {name!r}", code="invalid_checksum_file")
        out[name] = digest
    if not out:
        raise TrustError("SHA256SUMS is empty", code="invalid_checksum_file")
    return out


def verify_checksum(file_path: Path, expected_sha256: str) -> dict[str, Any]:
    """Compare a local file's SHA-256 against *expected_sha256*."""
    expected = expected_sha256.strip().lower()
    if not _SHA256_RE.fullmatch(expected):
        raise TrustError("expected checksum is not a valid 64-character hex SHA-256", code="invalid_checksum")
    if not file_path.is_file():
        raise TrustError(f"downloaded artifact missing: {file_path.name}", code="artifact_missing")
    actual = sha256_file(file_path)
    if actual != expected:
        raise TrustError(
            f"checksum mismatch for {file_path.name}: expected {expected}, got {actual}",
            code="checksum_mismatch",
        )
    return {"ok": True, "algorithm": "sha256", "expected": expected, "actual": actual}


class _TrustedDownloadRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Validate every HTTP redirect hop stays on an approved HTTPS download host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not is_trusted_download_url(newurl):
            raise TrustError(f"download redirected to untrusted origin: {newurl}", code="untrusted_origin")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def safe_download(
    url: str,
    dest_dir: Path,
    *,
    filename: str,
    expected_sha256: str | None = None,
    max_bytes: int = MAX_DOWNLOAD_BYTES,
    timeout: int = 60,
    downloader: Callable[[str, Path, int, int], int] | None = None,
) -> Path:
    """Download an artifact from a trusted HTTPS origin, enforcing size and checksum before atomic commit."""
    if not is_trusted_download_url(url):
        raise TrustError(f"untrusted download origin: {url}", code="untrusted_origin")
    if "/" in filename or "\\" in filename or filename in ("", ".", ".."):
        raise TrustError(f"unsafe target filename: {filename!r}", code="invalid_filename")
    dest_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".dl-", dir=dest_dir)
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        if downloader is not None:
            size = downloader(url, tmp, max_bytes, timeout)
            if size > max_bytes:
                raise TrustError(f"download exceeds size limit ({max_bytes} bytes)", code="download_too_large")
        else:
            req = urllib.request.Request(url, headers={"User-Agent": "atlas-updater"}, method="GET")
            opener = urllib.request.build_opener(_TrustedDownloadRedirectHandler())
            total = 0
            try:
                with opener.open(req, timeout=timeout) as resp, open(tmp, "wb") as out_f:
                    if not is_trusted_download_url(resp.geturl()):
                        raise TrustError(f"download redirected to untrusted origin: {resp.geturl()}", code="untrusted_origin")
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > max_bytes:
                            raise TrustError(f"download exceeds size limit ({max_bytes} bytes)", code="download_too_large")
                        out_f.write(chunk)
            except TrustError:
                raise
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                raise TrustError(f"download failed for {filename}: {exc}", code="download_failed") from exc
        if expected_sha256 is not None:
            verify_checksum(tmp, expected_sha256)
        final = dest_dir / filename
        os.replace(tmp, final)
        return final
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _check_entry_name(name: str) -> None:
    if "\x00" in name:
        raise TrustError("archive entry contains NUL byte", code="unsafe_archive")
    if name.startswith("/") or name.startswith("\\") or re.match(r"^[A-Za-z]:", name):
        raise TrustError(f"archive entry uses absolute path: {name!r}", code="unsafe_archive")
    parts = Path(name.replace("\\", "/")).parts
    if ".." in parts:
        raise TrustError(f"archive entry traverses parent directory: {name!r}", code="unsafe_archive")


def validate_archive(
    archive_path: Path,
    *,
    max_files: int = MAX_ARCHIVE_FILES,
    max_uncompressed_bytes: int = MAX_UNCOMPRESSED_BYTES,
) -> dict[str, Any]:
    """Inspect a .tar.gz, .tar or .zip archive before extraction to prevent traversal, link escapes and bombs."""
    if not archive_path.is_file():
        raise TrustError(f"archive does not exist: {archive_path}", code="artifact_missing")
    total_size = 0
    count = 0
    suffix = archive_path.name.lower()
    if suffix.endswith(".zip"):
        try:
            with zipfile.ZipFile(archive_path, "r") as zf:
                for info in zf.infolist():
                    count += 1
                    if count > max_files:
                        raise TrustError(f"archive exceeds file count limit ({max_files})", code="unsafe_archive")
                    _check_entry_name(info.filename)
                    # Reject symlinks encoded in POSIX external_attr
                    mode = (info.external_attr >> 16) & 0o170000
                    if mode == 0o120000:
                        raise TrustError(f"zip archive contains symlink: {info.filename!r}", code="unsafe_archive")
                    total_size += info.file_size
                    if total_size > max_uncompressed_bytes:
                        raise TrustError(f"archive exceeds uncompressed size limit ({max_uncompressed_bytes})", code="unsafe_archive")
        except (zipfile.BadZipFile, OSError) as exc:
            raise TrustError(f"corrupt zip archive: {exc}", code="corrupt_archive") from exc
    elif suffix.endswith((".tar.gz", ".tgz", ".tar")):
        try:
            with tarfile.open(archive_path, mode="r:*") as tar:
                for m in tar.getmembers():
                    count += 1
                    if count > max_files:
                        raise TrustError(f"archive exceeds file count limit ({max_files})", code="unsafe_archive")
                    _check_entry_name(m.name)
                    if m.isdev() or m.isfifo():
                        raise TrustError(f"archive contains special device/FIFO: {m.name!r}", code="unsafe_archive")
                    if m.issym() or m.islnk():
                        if m.linkname.startswith("/") or ".." in Path(m.linkname.replace("\\", "/")).parts:
                            raise TrustError(f"archive contains escaping link: {m.name!r} -> {m.linkname!r}", code="unsafe_archive")
                    total_size += max(0, m.size)
                    if total_size > max_uncompressed_bytes:
                        raise TrustError(f"archive exceeds uncompressed size limit ({max_uncompressed_bytes})", code="unsafe_archive")
        except (tarfile.TarError, OSError) as exc:
            raise TrustError(f"corrupt tar archive: {exc}", code="corrupt_archive") from exc
    else:
        raise TrustError(f"unsupported archive format: {archive_path.name}", code="corrupt_archive")
    return {"ok": True, "files": count, "uncompressed_bytes": total_size}


def verify_publisher_authenticity(
    artifact_path: Path | None,
    *,
    repo: str = TRUSTED_REPO,
    signer_workflow: str = DEFAULT_SIGNER_WORKFLOW,
    has_attestation_bundle: bool = False,
    runner: Callable[..., subprocess.CompletedProcess] | None = None,
) -> dict[str, Any]:
    """Check independent cryptographic provenance (e.g. GitHub Artifact Attestations / Sigstore).

    When no attestation exists or `gh` is unavailable, returns ``unverified_sha256_only``
    (or ``unverified_no_attestation``) so unattended activation fails closed.
    """
    if artifact_path is None or not artifact_path.is_file():
        return {
            "state": "not_checked",
            "verified": False,
            "mechanism": "github_artifact_attestations_sigstore",
            "detail": (
                "No local artifact inspected yet. SHA256SUMS proves transfer integrity only; "
                "cryptographic provenance is verified per downloaded artifact via `gh attestation verify` "
                "(GitHub Artifact Attestations / Sigstore) before unattended activation."
            ),
        }
    gh = shutil.which("gh")
    if runner is None and not has_attestation_bundle and gh is None:
        return {
            "state": "unverified_sha256_only",
            "verified": False,
            "mechanism": "none",
            "detail": (
                "SHA256SUMS proves download integrity from the same release, not independent publisher "
                "authenticity. No cryptographic attestation or `gh` verifier is available."
            ),
        }
    if gh is None and runner is None:
        return {
            "state": "unverified_no_verifier",
            "verified": False,
            "mechanism": "github_artifact_attestations_sigstore",
            "detail": "Attestation bundle present but `gh` CLI is not installed to verify Sigstore provenance.",
        }
    run_fn = runner or subprocess.run
    if repo != TRUSTED_REPO:
        return {
            "state": "failed",
            "verified": False,
            "mechanism": "github_artifact_attestations_sigstore",
            "detail": f"Refused attestation check for untrusted repository {repo!r}; expected {TRUSTED_REPO!r}.",
        }
    argv = [
        gh or "gh",
        "attestation",
        "verify",
        str(artifact_path),
        "--repo",
        repo,
        "--signer-workflow",
        f"{repo}/{signer_workflow}",
        "--deny-self-hosted-runners",
    ]
    try:
        res = run_fn(argv, capture_output=True, text=True, timeout=30, encoding="utf-8")
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            "state": "verification_error",
            "verified": False,
            "mechanism": "github_artifact_attestations_sigstore",
            "detail": f"Attestation verification failed to run: {exc}",
        }
    if res.returncode == 0:
        return {
            "state": "verified",
            "verified": True,
            "mechanism": "github_artifact_attestations_sigstore",
            "detail": f"Verified GitHub/Sigstore build provenance for {repo} ({signer_workflow}).",
        }
    stderr = (res.stderr or res.stdout or "").strip()
    if "no attestations found" in stderr.lower() or "404" in stderr:
        return {
            "state": "unverified_sha256_only",
            "verified": False,
            "mechanism": "none",
            "detail": (
                "No GitHub Artifact Attestation exists for this release yet. SHA256SUMS downloaded "
                "from the same release is NOT sufficient proof of publisher authenticity."
            ),
        }
    return {
        "state": "failed",
        "verified": False,
        "mechanism": "github_artifact_attestations_sigstore",
        "detail": f"Cryptographic provenance check failed: {stderr[:300]}",
    }


def build_trust_report(
    release: dict[str, Any],
    *,
    artifact_path: Path | None = None,
    checksum_result: dict[str, Any] | None = None,
    installed_coverage: dict[str, Any] | None = None,
    authorization_ok: bool = True,
    authorization_detail: str = "release matches channel and version policy",
    verifier: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Assemble the five-dimension trust report for a candidate release."""
    repo = str(release.get("repo") or "")
    origin_ok = repo == TRUSTED_REPO and all(
        is_trusted_download_url(a.get("url", "")) for a in (release.get("assets") or {}).values()
    )
    auth_fn = verifier or verify_publisher_authenticity
    publisher = auth_fn(
        artifact_path,
        repo=repo or TRUSTED_REPO,
        has_attestation_bundle=bool(release.get("has_attestation_bundle")),
    )
    return {
        "origin": {
            "ok": origin_ok,
            "repo": repo,
            "expected_repo": TRUSTED_REPO,
            "detail": "official HTTPS GitHub repository" if origin_ok else f"untrusted repository origin: {repo!r}",
        },
        "download_integrity": (
            checksum_result
            if checksum_result is not None
            else {
                "ok": None,
                "has_sha256sums": bool(release.get("has_sha256sums")),
                "detail": "SHA256SUMS available; checksum verified after download" if release.get("has_sha256sums") else "SHA256SUMS asset missing from release",
            }
        ),
        "publisher_authenticity": publisher,
        "release_authorization": {
            "ok": authorization_ok,
            "detail": authorization_detail,
        },
        "installed_and_dependency_integrity": installed_coverage or {
            "covered": "committed_tree_files",
            "excluded": [".venv", "__pycache__"],
            "venv_verified": False,
            "detail": "release.verify validates source files and uv.lock digest; .venv packages are not individually hashed.",
        },
    }


def enforce_trust_policy(report: dict[str, Any], *, unattended: bool) -> None:
    """Fail closed on any broken integrity/origin check, and on missing authenticity when unattended."""
    if not report["origin"]["ok"]:
        raise TrustError(report["origin"]["detail"], code="untrusted_origin", report=report)
    if not report["release_authorization"]["ok"]:
        raise TrustError(report["release_authorization"]["detail"], code="release_unauthorized", report=report)
    di = report["download_integrity"]
    if di.get("ok") is False:
        raise TrustError(di.get("detail") or "download integrity verification failed", code="checksum_mismatch", report=report)
    pub = report["publisher_authenticity"]
    if pub.get("state") == "failed":
        raise TrustError(pub.get("detail") or "publisher authenticity verification failed", code="authenticity_failed", report=report)
    if unattended and (pub.get("state") != "verified" or not pub.get("verified")):
        raise TrustError(
            "Unattended activation is disabled until releases carry verified cryptographic publisher "
            f"authenticity (current state: {pub.get('state')}). Use manual `atlas upgrade` instead.",
            code="authenticity_required",
            report=report,
        )
