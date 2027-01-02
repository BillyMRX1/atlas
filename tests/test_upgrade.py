"""End-to-end tests for Atlas transactional self-upgrade, rollback, recovery and policy guards."""
from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from atlas_core import (
    changes,
    coordination,
    fsutil,
    home,
    platforms,
    release,
    upgrade,
    upgrade_plan,
)
from atlas_core.errors import AtlasError
from atlas_core.paths import AtlasPaths


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _make_source_tarball(
    version: str,
    *,
    home_schema: int = 1,
    marker: str = "a",
    broken_bin: bool = False,
    doctor_script: str | None = None,
) -> bytes:
    """Create a valid minimal Windows/Unix-compatible Atlas source archive (.tar.gz)."""
    repo_root = Path(__file__).resolve().parents[1]
    buf = io.BytesIO()
    prefix = f"atlas_core-{version}"
    if broken_bin:
        bin_sh = "#!/bin/sh\nexit 1\n"
        bin_cmd = "@echo off\r\nexit /b 1\r\n"
    elif doctor_script is not None:
        bin_sh = (
            "#!/bin/sh\n"
            'if [ "$1" = "--json" ] && [ "$2" = "version" ]; then\n'
            f'  printf \'{{"version": "{version}", "source": "%s"}}\\n\' "$(dirname "$0")/.."\n'
            "  exit 0\n"
            "fi\n"
            f"{doctor_script}\n"
        )
        bin_cmd = (
            "@echo off\r\n"
            f'if "%1"=="--json" if "%2"=="version" echo {{"version":"{version}"}}\r\n'
            "exit /b 0\r\n"
        )
    else:
        bin_sh = (
            "#!/bin/sh\n"
            'if [ "$1" = "--json" ] && [ "$2" = "version" ]; then\n'
            f'  printf \'{{"version": "{version}", "source": "%s"}}\\n\' "$(dirname "$0")/.."\n'
            "  exit 0\n"
            "fi\n"
            'if [ "$3" = "--json" ] && [ "$4" = "doctor" ] && [ "$5" = "--system" ]; then\n'
            '  printf \'[{"check": "platform", "state": "ok", "detail": "ok"}, {"check": "home", "state": "ok", "detail": "ok"}]\\n\'\n'
            "  exit 0\n"
            "fi\n"
            "exit 0\n"
        )
        bin_cmd = (
            "@echo off\r\n"
            f'if "%1"=="--json" if "%2"=="version" (\r\n  echo {{"version":"{version}"}}\r\n  exit /b 0\r\n)\r\n'
            'if "%3"=="--json" if "%4"=="doctor" if "%5"=="--system" (\r\n'
            '  echo [{"check":"platform","state":"ok","detail":"ok"},{"check":"home","state":"ok","detail":"ok"}]\r\n'
            "  exit /b 0\r\n)\r\n"
            "exit /b 0\r\n"
        )
    files = {
        f"{prefix}/pyproject.toml": f'[project]\nname = "atlas-core"\nversion = "{version}"\n'.encode("utf-8"),
        f"{prefix}/core/atlas_core/__init__.py": f'__version__ = "{version}"\n'.encode("utf-8"),
        f"{prefix}/core/atlas_core/home.py": f"HOME_SCHEMA = {home_schema}\n".encode("utf-8"),
        f"{prefix}/uv.lock": f"version = 1\n# marker={marker}\n".encode("utf-8"),
        f"{prefix}/bin/atlas": bin_sh.encode("utf-8"),
        f"{prefix}/bin/atlas.cmd": bin_cmd.encode("utf-8"),
        f"{prefix}/defaults/policy.yaml": (repo_root / "defaults" / "policy.yaml").read_bytes(),
        f"{prefix}/schemas/policy.schema.json": (repo_root / "schemas" / "policy.schema.json").read_bytes(),
        f"{prefix}/schemas/scheduler.schema.json": (repo_root / "schemas" / "scheduler.schema.json").read_bytes(),
        f"{prefix}/schemas/scheduler-store.sql": (repo_root / "schemas" / "scheduler-store.sql").read_bytes(),
    }
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o755 if name.endswith("bin/atlas") else 0o644
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _fake_build_env(folder: Path) -> None:
    (folder / ".venv").mkdir(exist_ok=True)
    (folder / ".venv" / "pyvenv.cfg").write_text("home = fake\n", encoding="utf-8")


def _make_managed_env(tmp_path: Path, monkeypatch, current_version: str = "0.5.0a1"):
    """Build an isolated managed_runtime + initialized Atlas home inside tmp_path."""
    base = tmp_path.resolve()
    rt = base / "runtime"
    root = base / "atlas-home"
    user_home = base / "user"
    user_home.mkdir(exist_ok=True)
    monkeypatch.setenv("ATLAS_RUNTIME_DIR", str(rt))
    monkeypatch.setenv("ATLAS_HOME", str(root))
    monkeypatch.setenv("ATLAS_TARGET_HOME", str(user_home))
    monkeypatch.setenv("ATLAS_COORDINATION_DIR", str(base / "coord"))
    monkeypatch.setattr(upgrade, "PACKAGED", False)
    monkeypatch.setattr(upgrade, "__version__", current_version)

    tar_bytes = _make_source_tarball(current_version)
    arc = base / f"atlas_core-{current_version}.tar.gz"
    arc.write_bytes(tar_bytes)
    tmp_paths = AtlasPaths(root=root, home=user_home, source=base / "bootstrap")
    home.init(tmp_paths)
    rec = release.install_archive(
        tmp_paths, arc, version=current_version, source_ref=f"v{current_version}",
        source_name="BillyMRX1/atlas", build_env=_fake_build_env,
    )
    release.activate(tmp_paths, rec["id"])
    managed_src = rt / "versions" / rec["id"]
    paths = AtlasPaths(root=root, home=user_home, source=managed_src)
    marker = root / "agents" / "keep-me.txt"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("precious-user-agent-data\n", encoding="utf-8")
    return paths, rec["id"], marker


