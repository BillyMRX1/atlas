"""Atlas self-upgrade and optional automatic update orchestration.

Reuses ``release`` for managed runtime installation, verification, activation and
rollback; ``changes`` for owner-approved auto-upgrade policy and grants; ``events``
for audit logging; ``fsutil`` for atomic writes and advisory locking; and
``worker_policy`` to prevent delegated workers from modifying update authority.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable

from . import __version__, changes, coordination, events, fsutil, home, platforms, release, upgrade_plan, upgrade_trust, upgrade_versions, worker_policy
from .changes import Op
from .errors import AtlasError
from .paths import PACKAGED, AtlasPaths, is_within

DEFAULT_MIN_DISK_BYTES = 500 * 1024 * 1024  # 500 MiB minimum free space
POLICY_SCHEMA_VERSION = 1

DEFAULT_POLICY: dict[str, Any] = {
    "schema_version": POLICY_SCHEMA_VERSION,
    "enabled": False,
    "channel": "stable",
    "interval_hours": 6,
    "require_idle": True,
    "allow_major": False,
    "allow_breaking_migrations": False,
    "preserve_previous": True,
    "auto_rollback": True,
    "auto_apply": False,
    "trusted_repo": upgrade_versions.TRUSTED_REPO,
}

UPGRADE_STATES = (
    "published",
    "downloaded",
    "installed",
    "activated",
    "production_verified",
    "deferred",
    "rolled_back",
    "blocked",
)

LIFECYCLE_STEPS = (
    "1. Discover published releases",
    "2. Select eligible release for channel",
    "3. Verify trust, origin and authenticity",
    "4. Download verified release archive",
    "5. Stage alongside active installation",
    "6. Validate isolated candidate",
    "7. Acquire exclusive upgrade lock",
    "8. Confirm safe idle state",
    "9. Record rollback target and recovery state",
    "10. Activate candidate release",
    "11. Restore required Atlas services",
    "12. Verify production health",
    "13. Commit successful upgrade",
    "14. Record outcome",
)


# ------------------------------------------------------------------ paths

def _runtime_upgrade_dir(paths: AtlasPaths) -> Path:
    return paths.runtime / "upgrade"


def _home_upgrade_dir(paths: AtlasPaths) -> Path:
    return paths.state / "upgrade"


def _policy_file(paths: AtlasPaths) -> Path:
    return _home_upgrade_dir(paths) / "policy.json"


def _grant_file(paths: AtlasPaths) -> Path:
    return _home_upgrade_dir(paths) / "auto-grant.json"


def _cache_file(paths: AtlasPaths) -> Path:
    return _runtime_upgrade_dir(paths) / "release-cache.json"


def _lock_file(paths: AtlasPaths) -> Path:
    return _runtime_upgrade_dir(paths) / "upgrade.lock"


def _tx_file(paths: AtlasPaths) -> Path:
    return _runtime_upgrade_dir(paths) / "transaction.json"


def _failed_file(paths: AtlasPaths) -> Path:
    return _runtime_upgrade_dir(paths) / "failed-releases.json"


def _outcome_file(paths: AtlasPaths) -> Path:
    return _runtime_upgrade_dir(paths) / "last-outcome.json"


# ------------------------------------------------------------------ policy & grant

def _policy_digest(policy: dict[str, Any]) -> str:
    bound = {
        "schema_version": policy.get("schema_version", POLICY_SCHEMA_VERSION),
        "enabled": bool(policy.get("enabled", False)),
        "channel": policy.get("channel", "stable"),
        "interval_hours": int(policy.get("interval_hours", 6)),
        "require_idle": bool(policy.get("require_idle", True)),
        "allow_major": bool(policy.get("allow_major", False)),
        "allow_breaking_migrations": bool(policy.get("allow_breaking_migrations", False)),
        "auto_apply": bool(policy.get("auto_apply", False)),
        "trusted_repo": policy.get("trusted_repo", upgrade_versions.TRUSTED_REPO),
    }
    return hashlib.sha256(json.dumps(bound, sort_keys=True).encode("utf-8")).hexdigest()


def load_policy(paths: AtlasPaths) -> dict[str, Any]:
    """Read effective upgrade policy from the user's home, falling back to safe public defaults."""
    raw = fsutil.read_json(_policy_file(paths))
    if not isinstance(raw, dict):
        return dict(DEFAULT_POLICY)
    merged = {**DEFAULT_POLICY, **raw}
    # Never allow overriding the trusted origin via local policy tampering
    merged["trusted_repo"] = upgrade_versions.TRUSTED_REPO
    if merged.get("channel") not in upgrade_versions.CHANNELS:
        merged["channel"] = "stable"
    ih = merged.get("interval_hours")
    if not isinstance(ih, int) or isinstance(ih, bool) or not 1 <= ih <= 168:
        merged["interval_hours"] = 6
    merged["enabled"] = bool(merged.get("enabled", False))
    merged["require_idle"] = bool(merged.get("require_idle", True))
    merged["allow_major"] = bool(merged.get("allow_major", False))
    merged["allow_breaking_migrations"] = bool(merged.get("allow_breaking_migrations", False))
    merged["preserve_previous"] = True
    merged["auto_rollback"] = True
    merged["auto_apply"] = bool(merged.get("auto_apply", False))
    return merged


def grant_status(paths: AtlasPaths, policy: dict[str, Any] | None = None) -> dict[str, Any]:
    """Validate the owner's one-time revocable auto-upgrade grant against the exact policy digest."""
    pol = policy if policy is not None else load_policy(paths)
    rec = fsutil.read_json(_grant_file(paths))
    if not isinstance(rec, dict) or not rec.get("active"):
        return {"valid": False, "state": "absent", "detail": "no active owner auto-upgrade authorization grant"}
    expected = _policy_digest(pol)
    if rec.get("policy_sha256") != expected:
        return {
            "valid": False,
            "state": "digest_mismatch",
            "detail": "upgrade policy changed after owner authorization; re-authorize with `atlas upgrade auto enable`",
        }
    if rec.get("trusted_repo") != upgrade_versions.TRUSTED_REPO:
        return {"valid": False, "state": "untrusted_origin", "detail": "grant repository does not match official upstream"}
    return {
        "valid": True,
        "state": "active",
        "authorized_at": rec.get("authorized_at"),
        "policy_sha256": expected,
        "auto_apply": bool(pol.get("auto_apply", False)),
    }


