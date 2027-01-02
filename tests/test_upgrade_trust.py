"""Tests for Atlas upgrade trust, checksum verification, archive safety and authenticity gates."""
from __future__ import annotations

import hashlib
import io
import subprocess
import tarfile
import zipfile
from pathlib import Path

import pytest

from atlas_core import upgrade_trust as ut


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def test_parse_sha256sums_strict():
    d1 = "a" * 64
    d2 = "b" * 64
    parsed = ut.parse_sha256sums(f"{d1}  atlas_core-0.5.0a3.tar.gz\n{d2} *SHA256SUMS.sig\n")
    assert parsed == {"atlas_core-0.5.0a3.tar.gz": d1, "SHA256SUMS.sig": d2}

    for bad in ("", "not-a-hash file.tgz", f"{d1} ../evil.tgz", f"{d1} a.tgz\n{d2} a.tgz"):
        with pytest.raises(ut.TrustError):
            ut.parse_sha256sums(bad)


def test_verify_checksum_passes_and_rejects_mismatch(tmp_path: Path):
    f = tmp_path / "pkg.tar.gz"
    f.write_bytes(b"atlas-bytes")
    res = ut.verify_checksum(f, _sha(b"atlas-bytes"))
    assert res["ok"] is True
    with pytest.raises(ut.TrustError) as exc:
        ut.verify_checksum(f, "0" * 64)
    assert exc.value.code == "checksum_mismatch"


def test_safe_download_enforces_origin_size_checksum_and_cleans_partials(tmp_path: Path):
    with pytest.raises(ut.TrustError) as exc:
        ut.safe_download("http://github.com/BillyMRX1/atlas/a.tar.gz", tmp_path, filename="a.tar.gz")
    assert exc.value.code == "untrusted_origin"

    with pytest.raises(ut.TrustError) as exc:
        ut.safe_download("https://attacker.example/a.tar.gz", tmp_path, filename="a.tar.gz")
    assert exc.value.code == "untrusted_origin"

    def bad_dl(url, tmp_path_file: Path, max_bytes: int, timeout: int) -> int:
        tmp_path_file.write_bytes(b"corrupt")
        return 7

    with pytest.raises(ut.TrustError) as exc:
        ut.safe_download(
            "https://github.com/BillyMRX1/atlas/releases/download/v0.5.0-alpha.3/a.tar.gz",
            tmp_path,
            filename="a.tar.gz",
            expected_sha256=_sha(b"expected"),
            downloader=bad_dl,
        )
    assert exc.value.code == "checksum_mismatch"
    assert not (tmp_path / "a.tar.gz").exists()
    assert list(tmp_path.glob(".dl-*")) == []

    def good_dl(url, tmp_path_file: Path, max_bytes: int, timeout: int) -> int:
        tmp_path_file.write_bytes(b"good")
        return 4

    out = ut.safe_download(
        "https://github.com/BillyMRX1/atlas/releases/download/v0.5.0-alpha.3/a.tar.gz",
        tmp_path,
        filename="a.tar.gz",
        expected_sha256=_sha(b"good"),
        downloader=good_dl,
    )
    assert out.read_bytes() == b"good"


@pytest.mark.parametrize("bad_name", ["../escape.txt", "/etc/passwd", "C:\\Windows\\evil.txt"])
def test_validate_archive_rejects_tar_traversal(tmp_path: Path, bad_name: str):
    arc = tmp_path / "bad.tar.gz"
    with tarfile.open(arc, "w:gz") as tar:
        info = tarfile.TarInfo(bad_name)
        data = b"x"
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    with pytest.raises(ut.TrustError) as exc:
        ut.validate_archive(arc)
    assert exc.value.code == "unsafe_archive"


def test_validate_archive_rejects_escaping_symlink_and_zip_symlink(tmp_path: Path):
    arc = tmp_path / "link.tar.gz"
    with tarfile.open(arc, "w:gz") as tar:
        info = tarfile.TarInfo("pkg/evil")
        info.type = tarfile.SYMTYPE
        info.linkname = "../../etc/passwd"
        tar.addfile(info)
    with pytest.raises(ut.TrustError) as exc:
        ut.validate_archive(arc)
    assert exc.value.code == "unsafe_archive"

    zarc = tmp_path / "link.zip"
    with zipfile.ZipFile(zarc, "w") as zf:
        zi = zipfile.ZipInfo("pkg/evil")
        zi.external_attr = 0o120777 << 16
        zf.writestr(zi, "../secret")
    with pytest.raises(ut.TrustError) as exc:
        ut.validate_archive(zarc)
    assert exc.value.code == "unsafe_archive"