def _mock_release_transport(
    version: str = "0.5.0a3",
    tag: str = "v0.5.0-alpha.3",
    *,
    prerelease: bool = True,
    home_schema: int = 1,
    corrupt_checksum: bool = False,
    include_sums: bool = True,
    doctor_script: str | None = None,
    commit: str = "16753901a945aeb7289551f8d8a8be4411a27bcb",
    tag_commit: str | None = None,
):
    tar_bytes = _make_source_tarball(version, home_schema=home_schema, doctor_script=doctor_script)
    tar_name = f"atlas_core-{version}.tar.gz"
    tar_url = f"https://github.com/BillyMRX1/atlas/releases/download/{tag}/{tar_name}"
    sums_url = f"https://github.com/BillyMRX1/atlas/releases/download/{tag}/SHA256SUMS"
    digest = ("0" * 64) if corrupt_checksum else _sha(tar_bytes)
    sums_bytes = f"{digest}  {tar_name}\n".encode("utf-8")
    assets = [{"name": tar_name, "browser_download_url": tar_url, "size": len(tar_bytes)}]
    if include_sums:
        assets.append({"name": "SHA256SUMS", "browser_download_url": sums_url, "size": len(sums_bytes)})
    payload = [{
        "tag_name": tag,
        "name": f"Atlas {tag}",
        "draft": False,
        "prerelease": prerelease,
        "published_at": "2027-01-02T00:00:00Z",
        "target_commitish": commit,
        "body": "Release notes.",
        "html_url": f"https://github.com/BillyMRX1/atlas/releases/tag/{tag}",
        "assets": assets,
    }]
    resolved = tag_commit or commit

    def fetcher(url, headers, timeout):
        if "/git/ref/tags/" in url:
            return 200, {}, json.dumps({"object": {"type": "commit", "sha": resolved}}).encode("utf-8")
        return 200, {}, json.dumps(payload).encode("utf-8")

    def downloader(url, dest: Path, max_bytes: int, timeout: int) -> int:
        data = sums_bytes if url == sums_url else tar_bytes
        dest.write_bytes(data)
        return len(data)

    return fetcher, downloader


def _unverified_auth(*args, **kwargs):
    return {"state": "unverified_sha256_only", "verified": False, "mechanism": "none", "detail": "sha256 only"}


def test_full_transactional_upgrade_preserves_user_data_and_previous_release(tmp_path: Path, monkeypatch):
    paths, prev_id, marker = _make_managed_env(tmp_path, monkeypatch, "0.5.0a1")
    fetcher, downloader = _mock_release_transport("0.5.0a3", "v0.5.0-alpha.3")
    res = upgrade.perform_upgrade(
        paths, channel="preview", fetcher=fetcher, downloader=downloader,
        build_env=_fake_build_env, verifier=_unverified_auth,
        confirm_activation=lambda rid: True,
    )
    assert res["state"] == "production_verified"
    assert res["status"] == "upgraded"
    assert res["previous_id"] == prev_id
    assert res["health_check"]["status"] == "healthy"
    assert release.active(paths) == res["release_id"]
    assert (paths.runtime / "versions" / prev_id).is_dir()
    assert marker.read_text(encoding="utf-8") == "precious-user-agent-data\n"
    assert res["coverage"]["venv_verified"] is False
    assert ".venv" in res["coverage"]["excluded"]


@pytest.mark.skipif(platforms.WINDOWS, reason="POSIX shell mock script")
@pytest.mark.parametrize(
    "doc_script,expected_status",
    [
        ("exit 4", "failed"),
        ("printf '[]\\n'; exit 0", "inconclusive"),
        ('printf \'{"state":"problem"}\\n\'; exit 0', "inconclusive"),
        ('printf \'[{"check":"platform","state":"ok"}]\\n\'; exit 0', "incomplete"),
    ],
)
def test_real_default_health_check_rejects_bad_doctor_outputs_and_rolls_back(
    tmp_path: Path, monkeypatch, doc_script: str, expected_status: str
):
    paths, prev_id, _ = _make_managed_env(tmp_path, monkeypatch, "0.5.0a1")
    fetcher, downloader = _mock_release_transport("0.5.0a3", "v0.5.0-alpha.3", doctor_script=doc_script)
    res = upgrade.perform_upgrade(
        paths, channel="preview", fetcher=fetcher, downloader=downloader,
        build_env=_fake_build_env, verifier=_unverified_auth,
        confirm_activation=lambda rid: True,
    )
    assert res["state"] == "rolled_back"
    assert res["health_check"]["ok"] is False
    assert res["health_check"]["status"] == expected_status
    assert release.active(paths) == prev_id