def _record_outcome(paths: AtlasPaths, payload: dict[str, Any]) -> None:
    d = _runtime_upgrade_dir(paths)
    d.mkdir(parents=True, exist_ok=True)
    record = {"recorded_at": events.now_iso(), **payload}
    fsutil.write_json(_outcome_file(paths), record)
    if (paths.root / "atlas-home.json").is_file():
        try:
            events.log_event(
                paths,
                "upgrade.event",
                state=str(payload.get("state") or "unknown"),
                status=str(payload.get("state") or "unknown"),
                version=payload.get("version"),
                release_id=payload.get("release_id"),
                reason=str(payload.get("reason") or "")[:200],
            )
        except OSError:
            pass


def _load_failed_releases(paths: AtlasPaths) -> dict[str, Any]:
    data = fsutil.read_json(_failed_file(paths), {})
    return data if isinstance(data, dict) else {}


def _record_failed_release(paths: AtlasPaths, key: str, reason: str, *, version: str | None = None) -> None:
    d = _runtime_upgrade_dir(paths)
    d.mkdir(parents=True, exist_ok=True)
    data = _load_failed_releases(paths)
    entry = {"reason": reason[:400], "recorded_at": events.now_iso(), "version": version}
    data[key] = entry
    if version:
        data[version] = entry
    fsutil.write_json(_failed_file(paths), data)


def _failed_version_set(paths: AtlasPaths) -> set[str]:
    out: set[str] = set()
    for k, v in _load_failed_releases(paths).items():
        if isinstance(v, dict) and isinstance(v.get("version"), str):
            out.add(v["version"])
        else:
            out.add(k)
    return out


# ------------------------------------------------------------------ installation detection

def detect_installation(paths: AtlasPaths) -> dict[str, Any]:
    """Identify how this Atlas copy is installed without ever converting between methods."""
    versions_dir = paths.runtime / "versions"
    src_resolved = paths.source.resolve()
    active_id = release.active(paths)
    is_managed = (
        not PACKAGED
        and versions_dir.is_dir()
        and is_within(src_resolved, versions_dir.resolve())
        and active_id is not None
    )
    prefix = Path(sys.prefix).resolve()
    prefix_s = str(prefix).lower()

    if is_managed:
        method = "managed_runtime"
        manual = [
            paths.command("runtime install <repo> --ref <tag>"),
            paths.command("runtime activate <release-id>"),
        ]
    elif PACKAGED and ("uv" + os.sep + "tools" in prefix_s or "uv/tools" in prefix_s):
        method = "uv_tool"
        manual = [
            "Download the verified wheel and SHA256SUMS from https://github.com/BillyMRX1/atlas/releases",
            "Verify with `shasum -a 256 -c SHA256SUMS` (or `Get-FileHash` on Windows)",
            "Run: uv tool install --reinstall --force <wheel> --constraints scripts/constraints.txt",
        ]
    elif PACKAGED and (prefix / "installed-by-atlas-install-py").is_file():
        method = "installer_venv"
        manual = [
            "Clone or extract the verified target release into a new folder",
            "Run `sh install.sh` (or `.\\install.cmd` on Windows) from that folder",
        ]
    elif PACKAGED and ("pipx" + os.sep + "venvs" in prefix_s or "pipx/venvs" in prefix_s):
        method = "pipx"
        manual = [
            "Download and verify the wheel against SHA256SUMS",
            "Run: pipx install --force <wheel>",
        ]
    elif PACKAGED:
        method = "package_other"
        manual = [
            "Upgrade using the same Python package manager that installed this environment",
        ]
    else:
        method = "source_checkout"
        manual = [
            "Pull or check out the target release tag in your git clone (`git fetch --tags && git checkout <tag>`)",
            "Run `uv sync --frozen`",
        ]

    return {
        "method": method,
        "version": __version__,
        "source": str(paths.source),
        "runtime_dir": str(paths.runtime),
        "active_release_id": active_id if is_managed else None,
        "self_upgrade_supported": is_managed,
        "unattended_supported": False,
        "unattended_note": (
            "Unattended activation requires managed_runtime, an owner authorization grant, "
            "AND verified cryptographic publisher authenticity on published releases."
        ),
        "manual_instructions": manual,
    }


# ------------------------------------------------------------------ pre-flight checks

def check_disk_space(paths: AtlasPaths, *, min_bytes: int = DEFAULT_MIN_DISK_BYTES) -> dict[str, Any]:
    """Check available free space on the filesystem hosting ``paths.runtime``."""
    target = paths.runtime if paths.runtime.exists() else paths.runtime.parent
    while not target.exists() and target != target.parent:
        target = target.parent
    try:
        usage = shutil.disk_usage(target)
    except OSError as exc:
        return {"ok": False, "free_bytes": None, "min_bytes": min_bytes, "detail": f"cannot determine disk space: {exc}"}
    ok = usage.free >= min_bytes
    return {
        "ok": ok,
        "free_bytes": usage.free,
        "min_bytes": min_bytes,
        "detail": (
            f"{usage.free / 2**20:.0f} MiB free (minimum {min_bytes / 2**20:.0f} MiB)"
            if ok
            else f"insufficient disk space: {usage.free / 2**20:.0f} MiB free, need at least {min_bytes / 2**20:.0f} MiB"
        ),
    }


def check_active_runtime(paths: AtlasPaths, install_info: dict[str, Any] | None = None) -> dict[str, Any]:
    """Verify the currently active managed runtime passes integrity checks."""
    info = install_info or detect_installation(paths)
    if info["method"] != "managed_runtime":
        return {"ok": True, "checked": False, "detail": f"not a managed runtime ({info['method']})"}
    rid = info["active_release_id"]
    if not rid:
        return {"ok": False, "checked": False, "detail": "no active managed release"}
    try:
        ver = release.verify(paths, rid)
        cov = release.verify_coverage(paths, rid)
    except release.ReleaseError as exc:
        return {"ok": False, "checked": True, "id": rid, "detail": str(exc)}
    return {
        "ok": bool(ver["ok"]),
        "checked": True,
        "id": rid,
        "changed": ver["changed"],
        "missing": ver["missing"],
        "added": ver["added"],
        "coverage": cov,
        "detail": "active release verified" if ver["ok"] else f"active release {rid} is damaged",
    }