def test_sha256sums_alone_never_satisfies_unattended_authenticity(tmp_path: Path):
    arc = tmp_path / "atlas_core-0.5.0a3.tar.gz"
    arc.write_bytes(b"ok")
    rel = {
        "repo": "BillyMRX1/atlas",
        "assets": {"SHA256SUMS": {"url": "https://github.com/BillyMRX1/atlas/releases/download/v0.5.0-alpha.3/SHA256SUMS"}},
        "has_sha256sums": True,
        "has_attestation_bundle": False,
    }

    def no_attestations(argv, **kw):
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="no attestations found for subject")

    report = ut.build_trust_report(
        rel,
        artifact_path=arc,
        checksum_result={"ok": True, "algorithm": "sha256"},
        verifier=lambda path, **kw: ut.verify_publisher_authenticity(path, runner=no_attestations, **kw),
    )
    assert report["publisher_authenticity"]["state"] == "unverified_sha256_only"
    assert report["publisher_authenticity"]["verified"] is False
    # Interactive manual check allowed with warning
    ut.enforce_trust_policy(report, unattended=False)
    # Unattended activation MUST fail closed
    with pytest.raises(ut.TrustError) as exc:
        ut.enforce_trust_policy(report, unattended=True)
    assert exc.value.code == "authenticity_required"


def test_verified_attestation_allows_unattended_and_failed_attestation_blocks_all(tmp_path: Path):
    arc = tmp_path / "atlas_core-0.5.0a3.tar.gz"
    arc.write_bytes(b"ok")
    rel = {"repo": "BillyMRX1/atlas", "assets": {}, "has_sha256sums": True, "has_attestation_bundle": True}

    def ok_runner(argv, **kw):
        return subprocess.CompletedProcess(argv, 0, stdout="Verification succeeded!", stderr="")

    ok_report = ut.build_trust_report(
        rel,
        artifact_path=arc,
        checksum_result={"ok": True, "algorithm": "sha256"},
        verifier=lambda path, **kw: ut.verify_publisher_authenticity(path, runner=ok_runner, **kw),
    )
    assert ok_report["publisher_authenticity"]["verified"] is True
    ut.enforce_trust_policy(ok_report, unattended=True)

    def bad_runner(argv, **kw):
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="signature mismatch")

    bad_report = ut.build_trust_report(
        rel,
        artifact_path=arc,
        checksum_result={"ok": True, "algorithm": "sha256"},
        verifier=lambda path, **kw: ut.verify_publisher_authenticity(path, runner=bad_runner, **kw),
    )
    with pytest.raises(ut.TrustError) as exc:
        ut.enforce_trust_policy(bad_report, unattended=False)
    assert exc.value.code == "authenticity_failed"


def test_download_redirect_handler_blocks_untrusted_hop_and_signer_binds_repo(tmp_path: Path):
    handler = ut._TrustedDownloadRedirectHandler()
    with pytest.raises(ut.TrustError) as exc:
        handler.redirect_request(None, None, 302, "Found", {}, "https://evil.example/payload.tar.gz")
    assert exc.value.code == "untrusted_origin"

    arc = tmp_path / "pkg.tar.gz"
    arc.write_bytes(b"ok")
    seen_argv = []

    def capture_runner(argv, **kw):
        seen_argv.extend(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="ok", stderr="")

    res = ut.verify_publisher_authenticity(arc, runner=capture_runner)
    assert res["verified"] is True
    assert "BillyMRX1/atlas/.github/workflows/release.yml" in seen_argv
    assert "--deny-self-hosted-runners" in seen_argv

    bad_repo = ut.verify_publisher_authenticity(arc, repo="attacker/atlas", runner=capture_runner)
    assert bad_repo["verified"] is False
    assert bad_repo["state"] == "failed"