def test_failed_health_check_auto_rolls_back_and_suppresses_failed_release(tmp_path: Path, monkeypatch):
    paths, prev_id, marker = _make_managed_env(tmp_path, monkeypatch, "0.5.0a1")
    fetcher, downloader = _mock_release_transport("0.5.0a3", "v0.5.0-alpha.3")
    res = upgrade.perform_upgrade(
        paths, channel="preview", fetcher=fetcher, downloader=downloader,
        build_env=_fake_build_env, verifier=_unverified_auth,
        health_check=lambda p, rid, ver: (
            {"ok": True, "status": "healthy", "checks": [{"check": "restored", "ok": True}]}
            if rid == prev_id
            else {"ok": False, "status": "failed", "checks": [{"check": "smoke", "ok": False}]}
        ),
        confirm_activation=lambda rid: True,
    )
    assert res["state"] == "rolled_back"
    assert res["restored_release_id"] == prev_id
    assert release.active(paths) == prev_id
    assert marker.read_text(encoding="utf-8") == "precious-user-agent-data\n"

    chk = upgrade.check_for_updates(paths, channel="preview", fetcher=fetcher, verifier=_unverified_auth)
    assert chk["status"] == "blocked_failed_release"
    chk_retry = upgrade.check_for_updates(paths, channel="preview", fetcher=fetcher, retry_failed=True, verifier=_unverified_auth)
    assert chk_retry["status"] == "update_available"


def test_failed_rollback_reports_critical_recovery_instructions(tmp_path: Path, monkeypatch):
    paths, prev_id, _ = _make_managed_env(tmp_path, monkeypatch, "0.5.0a1")
    fetcher, downloader = _mock_release_transport("0.5.0a3", "v0.5.0-alpha.3")
    real_activate = release.activate

    def fail_on_rollback(p, rid):
        if rid == prev_id:
            raise release.ReleaseError("simulated rollback failure", code="environment")
        return real_activate(p, rid)

    monkeypatch.setattr(release, "activate", fail_on_rollback)
    with pytest.raises(AtlasError) as exc:
        upgrade.perform_upgrade(
            paths, channel="preview", fetcher=fetcher, downloader=downloader,
            build_env=_fake_build_env, verifier=_unverified_auth,
            health_check=lambda p, rid, ver: {"ok": False},
            confirm_activation=lambda rid: True,
        )
    assert exc.value.code == "rollback_failed"
    assert "recover.py" in str(exc.value)