def check_idle(paths: AtlasPaths) -> dict[str, Any]:
    """Inspect active/queued jobs, scheduler activity, and shared coordination holds/holders."""
    reasons: list[str] = []
    active_jobs = 0
    queued_jobs = 0
    scheduler_running = False
    scheduler_active = 0
    scheduler_queued = 0

    if (paths.root / "atlas-home.json").is_file():
        # Check runner jobs without modifying any state
        if paths.jobs.is_dir():
            for jf in paths.jobs.glob("j_*.json"):
                rec = fsutil.read_json(jf)
                if not isinstance(rec, dict):
                    continue
                st = rec.get("status")
                if st == "running":
                    active_jobs += 1
                elif st == "queued":
                    queued_jobs += 1
        if active_jobs:
            reasons.append(f"{active_jobs} running Atlas job(s)")
        if queued_jobs:
            reasons.append(f"{queued_jobs} queued Atlas job(s)")
        # Check scheduler daemon and store counts if present
        try:
            from .sched import daemon as _sched_daemon
            dstat = _sched_daemon.status(paths)
            scheduler_running = bool(dstat.get("running"))
            db = paths.scheduler / "scheduler.db"
            if db.is_file():
                from .sched import host as _sched_host
                from .sched.store import ACTIVE
                with _sched_host.open_store(paths) as store:
                    scheduler_active = store.count(ACTIVE)
                    scheduler_queued = store.count(("queued",))
        except (ImportError, OSError, ValueError):
            pass
        if scheduler_active:
            reasons.append(f"{scheduler_active} active scheduled execution(s)")
        if scheduler_queued:
            reasons.append(f"{scheduler_queued} queued scheduled execution(s)")

    # Check shared coordination locks (builds, gpu, local model slots)
    try:
        for res in coordination.status():
            if res.get("in_use"):
                reasons.append(f"resource '{res['resource']}' is currently in use ({len(res['in_use'])} holder(s))")
    except (OSError, ValueError):
        pass

    return {
        "idle": not reasons,
        "reasons": reasons,
        "active_jobs": active_jobs,
        "queued_jobs": queued_jobs,
        "scheduler_running": scheduler_running,
        "scheduler_active": scheduler_active,
        "scheduler_queued": scheduler_queued,
    }


def _check_home_compatibility(candidate_dir: Path) -> dict[str, Any]:
    """Read HOME_SCHEMA from a staged candidate's home.py without executing untrusted code."""
    home_py = candidate_dir / "core" / "atlas_core" / "home.py"
    if not home_py.is_file():
        return {"ok": True, "candidate_schema": None, "current_schema": home.HOME_SCHEMA, "detail": "home.py not found in candidate"}
    text = home_py.read_text(encoding="utf-8", errors="replace")
    m = re.search(r"^HOME_SCHEMA\s*=\s*(\d+)", text, re.M)
    cand_schema = int(m.group(1)) if m else None
    if cand_schema is None:
        return {"ok": False, "candidate_schema": None, "current_schema": home.HOME_SCHEMA, "detail": "could not determine candidate HOME_SCHEMA"}
    if cand_schema > home.HOME_SCHEMA:
        return {
            "ok": False,
            "requires_migration": True,
            "candidate_schema": cand_schema,
            "current_schema": home.HOME_SCHEMA,
            "detail": f"candidate requires home_schema {cand_schema} (current is {home.HOME_SCHEMA}); irreversible migration refused for unattended upgrade",
        }
    return {
        "ok": True,
        "requires_migration": False,
        "candidate_schema": cand_schema,
        "current_schema": home.HOME_SCHEMA,
        "detail": f"home_schema {cand_schema} compatible with current {home.HOME_SCHEMA}",
    }


def _candidate_smoke_check(candidate_dir: Path, expected_version: str) -> dict[str, Any]:
    """Run an isolated startup/version check on a staged release BEFORE activating it."""
    bin_name = "atlas.cmd" if platforms.WINDOWS else "atlas"
    exe = candidate_dir / "bin" / bin_name
    if not exe.exists():
        return {"ok": False, "detail": f"candidate executable missing: {exe}"}
    try:
        r = subprocess.run([str(exe), "--json", "version"], capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "detail": f"candidate failed to start: {exc}"}
    if r.returncode != 0:
        return {"ok": False, "detail": f"candidate exited {r.returncode}: {(r.stderr or r.stdout)[:300]}"}
    try:
        info = json.loads(r.stdout)
    except ValueError as exc:
        return {"ok": False, "detail": f"candidate version output was not JSON: {exc}"}
    got = info.get("version")
    if got != expected_version:
        return {"ok": False, "detail": f"candidate reported version {got!r}, expected {expected_version!r}"}
    return {"ok": True, "version": got, "detail": f"isolated candidate started and reported {got}"}


