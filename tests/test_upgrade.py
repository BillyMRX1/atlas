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

from atlas_core import changes, fsutil, home, release, upgrade, upgrade_plan, upgrade_versions
from atlas_core.errors import AtlasError
from atlas_core.paths import AtlasPaths


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _make_source_tarball(version: str, *, home_schema: int = 1, commit: str | None = None, broken_bin: bool = False) -> bytes:
    """Create a valid minimal Atlas source archive (.tar.gz) matching GitHub sdist layout."""
    repo_root = Path(__file__).resolve().parents[1]
    buf = io.BytesIO()
    prefix = f"atlas_core-{version}"
    bin_content = b"#!/bin/sh\nexit 1\n" if broken_bin else (b"#!/bin/sh\necho '{\"version\": \"" + version.encode("utf-8") + b"\"}'\n")
    files = {
        f"{prefix}/pyproject.toml": f'[project]\nname = "atlas-core"\nversion = "{version}"\n'.encode("utf-8"),
        f"{prefix}/core/atlas_core/__init__.py": f'__version__ = "{version}"\n'.encode("utf-8"),
        f"{prefix}/core/atlas_core/home.py": f"HOME_SCHEMA = {home_schema}\n".encode("utf-8"),
        f"{prefix}/uv.lock": b"version = 1\n",
        f"{prefix}/bin/atlas": bin_content,
        f"{prefix}/defaults/policy.yaml": (repo_root / "defaults" / "policy.yaml").read_bytes(),
        f"{prefix}/schemas/policy.schema.json": (repo_root / "schemas" / "policy.schema.json").read_bytes(),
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
    rt = tmp_path / "runtime"
    root = tmp_path / "atlas-home"
    user_home = tmp_path / "user"
    user_home.mkdir()
    monkeypatch.setenv("ATLAS_RUNTIME_DIR", str(rt))
    monkeypatch.setenv("ATLAS_HOME", str(root))
    monkeypatch.setenv("ATLAS_TARGET_HOME", str(user_home))
    monkeypatch.setenv("ATLAS_COORDINATION_DIR", str(tmp_path / "coord"))
    monkeypatch.setattr(upgrade, "PACKAGED", False)
    monkeypatch.setattr(upgrade, "__version__", current_version)

    # Install current baseline release into rt/versions/<id>
    tar_bytes = _make_source_tarball(current_version)
    arc = tmp_path / f"atlas_core-{current_version}.tar.gz"
    arc.write_bytes(tar_bytes)
    tmp_paths = AtlasPaths(root=root, home=user_home, source=tmp_path / "bootstrap")
    home.init(tmp_paths)
    rec = release.install_archive(
        tmp_paths, arc, version=current_version, source_ref=f"v{current_version}",
        source_name="BillyMRX1/atlas", build_env=_fake_build_env,
    )
    release.activate(tmp_paths, rec["id"])
    managed_src = rt / "versions" / rec["id"]
    paths = AtlasPaths(root=root, home=user_home, source=managed_src)
    # Seed user data that must remain untouched across upgrades/rollbacks
    marker = root / "agents" / "keep-me.txt"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("precious-user-agent-data\n", encoding="utf-8")
    return paths, rec["id"], marker


def _mock_release_transport(version: str = "0.5.0a3", tag: str = "v0.5.0-alpha.3", *,
                            prerelease: bool = True, home_schema: int = 1,
                            corrupt_checksum: bool = False, commit: str = "16753901a945aeb7289551f8d8a8be4411a27bcb"):
    tar_bytes = _make_source_tarball(version, home_schema=home_schema, commit=commit)
    tar_name = f"atlas_core-{version}.tar.gz"
    tar_url = f"https://github.com/BillyMRX1/atlas/releases/download/{tag}/{tar_name}"
    sums_url = f"https://github.com/BillyMRX1/atlas/releases/download/{tag}/SHA256SUMS"
    digest = ("0" * 64) if corrupt_checksum else _sha(tar_bytes)
    sums_bytes = f"{digest}  {tar_name}\n".encode("utf-8")
    payload = [{
        "tag_name": tag,
        "name": f"Atlas {tag}",
        "draft": False,
        "prerelease": prerelease,
        "published_at": "2027-01-02T00:00:00Z",
        "target_commitish": commit,
        "body": "Release notes.",
        "html_url": f"https://github.com/BillyMRX1/atlas/releases/tag/{tag}",
        "assets": [
            {"name": tar_name, "browser_download_url": tar_url, "size": len(tar_bytes)},
            {"name": "SHA256SUMS", "browser_download_url": sums_url, "size": len(sums_bytes)},
        ],
    }]

    def fetcher(url, headers, timeout):
        return 200, {}, json.dumps(payload).encode("utf-8")

    def downloader(url, dest: Path, max_bytes: int, timeout: int) -> int:
        data = sums_bytes if url == sums_url else tar_bytes
        dest.write_bytes(data)
        return len(data)

    return fetcher, downloader


def _verified_auth(*args, **kwargs):
    return {"state": "verified", "verified": True, "mechanism": "test_sigstore", "detail": "verified in test"}


def _unverified_auth(*args, **kwargs):
    return {"state": "unverified_sha256_only", "verified": False, "mechanism": "none", "detail": "sha256 only"}


def test_full_transactional_upgrade_preserves_user_data_and_previous_release(tmp_path: Path, monkeypatch):
    paths, prev_id, marker = _make_managed_env(tmp_path, monkeypatch, "0.5.0a1")
    fetcher, downloader = _mock_release_transport("0.5.0a3", "v0.5.0-alpha.3")
    events_seen = []
    hooks = {
        "stop_services": lambda: events_seen.append("stop"),
        "start_services": lambda: events_seen.append("start"),
    }
    res = upgrade.perform_upgrade(
        paths, channel="preview", fetcher=fetcher, downloader=downloader,
        build_env=_fake_build_env, verifier=_unverified_auth,
        health_check=lambda p, rid, ver: {"ok": True, "checks": [{"check": "ok", "ok": True}]},
        service_hooks=hooks,
        confirm_activation=lambda rid: True,
    )
    assert res["state"] == "production_verified"
    assert res["status"] == "upgraded"
    assert res["previous_id"] == prev_id
    assert release.active(paths) == res["release_id"]
    # Previous working release preserved
    assert (paths.runtime / "versions" / prev_id).is_dir()
    # User data untouched
    assert marker.read_text(encoding="utf-8") == "precious-user-agent-data\n"
    # Coverage honestly reports .venv excluded
    assert res["coverage"]["venv_verified"] is False
    assert ".venv" in res["coverage"]["excluded"]


def test_failed_health_check_auto_rolls_back_and_suppresses_failed_release(tmp_path: Path, monkeypatch):
    paths, prev_id, marker = _make_managed_env(tmp_path, monkeypatch, "0.5.0a1")
    fetcher, downloader = _mock_release_transport("0.5.0a3", "v0.5.0-alpha.3")
    res = upgrade.perform_upgrade(
        paths, channel="preview", fetcher=fetcher, downloader=downloader,
        build_env=_fake_build_env, verifier=_unverified_auth,
        health_check=lambda p, rid, ver: {"ok": False, "checks": [{"check": "smoke", "ok": False}]},
        confirm_activation=lambda rid: True,
    )
    assert res["state"] == "rolled_back"
    assert res["restored_release_id"] == prev_id
    assert release.active(paths) == prev_id
    assert marker.read_text(encoding="utf-8") == "precious-user-agent-data\n"

    # Subsequent check suppresses the failed release
    chk = upgrade.check_for_updates(paths, channel="preview", fetcher=fetcher, verifier=_unverified_auth)
    assert chk["status"] == "blocked_failed_release"
    # Explicit retry allowed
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


def test_upgrade_rejects_bad_checksum_disk_space_damaged_runtime_and_incompatible_schema(tmp_path: Path, monkeypatch):
    paths, prev_id, _ = _make_managed_env(tmp_path, monkeypatch, "0.5.0a1")

    # Bad checksum
    f_bad, d_bad = _mock_release_transport("0.5.0a3", corrupt_checksum=True)
    with pytest.raises(AtlasError) as exc:
        upgrade.perform_upgrade(paths, channel="preview", fetcher=f_bad, downloader=d_bad,
                                build_env=_fake_build_env, confirm_activation=lambda rid: True)
    assert exc.value.code == "checksum_mismatch"
    assert release.active(paths) == prev_id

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


def test_concurrent_upgrade_lock_and_busy_job_deferral(tmp_path: Path, monkeypatch):
    paths, prev_id, _ = _make_managed_env(tmp_path, monkeypatch, "0.5.0a1")
    f_ok, d_ok = _mock_release_transport("0.5.0a3")

    # Running job causes graceful deferral without interruption
    paths.jobs.mkdir(parents=True, exist_ok=True)
    job_file = paths.jobs / "j_running123.json"
    fsutil.write_json(job_file, {"job_id": "j_running123", "status": "running"})
    res = upgrade.perform_upgrade(
        paths, channel="preview", fetcher=f_ok, downloader=d_ok,
        build_env=_fake_build_env, verifier=_unverified_auth,
        confirm_activation=lambda rid: True,
    )
    assert res["state"] == "deferred"
    assert release.active(paths) == prev_id
    job_file.unlink()

    # Concurrent upgrade lock held
    lock_path = paths.runtime / "upgrade" / "upgrade.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with fsutil.file_lock(lock_path, blocking=False):
        with pytest.raises(AtlasError) as exc:
            upgrade.perform_upgrade(
                paths, channel="preview", fetcher=f_ok, downloader=d_ok,
                build_env=_fake_build_env, confirm_activation=lambda rid: True,
            )
        assert exc.value.code == "upgrade_in_progress"


def test_interrupted_upgrade_recovery_and_standalone_recover_py(tmp_path: Path, monkeypatch):
    paths, prev_id, _ = _make_managed_env(tmp_path, monkeypatch, "0.5.0a1")
    # Stage a broken candidate that fails `atlas --json version`
    bad_tar = _make_source_tarball("0.5.0a3", broken_bin=True)
    arc = tmp_path / "atlas_core-0.5.0a3.tar.gz"
    arc.write_bytes(bad_tar)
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
    # Run standalone stdlib-only recover.py (simulating a broken Atlas that cannot start)
    proc = subprocess.run([sys.executable, "-I", str(wrapper)], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0
    out = json.loads(proc.stdout)
    assert out["recovered"] is True
    assert out["restored"] == prev_id
    assert release.active(paths) == prev_id

    # Also test Atlas's own recover_upgrade on leftover staging dir + activating tx
    stale_tmp = paths.runtime / "versions" / f"{release.TMP_PREFIX}leftover"
    stale_tmp.mkdir(parents=True, exist_ok=True)
    fsutil.write_json(tx_file, {"state": "activating", "previous_id": prev_id, "candidate_id": cand["id"], "candidate_version": "0.5.0a3"})
    rec = upgrade.recover_upgrade(paths)
    assert rec["recovered"] is True
    assert rec["restored_id"] == prev_id
    assert not stale_tmp.exists()


def test_auto_defaults_disabled_no_network_and_worker_cannot_modify(tmp_path: Path, monkeypatch):
    paths, _, _ = _make_managed_env(tmp_path, monkeypatch, "0.5.0a1")
    st = upgrade.auto_status(paths)
    assert st["enabled"] is False
    assert st["channel"] == "stable"
    assert st["auto_apply"] is False
    assert st["unattended_ready"] is False

    # Disabled auto tick performs ZERO network calls
    called = []
    res = upgrade.run_auto_tick(paths, fetcher=lambda *a, **k: called.append(1))
    assert res["action"] == "noop"
    assert res["network_called"] is False
    assert called == []

    # Delegated workers are refused on every mutating upgrade operation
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


def test_auto_enable_grant_tamper_unattended_gate_and_disable(tmp_path: Path, monkeypatch):
    paths, prev_id, marker = _make_managed_env(tmp_path, monkeypatch, "0.5.0a1")
    plan = upgrade.stage_auto_enable(paths, channel="preview", interval_hours=6, auto_apply=True)
    assert plan["requires_owner_approval"] is True
    # Non-owner channel refused
    with pytest.raises(changes.ApprovalRequired):
        changes.apply(paths, plan["id"], channel="mcp", reviewed_id=plan["id"])
    changes.apply(paths, plan["id"], channel="cli-tty", reviewed_id=plan["id"])

    st = upgrade.auto_status(paths)
    assert st["enabled"] is True
    assert st["channel"] == "preview"
    assert st["grant"]["valid"] is True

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

    # Disable revokes grant and removes simulated timer file without touching Atlas or user data
    plist = paths.home / "Library" / "LaunchAgents" / "local.atlas.upgrade.plist"
    plist.parent.mkdir(parents=True, exist_ok=True)
    plist.write_text("dummy", encoding="utf-8")
    commands_called = []

    def fake_run(cmd, **kw):
        commands_called.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(upgrade_plan.platforms, "NAME", "macos")
    dis = upgrade.disable_auto(paths, run_cmd=fake_run)
    assert dis["enabled"] is False
    assert dis["grant_revoked"] is True
    assert not plist.exists()
    assert marker.read_text(encoding="utf-8") == "precious-user-agent-data\n"


def test_install_method_detection_and_never_silently_converts(tmp_path: Path, monkeypatch):
    # Source checkout
    monkeypatch.setattr(upgrade, "PACKAGED", False)
    paths = AtlasPaths(root=tmp_path / "h", home=tmp_path / "u", source=tmp_path / "checkout")
    info = upgrade.detect_installation(paths)
    assert info["method"] == "source_checkout"
    assert info["self_upgrade_supported"] is False
    with pytest.raises(AtlasError) as exc:
        upgrade.perform_upgrade(paths)
    assert exc.value.code == "unsupported_install_method"

    # Cross-platform native schedule plan generation (simulated on macOS)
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
    # Create scheduler store with one queued execution -> check_idle must report busy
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

    # Clear queued execution so scheduler is running and idle
    with sched_host.open_store(paths) as store:
        for e in store.executions("demo-sched", states=("queued",), limit=10):
            store.request_cancel(e["id"], "test")
    idle = upgrade.check_idle(paths)
    assert idle["idle"] is True
    assert idle["scheduler_running"] is True

    # Verify stop_services/start_services invoked and health check validates runtime/CLI consistency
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