def test_upgrade_rejects_bad_checksum_missing_sums_tag_mismatch_disk_damaged_and_schema(tmp_path: Path, monkeypatch):
    paths, prev_id, _ = _make_managed_env(tmp_path, monkeypatch, "0.5.0a1")

    # Bad checksum
    f_bad, d_bad = _mock_release_transport("0.5.0a3", corrupt_checksum=True)
    with pytest.raises(AtlasError) as exc:
        upgrade.perform_upgrade(paths, channel="preview", fetcher=f_bad, downloader=d_bad,
                                build_env=_fake_build_env, confirm_activation=lambda rid: True)
    assert exc.value.code == "checksum_mismatch"
    assert release.active(paths) == prev_id

    # Missing SHA256SUMS refused by default
    f_nosums, d_nosums = _mock_release_transport("0.5.0a3", include_sums=False)
    with pytest.raises(AtlasError) as exc:
        upgrade.perform_upgrade(paths, channel="preview", fetcher=f_nosums, downloader=d_nosums,
                                build_env=_fake_build_env, verifier=_unverified_auth,
                                confirm_activation=lambda rid: True)
    assert exc.value.code == "checksum_missing"

    # Tag commit != target_commitish refused
    f_mismatch, d_mismatch = _mock_release_transport(
        "0.5.0a3",
        commit="16753901a945aeb7289551f8d8a8be4411a27bcb",
        tag_commit="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    )
    with pytest.raises(AtlasError) as exc:
        upgrade.perform_upgrade(paths, channel="preview", fetcher=f_mismatch, downloader=d_mismatch,
                                build_env=_fake_build_env, verifier=_unverified_auth,
                                confirm_activation=lambda rid: True)
    assert exc.value.code == "identity_mismatch"

    # Incompatible home_schema
    f_mig, d_mig = _mock_release_transport("0.5.0a3", home_schema=99)
    with pytest.raises(AtlasError) as exc:
        upgrade.perform_upgrade(paths, channel="preview", fetcher=f_mig, downloader=d_mig,
                                build_env=_fake_build_env, verifier=_unverified_auth,
                                confirm_activation=lambda rid: True)
    assert exc.value.code == "migration_required"
    assert release.active(paths) == prev_id

    # Insufficient disk space
    f_ok, d_ok = _mock_release_transport("0.5.0a3")
    with pytest.raises(AtlasError) as exc:
        upgrade.perform_upgrade(paths, channel="preview", fetcher=f_ok, downloader=d_ok,
                                build_env=_fake_build_env, min_disk_bytes=10**18,
                                confirm_activation=lambda rid: True)
    assert exc.value.code == "insufficient_disk_space"

    # Damaged active runtime
    active_dir = paths.runtime / "versions" / prev_id
    os.chmod(active_dir, 0o755)
    target = active_dir / "uv.lock"
    os.chmod(target, 0o644)
    target.write_text("tampered\n", encoding="utf-8")
    with pytest.raises(AtlasError) as exc:
        upgrade.perform_upgrade(paths, channel="preview", fetcher=f_ok, downloader=d_ok,
                                build_env=_fake_build_env, confirm_activation=lambda rid: True)
    assert exc.value.code == "damaged_runtime"


def test_install_archive_rejects_identity_mismatch(tmp_path: Path, monkeypatch):
    paths, _, _ = _make_managed_env(tmp_path, monkeypatch, "0.5.0a1")
    arc1 = tmp_path / "arc1.tar.gz"
    arc2 = tmp_path / "arc2.tar.gz"
    arc1.write_bytes(_make_source_tarball("0.5.0a3", marker="orig"))
    arc2.write_bytes(_make_source_tarball("0.5.0a3", marker="tampered"))
    commit = "16753901a945aeb7289551f8d8a8be4411a27bcb"
    rec1 = release.install_archive(paths, arc1, version="0.5.0a3", source_ref="v0.5.0-alpha.3",
                                   source_name="BillyMRX1/atlas", expected_commit=commit, build_env=_fake_build_env)
    assert rec1["already_installed"] is False
    # Exact same archive is idempotent
    rec_same = release.install_archive(paths, arc1, version="0.5.0a3", source_ref="v0.5.0-alpha.3",
                                       source_name="BillyMRX1/atlas", expected_commit=commit, build_env=_fake_build_env)
    assert rec_same["already_installed"] is True
    # Different archive with same commit/version MUST fail with identity_mismatch
    with pytest.raises(release.ReleaseError) as exc:
        release.install_archive(paths, arc2, version="0.5.0a3", source_ref="v0.5.0-alpha.3",
                                source_name="BillyMRX1/atlas", expected_commit=commit, build_env=_fake_build_env)
    assert exc.value.code == "identity_mismatch"


def test_check_idle_catches_starting_unreadable_project_lock_and_maintenance_gate(tmp_path: Path, monkeypatch):
    from atlas_core import runner
    from atlas_core.sched import admission, host as sched_host

    paths, prev_id, _ = _make_managed_env(tmp_path, monkeypatch, "0.5.0a1")
    paths.jobs.mkdir(parents=True, exist_ok=True)

    # Starting job (canonical ACTIVE state)
    jf = paths.jobs / "j_starting01.json"
    fsutil.write_json(jf, {"job_id": "j_starting01", "status": "starting"})
    idle = upgrade.check_idle(paths)
    assert idle["idle"] is False
    assert idle["active_jobs"] == 1
    jf.unlink()

    # Unreadable job record fails closed
    bad_jf = paths.jobs / "j_corrupt.json"
    bad_jf.write_text("{not valid json", encoding="utf-8")
    idle_bad = upgrade.check_idle(paths)
    assert idle_bad["idle"] is False
    assert idle_bad["unreadable_jobs"] == 1
    assert idle_bad["unknown_activity"]
    bad_jf.unlink()

    # Active cross-home project lock blocks idle
    proj_dir = tmp_path / "proj"
    proj_dir.mkdir()
    held = coordination.lock_project(proj_dir, label="writer", owner="other-home")
    assert held is not None
    try:
        idle_proj = upgrade.check_idle(paths)
        assert idle_proj["idle"] is False
        assert any("project lock active" in r for r in idle_proj["reasons"])
    finally:
        coordination.unlock_project(held)

    # Maintenance gate blocks runner.start() and scheduler Admission.decide()
    coordination.acquire_maintenance_gate(reason="test upgrade", by="test")
    try:
        with pytest.raises(AtlasError) as exc:
            runner.start(paths, task="hi", cwd=str(proj_dir), provider="nonexistent")
        assert exc.value.code == "upgrade_in_progress"

        paths.scheduler.mkdir(parents=True, exist_ok=True)
        with sched_host.open_store(paths) as store:
            adm = admission.Admission(paths, store)
            dec = adm.decide({"id": "x1", "definition": {"work": [{"id": "s1", "kind": "command", "command": "noop"}]}, "created_at": 1})
            assert dec.action == "wait"
            assert dec.state == "waiting_resources"
            assert "maintenance" in dec.reason.lower()
    finally:
        coordination.release_maintenance_gate(by="test")

    # Concurrent upgrade lock held
    lock_path = paths.runtime / "upgrade" / "upgrade.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    f_ok, d_ok = _mock_release_transport("0.5.0a3")
    with fsutil.file_lock(lock_path, blocking=False):
        with pytest.raises(AtlasError) as exc:
            upgrade.perform_upgrade(
                paths, channel="preview", fetcher=f_ok, downloader=d_ok,
                build_env=_fake_build_env, confirm_activation=lambda rid: True,
            )
        assert exc.value.code == "upgrade_in_progress"
    assert release.active(paths) == prev_id


def test_interrupted_verifying_recovery_and_lock_coordination(tmp_path: Path, monkeypatch):
    paths, prev_id, _ = _make_managed_env(tmp_path, monkeypatch, "0.5.0a1")
    # Stage a HEALTHY candidate (passes `--json version`), activate it, interrupt in 'verifying'
    arc = tmp_path / "atlas_core-0.5.0a3.tar.gz"
    arc.write_bytes(_make_source_tarball("0.5.0a3"))
    cand = release.install_archive(
        paths, arc, version="0.5.0a3", source_ref="v0.5.0-alpha.3",
        source_name="BillyMRX1/atlas", build_env=_fake_build_env,
    )
    release.activate(paths, cand["id"])
    tx_file = paths.runtime / "upgrade" / "transaction.json"
    tx_file.parent.mkdir(parents=True, exist_ok=True)
    fsutil.write_json(tx_file, {
        "state": "verifying",
        "previous_id": prev_id,
        "candidate_id": cand["id"],
        "candidate_version": "0.5.0a3",
    })
    wrapper = upgrade_plan.write_recovery_wrapper(paths)

    # While upgrade.lock is held, recover.py MUST stand down without disturbing the upgrade
    lock_path = paths.runtime / "upgrade" / "upgrade.lock"
    with fsutil.file_lock(lock_path, blocking=False):
        proc_busy = subprocess.run([sys.executable, "-I", str(wrapper)], capture_output=True, text=True, timeout=30)
        assert proc_busy.returncode == 0
        out_busy = json.loads(proc_busy.stdout)
        assert out_busy["recovered"] is False
        assert out_busy["state"] == "upgrade_in_progress"
        assert release.active(paths) == cand["id"]

    # Once lock is released, recover.py rolls back even though candidate passes `--json version`
    proc = subprocess.run([sys.executable, "-I", str(wrapper)], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0
    out = json.loads(proc.stdout)
    assert out["recovered"] is True
    assert out["state"] == "recovered_externally"
    assert out["restored"] == prev_id
    assert release.active(paths) == prev_id
    assert fsutil.read_json(tx_file)["state"] == "recovered_externally"

    # Idempotent second run
    proc2 = subprocess.run([sys.executable, "-I", str(wrapper)], capture_output=True, text=True, timeout=30)
    assert proc2.returncode == 0
    assert json.loads(proc2.stdout)["recovered"] is False

    # Atlas's own recover_upgrade on leftover staging dir + activating tx
    stale_tmp = paths.runtime / "versions" / f"{release.TMP_PREFIX}leftover"
    stale_tmp.mkdir(parents=True, exist_ok=True)
    fsutil.write_json(tx_file, {"state": "activating", "previous_id": prev_id, "candidate_id": cand["id"], "candidate_version": "0.5.0a3"})
    rec = upgrade.recover_upgrade(paths)
    assert rec["recovered"] is True
    assert rec["restored_id"] == prev_id
    assert not stale_tmp.exists()


def test_running_scheduler_without_hooks_is_truthfully_blocked_or_deferred(tmp_path: Path, monkeypatch):
    from atlas_core.sched import daemon as sched_daemon

    paths, prev_id, _ = _make_managed_env(tmp_path, monkeypatch, "0.5.0a1")
    monkeypatch.setattr(sched_daemon, "status", lambda p: {"running": True, "pid": 99999, "source": str(p.runtime / "versions" / "0.1.0-4563a1a6e910")})
    f_ok, d_ok = _mock_release_transport("0.5.0a3", "v0.5.0-alpha.3")
    res = upgrade.perform_upgrade(
        paths, channel="preview", fetcher=f_ok, downloader=d_ok,
        build_env=_fake_build_env, verifier=_unverified_auth,
        confirm_activation=lambda rid: True,
    )
    assert res["state"] in ("blocked", "deferred")
    assert release.active(paths) == prev_id


def test_auto_defaults_disabled_no_network_and_worker_cannot_modify(tmp_path: Path, monkeypatch):
    import shutil
    paths, _, _ = _make_managed_env(tmp_path, monkeypatch, "0.5.0a1")
    monkeypatch.setattr(shutil, "which", lambda name: None)
    st = upgrade.auto_status(paths)
    assert st["preference_enabled"] is False
    assert st["owner_authorized"] is False
    assert st["timer_registered"] is False
    assert st["timer_healthy"] is False
    assert st["publisher_verification_available"] is False
    assert st["unattended_eligible"] is False
    assert st["unattended_ready"] is False
    assert "last_check" in st and "last_upgrade" in st

    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/gh" if name == "gh" else None)
    st_gh = upgrade.auto_status(paths)
    assert st_gh["publisher_verification_available"] is True
    assert st_gh["unattended_eligible"] is False

    called = []
    res = upgrade.run_auto_tick(paths, fetcher=lambda *a, **k: called.append(1))
    assert res["action"] == "noop"
    assert res["network_called"] is False
    assert called == []

    monkeypatch.setenv("ATLAS_DELEGATION_DEPTH", "1")
    for fn in (
        lambda: upgrade.perform_upgrade(paths),
        lambda: upgrade.rollback_upgrade(paths),
        lambda: upgrade.recover_upgrade(paths),
        lambda: upgrade.stage_auto_enable(paths),
        lambda: upgrade.disable_auto(paths),
        lambda: upgrade.run_auto_tick(paths),
    ):
        with pytest.raises(AtlasError) as exc:
            fn()
        assert exc.value.code == "forbidden"


def test_auto_enable_stages_recover_py_reports_9_dimensions_and_honest_disable(tmp_path: Path, monkeypatch):
    paths, prev_id, marker = _make_managed_env(tmp_path, monkeypatch, "0.5.0a1")
    plan = upgrade.stage_auto_enable(paths, channel="preview", interval_hours=6, auto_apply=True)
    assert plan["requires_owner_approval"] is True
    with pytest.raises(changes.ApprovalRequired):
        changes.apply(paths, plan["id"], channel="mcp", reviewed_id=plan["id"])
    changes.apply(paths, plan["id"], channel="cli-tty", reviewed_id=plan["id"])

    st = upgrade.auto_status(paths)
    assert st["preference_enabled"] is True
    assert st["owner_authorized"] is True
    assert st["recovery_helper"]["exists"] is True
    assert st["timer_registered"] is False
    assert st["operational"] is False
    assert st["unattended_eligible"] is False

    # Unattended activation blocked when publisher authenticity is only SHA256SUMS
    fetcher, downloader = _mock_release_transport("0.5.0a3", "v0.5.0-alpha.3")
    blocked = upgrade.run_auto_tick(
        paths, fetcher=fetcher, downloader=downloader,
        build_env=_fake_build_env, verifier=_unverified_auth,
    )
    assert blocked["action"] == "blocked"
    assert blocked["code"] == "authenticity_required"
    assert release.active(paths) == prev_id

    # Tampering with policy.json invalidates the grant
    pf = paths.state / "upgrade" / "policy.json"
    tampered = json.loads(pf.read_text(encoding="utf-8"))
    tampered["channel"] = "stable"
    pf.write_text(json.dumps(tampered), encoding="utf-8")
    assert upgrade.grant_status(paths)["state"] == "digest_mismatch"
    assert upgrade.run_auto_tick(paths, fetcher=fetcher)["action"] == "blocked"

    # Disable reports failure honestly when OS unregister fails
    plist = paths.home / "Library" / "LaunchAgents" / "local.atlas.upgrade.plist"
    plist.parent.mkdir(parents=True, exist_ok=True)
    plist.write_text("dummy", encoding="utf-8")
    monkeypatch.setattr(upgrade_plan.platforms, "NAME", "macos")

    def fail_run(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="permission denied")

    dis_fail = upgrade.disable_auto(paths, run_cmd=fail_run)
    assert dis_fail["ok"] is False
    assert dis_fail["verified_removed"] is False
    assert plist.exists()

    def ok_run(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    dis_ok = upgrade.disable_auto(paths, run_cmd=ok_run)
    assert dis_ok["ok"] is True
    assert dis_ok["verified_removed"] is True
    assert dis_ok["grant_revoked"] is True
    assert not plist.exists()
    assert marker.read_text(encoding="utf-8") == "precious-user-agent-data\n"


def test_install_method_detection_and_never_silently_converts(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(upgrade, "PACKAGED", False)
    paths = AtlasPaths(root=tmp_path / "h", home=tmp_path / "u", source=tmp_path / "checkout")
    info = upgrade.detect_installation(paths)
    assert info["method"] == "source_checkout"
    assert info["self_upgrade_supported"] is False
    with pytest.raises(AtlasError) as exc:
        upgrade.perform_upgrade(paths)
    assert exc.value.code == "unsupported_install_method"

    for sys_name in ("macos", "linux", "windows"):
        p = upgrade_plan.auto_schedule_plan(sys_name, "/opt/recover.py", "/opt/python", "/home/u/.atlas", "/home/u", interval_hours=6)
        assert p["system"] == sys_name
        assert p["interval_hours"] == 6
        assert p["content"]


def test_detect_installation_classifies_uv_tool_installer_venv_and_pipx(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(upgrade, "PACKAGED", True)
    paths = AtlasPaths(root=tmp_path / "h", home=tmp_path / "u", source=tmp_path / "pkg")

    uv_prefix = tmp_path / "share" / "uv" / "tools" / "atlas-core"
    uv_prefix.mkdir(parents=True)
    monkeypatch.setattr(upgrade.sys, "prefix", str(uv_prefix))
    info_uv = upgrade.detect_installation(paths)
    assert info_uv["method"] == "uv_tool"
    assert info_uv["self_upgrade_supported"] is False
    assert any("uv tool install" in line for line in info_uv["manual_instructions"])

    venv_prefix = tmp_path / "atlas-app"
    venv_prefix.mkdir(parents=True)
    (venv_prefix / "installed-by-atlas-install-py").write_text("marker\n", encoding="utf-8")
    monkeypatch.setattr(upgrade.sys, "prefix", str(venv_prefix))
    info_venv = upgrade.detect_installation(paths)
    assert info_venv["method"] == "installer_venv"
    assert info_venv["self_upgrade_supported"] is False
    assert any("install.sh" in line for line in info_venv["manual_instructions"])

    pipx_prefix = tmp_path / "share" / "pipx" / "venvs" / "atlas-core"
    pipx_prefix.mkdir(parents=True)
    monkeypatch.setattr(upgrade.sys, "prefix", str(pipx_prefix))
    info_pipx = upgrade.detect_installation(paths)
    assert info_pipx["method"] == "pipx"
    assert info_pipx["self_upgrade_supported"] is False
    assert any("pipx install" in line for line in info_pipx["manual_instructions"])


def test_scheduler_idle_detection_service_restart_and_runtime_version_consistency(tmp_path: Path, monkeypatch):
    from atlas_core.sched import daemon as sched_daemon, host as sched_host

    paths, prev_id, _ = _make_managed_env(tmp_path, monkeypatch, "0.5.0a1")
    paths.scheduler.mkdir(parents=True, exist_ok=True)
    with sched_host.open_store(paths) as store:
        store.fire(
            "demo-sched",
            "fire-1",
            digest="abc",
            definition={"id": "demo-sched", "name": "Demo", "work": []},
            scheduled_for=100,
            priority=50,
            advance=False,
        )
    monkeypatch.setattr(sched_daemon, "status", lambda p: {"running": True, "pid": 4242})
    busy = upgrade.check_idle(paths)
    assert busy["idle"] is False
    assert busy["scheduler_running"] is True
    assert busy["scheduler_queued"] == 1
    assert any("queued scheduled execution" in r for r in busy["reasons"])

    with sched_host.open_store(paths) as store:
        for e in store.executions("demo-sched", states=("queued",), limit=10):
            store.request_cancel(e["id"], "test")
    idle = upgrade.check_idle(paths)
    assert idle["idle"] is True
    assert idle["scheduler_running"] is True

    f_ok, d_ok = _mock_release_transport("0.5.0a3", "v0.5.0-alpha.3")
    calls: list[str] = []
    hc_seen: list[tuple[str, str, str | None]] = []

    def hc(p, rid, ver):
        hc_seen.append((rid, ver, release.active(p)))
        return {"ok": release.active(p) == rid and rid.startswith(f"{ver}-"), "checks": []}

    res = upgrade.perform_upgrade(
        paths,
        channel="preview",
        fetcher=f_ok,
        downloader=d_ok,
        build_env=_fake_build_env,
        verifier=_unverified_auth,
        health_check=hc,
        service_hooks={
            "stop_services": lambda: calls.append("stop"),
            "start_services": lambda: calls.append("start"),
        },
        confirm_activation=lambda rid: True,
    )
    assert res["state"] == "production_verified"
    assert calls == ["stop", "start"]
    assert hc_seen == [(res["release_id"], "0.5.0a3", res["release_id"])]
    assert release.active(paths) != prev_id


def test_real_subprocess_sigkill_during_verifying_recovers_via_standalone_wrapper(tmp_path: Path, monkeypatch):
    """Spawn a real child process that holds upgrade.lock, activates candidate, writes verifying, and sleeps.
    SIGKILL it, verify OS released upgrade.lock, and run standalone `python -I recover.py` without atlas_core."""
    paths, prev_id, _ = _make_managed_env(tmp_path, monkeypatch, "0.5.0a1")
    arc = tmp_path / "atlas_core-0.5.0a3.tar.gz"
    arc.write_bytes(_make_source_tarball("0.5.0a3"))
    cand = release.install_archive(
        paths, arc, version="0.5.0a3", source_ref="v0.5.0-alpha.3",
        source_name="BillyMRX1/atlas", build_env=_fake_build_env,
    )
    wrapper = upgrade_plan.write_recovery_wrapper(paths)
    ready_file = tmp_path / "child-ready"
    tx_file = paths.runtime / "upgrade" / "transaction.json"
    lock_file = paths.runtime / "upgrade" / "upgrade.lock"
    repo_core = str(Path(__file__).resolve().parents[1] / "core")

    child_code = f"""
import json, os, sys, time
from pathlib import Path
sys.path.insert(0, {repo_core!r})
from atlas_core import fsutil, release, coordination
from atlas_core.paths import AtlasPaths
paths = AtlasPaths(root=Path({str(paths.root)!r}), home=Path({str(paths.home)!r}), source=Path({str(paths.source)!r}))
Path({str(lock_file)!r}).parent.mkdir(parents=True, exist_ok=True)
with fsutil.file_lock(Path({str(lock_file)!r}), blocking=False):
    coordination.acquire_maintenance_gate(reason="crash test", by="upgrade")
    release.activate(paths, {cand["id"]!r})
    fsutil.write_json(Path({str(tx_file)!r}), {{
        "state": "verifying",
        "previous_id": {prev_id!r},
        "candidate_id": {cand["id"]!r},
        "candidate_version": "0.5.0a3",
    }})
    Path({str(ready_file)!r}).write_text("ready", encoding="utf-8")
    time.sleep(60)
"""
    env = {
        **os.environ,
        "ATLAS_RUNTIME_DIR": str(paths.runtime),
        "ATLAS_HOME": str(paths.root),
        "ATLAS_TARGET_HOME": str(paths.home),
        "ATLAS_COORDINATION_DIR": os.environ["ATLAS_COORDINATION_DIR"],
    }
    proc = subprocess.Popen([sys.executable, "-c", child_code], env=env, stdin=subprocess.DEVNULL)
    import time
    deadline = time.monotonic() + 15
    while not ready_file.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert ready_file.exists(), "child never entered verifying state"
    assert release.active(paths) == cand["id"]

    # While child is alive and holding upgrade.lock, recover.py must stand down
    mid = subprocess.run([sys.executable, "-I", str(wrapper)], env=env, capture_output=True, text=True, timeout=15)
    assert mid.returncode == 0
    assert json.loads(mid.stdout)["state"] == "upgrade_in_progress"
    assert release.active(paths) == cand["id"]

    # Simulate abrupt crash (SIGKILL / TerminateProcess)
    proc.kill()
    proc.wait(timeout=10)

    # Standalone recovery runs with isolated Python (-I) and NO atlas_core on PYTHONPATH
    clean_env = {k: v for k, v in env.items() if k != "PYTHONPATH"}
    rec = subprocess.run([sys.executable, "-I", str(wrapper)], env=clean_env, capture_output=True, text=True, timeout=30)
    assert rec.returncode == 0, rec.stdout + rec.stderr
    out = json.loads(rec.stdout)
    assert out["recovered"] is True
    assert out["state"] == "recovered_externally"
    assert out["restored"] == prev_id
    assert release.active(paths) == prev_id
    assert fsutil.read_json(tx_file)["state"] == "recovered_externally"
    assert coordination.maintenance_gate_active() is None


def test_rev28a7_unknown_job_status_empty_scheduler_and_unhealthy_rollback_recovery(tmp_path: Path, monkeypatch):
    from atlas_core.sched import daemon as sched_daemon

    paths, prev_id, _ = _make_managed_env(tmp_path, monkeypatch, "0.5.0a1")
    paths.jobs.mkdir(parents=True, exist_ok=True)

    # 1. Unknown job status fails closed
    uf = paths.jobs / "j_mystery01.json"
    fsutil.write_json(uf, {"job_id": "j_mystery01", "status": "mystery_state"})
    idle_u = upgrade.check_idle(paths)
    assert idle_u["idle"] is False
    assert idle_u["unreadable_jobs"] == 1
    assert any("unknown or missing status" in m for m in idle_u["unknown_activity"])
    uf.unlink()

    # 2. Empty scheduler status dict {} fails closed
    monkeypatch.setattr(sched_daemon, "status", lambda p: {})
    idle_s = upgrade.check_idle(paths)
    assert idle_s["idle"] is False
    assert any("boolean 'running'" in m for m in idle_s["unknown_activity"])
    assert upgrade.inspect_scheduler_service(paths)["mode"] == "unknown"
    monkeypatch.setattr(sched_daemon, "status", lambda p: {"running": False})

    # 3. rollback_upgrade distinguishes switch from failed health verification
    arc = tmp_path / "atlas_core-0.5.0a3.tar.gz"
    arc.write_bytes(_make_source_tarball("0.5.0a3"))
    cand = release.install_archive(
        paths, arc, version="0.5.0a3", source_ref="v0.5.0-alpha.3",
        source_name="BillyMRX1/atlas", build_env=_fake_build_env,
    )
    release.activate(paths, cand["id"])
    paths_cand = AtlasPaths(root=paths.root, home=paths.home, source=paths.runtime / "versions" / cand["id"])
    rb = upgrade.rollback_upgrade(
        paths_cand,
        confirm_rollback=lambda rid: True,
        health_check=lambda p, rid, ver: {"ok": False, "status": "failed", "checks": []},
    )
    assert rb["switched"] is True
    assert rb["health_verified"] is False
    assert rb["state"] == "rollback_unhealthy"
    assert rb["status"] == "rollback_health_failed"
    assert release.active(paths) == prev_id

    # 4. Automatic rollback in perform_upgrade when restored release is also unhealthy
    f_ok, d_ok = _mock_release_transport("0.5.0a4", "v0.5.0-alpha.4")
    monkeypatch.setattr(upgrade, "__version__", "0.5.0a1")
    auto_rb = upgrade.perform_upgrade(
        paths,
        channel="preview",
        fetcher=f_ok,
        downloader=d_ok,
        build_env=_fake_build_env,
        verifier=_unverified_auth,
        health_check=lambda p, rid, ver: {"ok": False, "status": "failed", "checks": []},
        confirm_activation=lambda rid: True,
    )
    assert auto_rb["switched"] is True
    assert auto_rb["health_verified"] is False
    assert auto_rb["state"] == "rollback_unhealthy"
    assert auto_rb["status"] == "rollback_health_failed"

    # 5. Standalone recover.py exits 2 with recovered_unhealthy when restored binary is broken
    bad_arc = tmp_path / "atlas_core-0.5.0a0.tar.gz"
    bad_arc.write_bytes(_make_source_tarball("0.5.0a0", broken_bin=True))
    bad_prev = release.install_archive(
        paths, bad_arc, version="0.5.0a0", source_ref="v0.5.0-alpha.0",
        source_name="BillyMRX1/atlas", build_env=_fake_build_env,
    )
    tx_file = paths.runtime / "upgrade" / "transaction.json"
    fsutil.write_json(tx_file, {
        "state": "verifying",
        "previous_id": bad_prev["id"],
        "candidate_id": cand["id"],
        "candidate_version": "0.5.0a3",
    })
    wrapper = upgrade_plan.write_recovery_wrapper(paths)
    rec_proc = subprocess.run([sys.executable, "-I", str(wrapper)], capture_output=True, text=True, timeout=30)
    assert rec_proc.returncode == 2
    rec_out = json.loads(rec_proc.stdout)
    assert rec_out["switched"] is True
    assert rec_out["health_verified"] is False
    assert rec_out["state"] == "recovered_unhealthy"


def test_verify_production_health_validates_real_location_field(tmp_path: Path, monkeypatch):
    paths, prev_id, _ = _make_managed_env(tmp_path, monkeypatch, "0.5.0a1")
    ver_dir = paths.runtime / "versions" / prev_id
    os.chmod(ver_dir / "bin", 0o755)
    # Write a version script emitting real CLI 'location' outside expected dir
    if platforms.WINDOWS:
        exe = ver_dir / "bin" / "atlas.cmd"
        if exe.exists():
            os.chmod(exe, 0o644)
        exe.write_text(
            '@echo off\r\n'
            'if "%~1"=="--json" if "%~2"=="version" (\r\n'
            '  echo {"version": "0.5.0a1", "location": "C:\\\\wrong-place"}\r\n'
            '  exit /b 0\r\n'
            ')\r\n'
            'exit /b 0\r\n',
            encoding="utf-8",
        )
    else:
        exe = ver_dir / "bin" / "atlas"
        os.chmod(exe, 0o755)
        exe.write_text(
            '#!/bin/sh\n'
            'if [ "$1" = "--json" ] && [ "$2" = "version" ]; then\n'
            '  echo \'{"version": "0.5.0a1", "location": "/tmp/wrong-place"}\'\n'
            '  exit 0\n'
            'fi\n'
            'exit 0\n',
            encoding="utf-8",
        )
    hc = upgrade.verify_production_health(paths, prev_id, "0.5.0a1")
    assert hc["ok"] is False
    cli_chk = next(c for c in hc["checks"] if c["check"] == "cli_version")
    assert cli_chk["ok"] is False
    assert "location" in cli_chk["detail"].lower()