def _default_health_check(paths: AtlasPaths, expected_id: str, expected_version: str) -> dict[str, Any]:
    """Post-activation production health verification."""
    checks: list[dict[str, Any]] = []
    # 1. Verify installed files of active release
    try:
        ver = release.verify(paths, expected_id)
        checks.append({"check": "runtime_verify", "ok": bool(ver["ok"]), "detail": "ok" if ver["ok"] else str(ver)})
    except release.ReleaseError as exc:
        checks.append({"check": "runtime_verify", "ok": False, "detail": str(exc)})
    # 2. Verify active symlink target
    cur = release.active(paths)
    checks.append({"check": "active_symlink", "ok": cur == expected_id, "detail": f"active={cur}, expected={expected_id}"})
    # 3. Verify active binary starts and reports expected version
    bin_name = "atlas.cmd" if platforms.WINDOWS else "atlas"
    exe = paths.runtime / "current" / "bin" / bin_name
    try:
        r = subprocess.run([str(exe), "--json", "version"], capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
        info = json.loads(r.stdout) if r.returncode == 0 else {}
        ok = r.returncode == 0 and info.get("version") == expected_version
        checks.append({"check": "cli_version", "ok": ok, "detail": f"got={info.get('version')}, expected={expected_version}"})
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        checks.append({"check": "cli_version", "ok": False, "detail": str(exc)})
    # 4. If a home exists, check doctor --system reports no problems
    if (paths.root / "atlas-home.json").is_file():
        try:
            r = subprocess.run(
                [str(exe), "--home", str(paths.root), "--json", "doctor", "--system"],
                capture_output=True, text=True, timeout=45, stdin=subprocess.DEVNULL,
            )
            rows = json.loads(r.stdout) if r.stdout.strip() else []
            probs = [row for row in rows if isinstance(row, dict) and row.get("state") == "problem"]
            checks.append({"check": "doctor_system", "ok": not probs, "detail": f"{len(probs)} problem(s)" if probs else "ok"})
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            checks.append({"check": "doctor_system", "ok": False, "detail": str(exc)})
    return {"ok": all(c["ok"] for c in checks), "checks": checks}


def _select_source_archive(release_info: dict[str, Any]) -> tuple[str, str, bool]:
    """Choose the source archive asset (and whether SHA256SUMS covers it) from a release dict."""
    assets = release_info.get("assets") or {}
    version = release_info["version"]
    sdist_name = f"atlas_core-{version}.tar.gz"
    if sdist_name in assets:
        return sdist_name, assets[sdist_name]["url"], True
    # Fall back to GitHub source tarball only when no sdist asset is published
    if release_info.get("tarball_url"):
        return f"atlas-{release_info['tag_name']}.tar.gz", release_info["tarball_url"], False
    raise AtlasError(f"release {release_info['tag_name']} has no downloadable source archive", "artifact_missing")


# ------------------------------------------------------------------ public operations

def check_for_updates(
    paths: AtlasPaths,
    *,
    channel: str | None = None,
    version: str | None = None,
    allow_major: bool = False,
    retry_failed: bool = False,
    fetcher: Callable[..., tuple[int, dict[str, str], bytes]] | None = None,
    verifier: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Discover published releases and report eligibility without changing anything on disk."""
    pol = load_policy(paths)
    eff_channel = channel or pol["channel"]
    if eff_channel not in upgrade_versions.CHANNELS:
        raise AtlasError(f"unknown channel {eff_channel!r}; expected one of {upgrade_versions.CHANNELS}", "invalid_channel")
    inst = detect_installation(paths)
    try:
        disc = upgrade_versions.discover_releases(
            upgrade_versions.TRUSTED_REPO,
            fetcher=fetcher,
            cache_path=_cache_file(paths),
            use_cache_on_error=True,
        )
    except upgrade_versions.DiscoveryError as exc:
        raise AtlasError(str(exc), exc.code) from exc

    failed = _failed_version_set(paths)
    try:
        sel = upgrade_versions.select_release(
            disc["releases"],
            inst["version"],
            channel=eff_channel,
            target_version=version,
            allow_major=allow_major or pol["allow_major"],
            failed_versions=failed,
            retry_failed=retry_failed,
        )
    except upgrade_versions.DiscoveryError as exc:
        raise AtlasError(str(exc), exc.code) from exc

    trust = None
    if sel["selected"] is not None:
        trust = upgrade_trust.build_trust_report(
            sel["selected"],
            authorization_ok=sel["status"] == "update_available",
            authorization_detail=sel["reason"],
            verifier=verifier,
        )

    return {
        "state": "published" if sel["status"] == "update_available" else ("blocked" if sel["status"].startswith("blocked") else sel["status"]),
        "status": sel["status"],
        "reason": sel["reason"],
        "channel": eff_channel,
        "current_version": inst["version"],
        "installation": inst,
        "selected": sel["selected"],
        "trust": trust,
        "cached": bool(disc.get("cached")),
        "stale": bool(disc.get("stale")),
        "warning": disc.get("warning"),
        "checked_at": disc.get("checked_at"),
        "releases_seen": len(disc["releases"]),
    }


def dry_run_upgrade(
    paths: AtlasPaths,
    *,
    channel: str | None = None,
    version: str | None = None,
    allow_major: bool = False,
    retry_failed: bool = False,
    fetcher: Callable[..., tuple[int, dict[str, str], bytes]] | None = None,
    verifier: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run all read-only pre-flight checks and return the ordered 14-step upgrade plan."""
    check = check_for_updates(
        paths, channel=channel, version=version, allow_major=allow_major,
        retry_failed=retry_failed, fetcher=fetcher, verifier=verifier,
    )
    disk = check_disk_space(paths)
    active_rt = check_active_runtime(paths, check["installation"])
    idle = check_idle(paths)
    blockers: list[str] = []
    if not check["installation"]["self_upgrade_supported"]:
        blockers.append(
            f"installation method '{check['installation']['method']}' cannot be self-upgraded in place; follow manual_instructions"
        )
    if not disk["ok"]:
        blockers.append(disk["detail"])
    if not active_rt["ok"]:
        blockers.append(active_rt["detail"])
    if not idle["idle"]:
        blockers.append("Atlas is busy: " + "; ".join(idle["reasons"]))
    if check["status"] != "update_available":
        blockers.append(check["reason"])
    return {
        **check,
        "dry_run": True,
        "ready": not blockers,
        "blockers": blockers,
        "preflight": {
            "disk": disk,
            "active_runtime": active_rt,
            "idle": idle,
        },
        "steps": list(LIFECYCLE_STEPS),
    }


def perform_upgrade(
    paths: AtlasPaths,
    *,
    channel: str | None = None,
    version: str | None = None,
    allow_major: bool = False,
    retry_failed: bool = False,
    unattended: bool = False,
    fetcher: Callable[..., tuple[int, dict[str, str], bytes]] | None = None,
    downloader: Callable[[str, Path, int, int], int] | None = None,
    build_env: Callable[[Path], None] | None = None,
    verifier: Callable[..., dict[str, Any]] | None = None,
    health_check: Callable[[AtlasPaths, str, str], dict[str, Any]] | None = None,
    service_hooks: dict[str, Callable[[], Any]] | None = None,
    confirm_activation: Callable[[str], bool] | None = None,
    min_disk_bytes: int = DEFAULT_MIN_DISK_BYTES,
) -> dict[str, Any]:
    """Execute the 14-step transactional upgrade lifecycle with automatic rollback on failure."""
    worker_policy.check_not_worker()
    pol = load_policy(paths)
    eff_channel = channel or pol["channel"]
    inst = detect_installation(paths)

    if not inst["self_upgrade_supported"]:
        _record_outcome(paths, {"state": "blocked", "reason": f"unsupported install method: {inst['method']}"})
        raise AtlasError(
            f"self-upgrade is supported for managed_runtime installations only (detected: {inst['method']}). "
            + " | ".join(inst["manual_instructions"]),
            "unsupported_install_method",
        )

    if unattended:
        gs = grant_status(paths, pol)
        if not pol["enabled"] or not pol["auto_apply"] or not gs["valid"]:
            _record_outcome(paths, {"state": "blocked", "reason": "unattended upgrade not authorized"})
            raise AtlasError(
                f"unattended upgrade is not authorized ({gs['detail']})",
                "approval_required",
            )

    # Step 7 (early exclusive lock so discovery/staging/activation never race)
    up_dir = _runtime_upgrade_dir(paths)
    up_dir.mkdir(parents=True, exist_ok=True)
    try:
        lock_cm = fsutil.file_lock(_lock_file(paths), blocking=False)
        lock_cm.__enter__()
    except BlockingIOError as exc:
        raise AtlasError("another upgrade operation is already in progress", "upgrade_in_progress") from exc

    tmp_dl: Path | None = None
    services_stopped = False
    hooks = service_hooks or {}
    tx_state: dict[str, Any] | None = None
    previous_id = inst["active_release_id"]
    candidate_id: str | None = None

    try:
        # Check for incomplete prior transaction
        existing_tx = fsutil.read_json(_tx_file(paths))
        if isinstance(existing_tx, dict) and existing_tx.get("state") in ("staging", "activating", "verifying"):
            raise AtlasError(
                f"an earlier upgrade transaction ({existing_tx.get('candidate_id')}) was interrupted in state "
                f"'{existing_tx['state']}'; run `atlas upgrade --recover` first",
                "recovery_required",
            )

        # Pre-flight: disk space & active runtime integrity
        disk = check_disk_space(paths, min_bytes=min_disk_bytes)
        if not disk["ok"]:
            _record_outcome(paths, {"state": "blocked", "reason": disk["detail"]})
            raise AtlasError(disk["detail"], "insufficient_disk_space")
        active_rt = check_active_runtime(paths, inst)
        if not active_rt["ok"]:
            _record_outcome(paths, {"state": "blocked", "reason": active_rt["detail"]})
            raise AtlasError(active_rt["detail"], "damaged_runtime")

        # Step 1 & 2: Discover & select
        try:
            disc = upgrade_versions.discover_releases(
                upgrade_versions.TRUSTED_REPO,
                fetcher=fetcher,
                cache_path=_cache_file(paths),
            )
            sel = upgrade_versions.select_release(
                disc["releases"],
                inst["version"],
                channel=eff_channel,
                target_version=version,
                allow_major=allow_major or (False if unattended else pol["allow_major"]),
                failed_versions=_failed_version_set(paths),
                retry_failed=False if unattended else retry_failed,
                unattended=unattended,
            )
        except upgrade_versions.DiscoveryError as exc:
            _record_outcome(paths, {"state": "blocked", "reason": str(exc)})
            raise AtlasError(str(exc), exc.code) from exc

        if sel["status"] != "update_available":
            state = "blocked" if sel["status"].startswith("blocked") else sel["status"]
            _record_outcome(paths, {"state": state, "reason": sel["reason"]})
            return {"state": state, "status": sel["status"], "reason": sel["reason"], "current_version": inst["version"]}

        rel = sel["selected"]
        target_ver = rel["version"]

        # Step 3: Preliminary trust gate (fails closed before downloading on untrusted origin / missing auth for unattended)
        pre_trust = upgrade_trust.build_trust_report(
            rel,
            authorization_ok=True,
            authorization_detail=sel["reason"],
            verifier=verifier,
        )
        if not pre_trust["origin"]["ok"]:
            _record_outcome(paths, {"state": "blocked", "version": target_ver, "reason": pre_trust["origin"]["detail"]})
            raise AtlasError(pre_trust["origin"]["detail"], "untrusted_origin")

        # Step 4: Download SHA256SUMS + source archive into temp directory
        tmp_dl = Path(tempfile.mkdtemp(prefix="atlas-dl-", dir=up_dir))
        assets = rel.get("assets") or {}
        archive_name, archive_url, in_sums = _select_source_archive(rel)
        expected_sha256: str | None = None
        if in_sums and "SHA256SUMS" in assets:
            try:
                sums_path = upgrade_trust.safe_download(
                    assets["SHA256SUMS"]["url"], tmp_dl, filename="SHA256SUMS", downloader=downloader,
                )
                sums = upgrade_trust.parse_sha256sums(sums_path.read_text(encoding="utf-8"))
            except upgrade_trust.TrustError as exc:
                _record_outcome(paths, {"state": "blocked", "version": target_ver, "reason": str(exc)})
                raise AtlasError(str(exc), exc.code) from exc
            if archive_name not in sums:
                _record_outcome(paths, {"state": "blocked", "version": target_ver, "reason": f"{archive_name} missing from SHA256SUMS"})
                raise AtlasError(f"{archive_name} is missing from SHA256SUMS", "checksum_missing")
            expected_sha256 = sums[archive_name]
        elif unattended:
            _record_outcome(paths, {"state": "blocked", "version": target_ver, "reason": "SHA256SUMS missing for unattended upgrade"})
            raise AtlasError("SHA256SUMS asset is required for unattended upgrades", "checksum_missing")

        try:
            archive_path = upgrade_trust.safe_download(
                archive_url, tmp_dl, filename=archive_name,
                expected_sha256=expected_sha256, downloader=downloader,
            )
            upgrade_trust.validate_archive(archive_path)
        except upgrade_trust.TrustError as exc:
            _record_outcome(paths, {"state": "blocked", "version": target_ver, "reason": str(exc)})
            raise AtlasError(str(exc), exc.code) from exc

        checksum_res = (
            {"ok": True, "algorithm": "sha256", "expected": expected_sha256, "actual": expected_sha256}
            if expected_sha256
            else {"ok": None, "detail": "no SHA256SUMS entry for source tarball"}
        )
        # Re-run authenticity & full trust gate against the downloaded archive BEFORE staging/executing anything
        trust_report = upgrade_trust.build_trust_report(
            rel,
            artifact_path=archive_path,
            checksum_result=checksum_res,
            authorization_ok=True,
            authorization_detail=sel["reason"],
            verifier=verifier,
        )
        try:
            upgrade_trust.enforce_trust_policy(trust_report, unattended=unattended)
        except upgrade_trust.TrustError as exc:
            _record_outcome(paths, {"state": "blocked", "version": target_ver, "reason": str(exc)})
            raise AtlasError(str(exc), exc.code) from exc

        _record_outcome(paths, {"state": "downloaded", "version": target_ver, "reason": f"downloaded and checked {archive_name}"})

        # Step 5: Stage candidate alongside active installation
        commit = rel.get("target_commitish") if isinstance(rel.get("target_commitish"), str) and re.fullmatch(r"[0-9a-fA-F]{40}", rel.get("target_commitish", "")) else None
        tx_state = {
            "state": "staging",
            "previous_id": previous_id,
            "previous_version": inst["version"],
            "candidate_version": target_ver,
            "candidate_tag": rel["tag_name"],
            "started_at": events.now_iso(),
        }
        fsutil.write_json(_tx_file(paths), tx_state)
        try:
            installed_rec = release.install_archive(
                paths, archive_path, version=target_ver, source_ref=rel["tag_name"],
                source_name=upgrade_versions.TRUSTED_REPO, expected_commit=commit, build_env=build_env,
            )
        except release.ReleaseError as exc:
            tx_state["state"] = "failed_staging"
            tx_state["error"] = str(exc)
            fsutil.write_json(_tx_file(paths), tx_state)
            _record_outcome(paths, {"state": "blocked", "version": target_ver, "reason": f"staging failed: {exc}"})
            raise AtlasError(f"failed to stage {target_ver}: {exc}", exc.code) from exc

        candidate_id = installed_rec["id"]
        candidate_dir = paths.runtime / "versions" / candidate_id
        tx_state["candidate_id"] = candidate_id
        fsutil.write_json(_tx_file(paths), tx_state)
        _record_outcome(paths, {"state": "installed", "version": target_ver, "release_id": candidate_id, "reason": "staged alongside active release"})

        # Step 6: Validate isolated candidate (home compatibility + startup smoke check)
        compat = _check_home_compatibility(candidate_dir)
        if not compat["ok"]:
            tx_state["state"] = "blocked_migration"
            tx_state["error"] = compat["detail"]
            fsutil.write_json(_tx_file(paths), tx_state)
            _record_outcome(paths, {"state": "blocked", "version": target_ver, "release_id": candidate_id, "reason": compat["detail"]})
            raise AtlasError(compat["detail"], "migration_required")

        if build_env is None:
            smoke = _candidate_smoke_check(candidate_dir, target_ver)
            if not smoke["ok"]:
                _record_failed_release(paths, candidate_id, smoke["detail"], version=target_ver)
                tx_state["state"] = "failed_candidate_validation"
                tx_state["error"] = smoke["detail"]
                fsutil.write_json(_tx_file(paths), tx_state)
                _record_outcome(paths, {"state": "blocked", "version": target_ver, "release_id": candidate_id, "reason": smoke["detail"]})
                raise AtlasError(smoke["detail"], "candidate_validation_failed")

        # Step 8: Confirm safe idle state (defer without interrupting jobs!)
        idle = check_idle(paths)
        if not idle["idle"]:
            tx_state["state"] = "deferred"
            tx_state["reasons"] = idle["reasons"]
            fsutil.write_json(_tx_file(paths), tx_state)
            _record_outcome(paths, {"state": "deferred", "version": target_ver, "release_id": candidate_id, "reason": "; ".join(idle["reasons"])})
            return {
                "state": "deferred",
                "status": "deferred",
                "reason": "Atlas is busy; upgrade staged but not activated: " + "; ".join(idle["reasons"]),
                "candidate_id": candidate_id,
                "version": target_ver,
                "previous_id": previous_id,
                "idle": idle,
            }

        # Owner confirmation gate for interactive upgrades
        if not unattended:
            if confirm_activation is None or not confirm_activation(candidate_id):
                tx_state["state"] = "cancelled"
                fsutil.write_json(_tx_file(paths), tx_state)
                _record_outcome(paths, {"state": "deferred", "version": target_ver, "release_id": candidate_id, "reason": "owner did not confirm activation"})
                raise AtlasError(
                    f"activation of {candidate_id} cancelled; staged release left inactive. "
                    f"Activate later with `{paths.command('runtime activate ' + candidate_id)}`",
                    "cancelled",
                )

        # Step 9: Record rollback target & recovery helper before switching
        upgrade_plan.write_recovery_wrapper(paths)
        tx_state["state"] = "activating"
        tx_state["services_were_running"] = idle["scheduler_running"]
        fsutil.write_json(_tx_file(paths), tx_state)

        if idle["scheduler_running"] and "stop_services" in hooks:
            hooks["stop_services"]()
            services_stopped = True

        # Step 10: Activate candidate release
        try:
            release.activate(paths, candidate_id)
        except release.ReleaseError as exc:
            tx_state["state"] = "failed_activation"
            tx_state["error"] = str(exc)
            fsutil.write_json(_tx_file(paths), tx_state)
            if services_stopped and "start_services" in hooks:
                hooks["start_services"]()
                services_stopped = False
            _record_failed_release(paths, candidate_id, f"activation failed: {exc}", version=target_ver)
            _record_outcome(paths, {"state": "rolled_back", "version": target_ver, "release_id": candidate_id, "reason": f"activation failed: {exc}"})
            raise AtlasError(f"failed to activate {candidate_id}; active release stayed at {previous_id}: {exc}", exc.code) from exc

        _record_outcome(paths, {"state": "activated", "version": target_ver, "release_id": candidate_id, "reason": "current symlink switched"})

        # Step 11: Restore required services
        tx_state["state"] = "verifying"
        fsutil.write_json(_tx_file(paths), tx_state)
        if services_stopped and "start_services" in hooks:
            hooks["start_services"]()
            services_stopped = False

        # Step 12: Verify actual production health
        hc_fn = health_check or _default_health_check
        hc = hc_fn(paths, candidate_id, target_ver)
        if not hc.get("ok"):
            reason = f"post-activation health check failed: {hc}"[:300]
            _record_failed_release(paths, candidate_id, reason, version=target_ver)
            # Automatic rollback to last known working release
            try:
                if idle["scheduler_running"] and "stop_services" in hooks:
                    hooks["stop_services"]()
                    services_stopped = True
                release.activate(paths, previous_id)
                if services_stopped and "start_services" in hooks:
                    hooks["start_services"]()
                    services_stopped = False
            except Exception as rb_exc:
                tx_state["state"] = "rollback_failed"
                tx_state["error"] = f"{reason}; rollback error: {rb_exc}"
                fsutil.write_json(_tx_file(paths), tx_state)
                _record_outcome(paths, {"state": "blocked", "version": target_ver, "release_id": candidate_id, "reason": f"rollback failed: {rb_exc}"})
                raise AtlasError(
                    f"CRITICAL: upgrade health check failed AND automatic rollback to {previous_id} failed ({rb_exc}). "
                    f"Manual recovery: run `python3 {upgrade_plan.recovery_wrapper_path(paths)}` or "
                    f"`{paths.command('runtime activate ' + str(previous_id))}`.",
                    "rollback_failed",
                ) from rb_exc
            tx_state["state"] = "rolled_back"
            tx_state["error"] = reason
            tx_state["rolled_back_to"] = previous_id
            tx_state["ended_at"] = events.now_iso()
            fsutil.write_json(_tx_file(paths), tx_state)
            _record_outcome(paths, {"state": "rolled_back", "version": target_ver, "release_id": candidate_id, "reason": reason})
            return {
                "state": "rolled_back",
                "status": "rolled_back",
                "reason": reason,
                "failed_release_id": candidate_id,
                "restored_release_id": previous_id,
                "health_check": hc,
                "recovery_note": f"{candidate_id} has been recorded as failed and will not be retried automatically.",
            }

        # Step 13 & 14: Commit & record outcome
        tx_state["state"] = "committed"
        tx_state["ended_at"] = events.now_iso()
        fsutil.write_json(_tx_file(paths), tx_state)
        _record_outcome(paths, {"state": "production_verified", "version": target_ver, "release_id": candidate_id, "reason": "upgrade verified"})
        return {
            "state": "production_verified",
            "status": "upgraded",
            "previous_id": previous_id,
            "previous_version": inst["version"],
            "release_id": candidate_id,
            "version": target_ver,
            "tag_name": rel["tag_name"],
            "trust": trust_report,
            "health_check": hc,
            "coverage": release.verify_coverage(paths, candidate_id),
        }
    finally:
        if services_stopped and "start_services" in hooks:
            try:
                hooks["start_services"]()
            except Exception:
                pass
        if tmp_dl is not None:
            shutil.rmtree(tmp_dl, ignore_errors=True)
        lock_cm.__exit__(None, None, None)


def rollback_upgrade(
    paths: AtlasPaths,
    *,
    confirm_rollback: Callable[[str], bool] | None = None,
    health_check: Callable[[AtlasPaths, str, str], dict[str, Any]] | None = None,
    service_hooks: dict[str, Callable[[], Any]] | None = None,
) -> dict[str, Any]:
    """Roll back to the previous managed release after checking idle state and owner confirmation."""
    worker_policy.check_not_worker()
    inst = detect_installation(paths)
    if not inst["self_upgrade_supported"]:
        raise AtlasError(
            f"rollback is supported for managed_runtime installations only (detected: {inst['method']})",
            "unsupported_install_method",
        )
    up_dir = _runtime_upgrade_dir(paths)
    up_dir.mkdir(parents=True, exist_ok=True)
    try:
        lock_cm = fsutil.file_lock(_lock_file(paths), blocking=False)
        lock_cm.__enter__()
    except BlockingIOError as exc:
        raise AtlasError("another upgrade operation is already in progress", "upgrade_in_progress") from exc

    hooks = service_hooks or {}
    services_stopped = False
    try:
        idle = check_idle(paths)
        if not idle["idle"]:
            raise AtlasError("Atlas is busy; cannot roll back right now: " + "; ".join(idle["reasons"]), "busy")
        current_id = inst["active_release_id"]
        if confirm_rollback is None or not confirm_rollback(current_id):
            raise AtlasError("rollback cancelled; nothing changed", "cancelled")
        if idle["scheduler_running"] and "stop_services" in hooks:
            hooks["stop_services"]()
            services_stopped = True
        try:
            res = release.rollback(paths)
        except release.ReleaseError as exc:
            raise AtlasError(str(exc), exc.code) from exc
        if services_stopped and "start_services" in hooks:
            hooks["start_services"]()
            services_stopped = False
        target_id = res["id"]
        rec = fsutil.read_json(paths.runtime / "versions" / target_id / "RELEASE.json", {}) or {}
        target_ver = str(rec.get("version") or "")
        hc_fn = health_check or _default_health_check
        hc = hc_fn(paths, target_id, target_ver) if target_ver else {"ok": True, "checks": []}
        _record_outcome(paths, {"state": "rolled_back", "release_id": target_id, "version": target_ver, "reason": "manual rollback"})
        return {
            "state": "rolled_back",
            "status": "rolled_back",
            "previous_id": res["previous"],
            "restored_id": target_id,
            "restored_version": target_ver,
            "health_check": hc,
        }
    finally:
        if services_stopped and "start_services" in hooks:
            try:
                hooks["start_services"]()
            except Exception:
                pass
        lock_cm.__exit__(None, None, None)


def recover_upgrade(paths: AtlasPaths, *, service_hooks: dict[str, Callable[[], Any]] | None = None) -> dict[str, Any]:
    """Recover from an interrupted upgrade transaction and clean leftover staging folders."""
    worker_policy.check_not_worker()
    up_dir = _runtime_upgrade_dir(paths)
    up_dir.mkdir(parents=True, exist_ok=True)
    try:
        lock_cm = fsutil.file_lock(_lock_file(paths), blocking=False)
        lock_cm.__enter__()
    except BlockingIOError as exc:
        raise AtlasError("another upgrade operation is already in progress", "upgrade_in_progress") from exc

    hooks = service_hooks or {}
    try:
        cleaned: list[str] = []
        versions = paths.runtime / "versions"
        if versions.is_dir():
            for tmp in versions.glob(f"{release.TMP_PREFIX}*"):
                if tmp.is_dir() and not platforms.is_link(tmp):
                    shutil.rmtree(tmp, ignore_errors=True)
                    cleaned.append(tmp.name)
        for dl in up_dir.glob("atlas-dl-*"):
            if dl.is_dir():
                shutil.rmtree(dl, ignore_errors=True)
                cleaned.append(dl.name)

        tx = fsutil.read_json(_tx_file(paths))
        if not isinstance(tx, dict) or tx.get("state") in ("committed", "rolled_back", "cancelled", "recovered", "recovered_externally"):
            return {"recovered": False, "state": "clean", "cleaned": cleaned, "detail": "no interrupted upgrade transaction"}

        prev_id = tx.get("previous_id")
        cand_id = tx.get("candidate_id")
        restored = None
        if prev_id and tx.get("state") in ("activating", "verifying", "rollback_failed"):
            try:
                release.activate(paths, prev_id)
                restored = prev_id
                if "start_services" in hooks:
                    hooks["start_services"]()
            except release.ReleaseError as exc:
                raise AtlasError(f"failed to restore previous release {prev_id}: {exc}", "recovery_failed") from exc
            if cand_id:
                _record_failed_release(paths, cand_id, f"interrupted upgrade recovered from state '{tx.get('state')}'", version=tx.get("candidate_version"))

        tx["state"] = "recovered"
        tx["restored_id"] = restored
        tx["recovered_at"] = events.now_iso()
        fsutil.write_json(_tx_file(paths), tx)
        _record_outcome(paths, {"state": "rolled_back" if restored else "blocked", "release_id": restored, "reason": "interrupted upgrade recovered"})
        return {"recovered": True, "state": "recovered", "restored_id": restored, "failed_id": cand_id, "cleaned": cleaned}
    finally:
        lock_cm.__exit__(None, None, None)


# ------------------------------------------------------------------ automatic upgrades

def stage_auto_enable(
    paths: AtlasPaths,
    *,
    channel: str = "stable",
    interval_hours: int = 6,
    auto_apply: bool = False,
) -> dict[str, Any]:
    """Stage owner-approved enablement of automatic update checks (and optional auto-apply)."""
    worker_policy.check_not_worker()
    if channel not in upgrade_versions.CHANNELS:
        raise AtlasError(f"unknown channel {channel!r}; expected one of {upgrade_versions.CHANNELS}", "invalid_channel")
    if not isinstance(interval_hours, int) or isinstance(interval_hours, bool) or not 1 <= interval_hours <= 168:
        raise AtlasError("interval_hours must be between 1 and 168", "invalid")

    policy = {
        **DEFAULT_POLICY,
        "enabled": True,
        "channel": channel,
        "interval_hours": interval_hours,
        "auto_apply": bool(auto_apply),
        "trusted_repo": upgrade_versions.TRUSTED_REPO,
    }
    grant = {
        "schema_version": 1,
        "active": True,
        "authorized_at": events.now_iso(),
        "policy_sha256": _policy_digest(policy),
        "trusted_repo": upgrade_versions.TRUSTED_REPO,
        "revocable_with": paths.command("upgrade auto disable"),
    }
    pf, gf = _policy_file(paths), _grant_file(paths)
    reasons = [
        f"allow periodic update checks against {upgrade_versions.TRUSTED_REPO} every {interval_hours}h on channel '{channel}'",
    ]
    if auto_apply:
        reasons.append("authorize unattended activation when (and only when) cryptographic release authenticity is verified")
    return changes.stage(
        paths,
        "upgrade.auto.enable",
        f"Enable automatic Atlas upgrade checks ({channel}, every {interval_hours}h)",
        [
            Op("write", str(pf), base=fsutil.digest_path(pf), mode=0o600,
               data=(json.dumps(policy, indent=2, sort_keys=True) + "\n").encode("utf-8"),
               note="upgrade policy"),
            Op("write", str(gf), base=fsutil.digest_path(gf), mode=0o600,
               data=(json.dumps(grant, indent=2, sort_keys=True) + "\n").encode("utf-8"),
               note="one-time revocable owner authorization grant"),
        ],
        approval_reasons=reasons,
        risk="high",
    )


def disable_auto(paths: AtlasPaths, *, unregister_service: bool = True, run_cmd=subprocess.run) -> dict[str, Any]:
    """Disable automatic upgrades, revoke the owner grant, and remove the updater timer (keeps Atlas & data)."""
    worker_policy.check_not_worker()
    pol = load_policy(paths)
    pol["enabled"] = False
    pol["auto_apply"] = False
    pf, gf = _policy_file(paths), _grant_file(paths)
    pf.parent.mkdir(parents=True, exist_ok=True)
    fsutil.write_json(pf, pol)
    if gf.exists():
        fsutil.write_json(gf, {"schema_version": 1, "active": False, "revoked_at": events.now_iso()})
    unreg = upgrade_plan.unregister_auto_schedule(paths, run=run_cmd) if unregister_service else {"removed": []}
    return {"enabled": False, "auto_apply": False, "grant_revoked": True, "unregistered": unreg}


def auto_schedule(paths: AtlasPaths, *, system: str | None = None, interval_hours: int | None = None) -> dict[str, Any]:
    """Return the OS-native timer plan for this installation (writes and registers nothing)."""
    pol = load_policy(paths)
    wrapper = str(upgrade_plan.recovery_wrapper_path(paths))
    return upgrade_plan.auto_schedule_plan(
        system or platforms.NAME,
        wrapper,
        sys.executable,
        str(paths.root),
        str(paths.home),
        interval_hours=interval_hours or pol["interval_hours"],
    )


def auto_status(paths: AtlasPaths) -> dict[str, Any]:
    """Read-only status of automatic upgrades (makes ZERO network requests)."""
    pol = load_policy(paths)
    inst = detect_installation(paths)
    gs = grant_status(paths, pol)
    last_outcome = fsutil.read_json(_outcome_file(paths))
    tx = fsutil.read_json(_tx_file(paths))
    failed = _load_failed_releases(paths)
    blockers: list[str] = []
    if not inst["self_upgrade_supported"]:
        blockers.append(f"install method '{inst['method']}' does not support managed self-upgrade")
    if not pol["enabled"]:
        blockers.append("automatic upgrades are disabled (default)")
    if pol["enabled"] and not gs["valid"]:
        blockers.append(gs["detail"])
    if not pol["auto_apply"]:
        blockers.append("auto_apply is false (check-only mode)")
    blockers.append("published releases do not yet include verified cryptographic publisher attestations (Sigstore/GitHub)")
    return {
        "enabled": pol["enabled"],
        "auto_apply": pol["auto_apply"],
        "channel": pol["channel"],
        "interval_hours": pol["interval_hours"],
        "require_idle": pol["require_idle"],
        "allow_major": pol["allow_major"],
        "allow_breaking_migrations": pol["allow_breaking_migrations"],
        "preserve_previous": True,
        "auto_rollback": True,
        "trusted_repo": pol["trusted_repo"],
        "grant": gs,
        "installation": inst,
        "unattended_ready": False,
        "unattended_blockers": blockers,
        "last_outcome": last_outcome,
        "active_transaction": tx if isinstance(tx, dict) and tx.get("state") in ("staging", "activating", "verifying", "rollback_failed") else None,
        "failed_releases": failed,
        "schedule_plan": auto_schedule(paths),
    }


def run_auto_tick(
    paths: AtlasPaths,
    *,
    fetcher: Callable[..., tuple[int, dict[str, str], bytes]] | None = None,
    downloader: Callable[[str, Path, int, int], int] | None = None,
    build_env: Callable[[Path], None] | None = None,
    verifier: Callable[..., dict[str, Any]] | None = None,
    health_check: Callable[[AtlasPaths, str, str], dict[str, Any]] | None = None,
    service_hooks: dict[str, Callable[[], Any]] | None = None,
) -> dict[str, Any]:
    """Scheduled entry point. Performs ZERO network access when disabled."""
    worker_policy.check_not_worker()
    pol = load_policy(paths)
    if not pol["enabled"]:
        return {"action": "noop", "reason": "automatic upgrades are disabled", "network_called": False}
    gs = grant_status(paths, pol)
    if not gs["valid"]:
        _record_outcome(paths, {"state": "blocked", "reason": gs["detail"]})
        return {"action": "blocked", "reason": gs["detail"], "network_called": False}
    check = check_for_updates(paths, channel=pol["channel"], fetcher=fetcher, verifier=verifier)
    if check["status"] != "update_available":
        return {"action": "checked", "network_called": True, **check}
    if not pol["auto_apply"]:
        _record_outcome(paths, {"state": "published", "version": check["selected"]["version"], "reason": "update available (check-only mode)"})
        return {"action": "notify_update_available", "network_called": True, **check}
    try:
        res = perform_upgrade(
            paths, channel=pol["channel"], unattended=True,
            fetcher=fetcher, downloader=downloader, build_env=build_env,
            verifier=verifier, health_check=health_check, service_hooks=service_hooks,
        )
        return {"action": "upgraded" if res["status"] == "upgraded" else res["status"], "network_called": True, **res}
    except AtlasError as exc:
        return {"action": "blocked", "network_called": True, "code": exc.code, "reason": str(exc)}
