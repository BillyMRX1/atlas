# 0017 Self-upgrade and automatic update checks

**State:** proposed. **Kind:** new decision. **Date recorded:** 2027-01-02. **Replaces:** none.

**Context.** Atlas installs side-by-side immutable releases under `paths.runtime` (default `~/.local/share/atlas`) via `release.py`, and also supports `uv tool`, `scripts/install.py` virtual environments, `pipx`, and source checkouts. Prior to this decision, `docs/security-model.md` stated Atlas never checks for updates, and upgrading required manually cloning a tag and running `atlas runtime install` / `atlas runtime activate` or re-running the installer. Earlier preview releases (`v0.5.0-alpha.1`–`v0.5.0-alpha.3`) shipped `SHA256SUMS` without independent cryptographic build provenance; starting with `v0.5.0-alpha.4`, `.github/workflows/release.yml` adds least-privilege GitHub Artifact Attestations (Sigstore).

**Problem.** Users want a safe, unified way to discover published releases, preview upgrades, stage and verify candidates, roll back cleanly, and optionally opt into periodic update checks — without weakening owner approvals, introducing a second package manager, trusting same-release checksums as publisher proof, or making unsolicited network calls.

**Options.**
1. *Keep upgrades purely manual.* Lowest code footprint, but forces users to manually track GitHub tags, normalize tag vs Python versions (`v0.5.0-alpha.3` vs `0.5.0a3`), and manually verify release health and rollback.
2. *Unconditional background auto-updater trusting `SHA256SUMS`.* Convenient, but violates Atlas's no-unsolicited-network guarantee and treats a same-release hash file as publisher authenticity (vulnerable to compromised release assets or account takeover).
3. *First-class optional upgrade system (`upgrade*` modules) reusing `release.py`, with opt-in checks and fail-closed unattended authenticity gates.* Reuses existing side-by-side runtime storage, preserves owner approval for activation and policy changes, ships disabled by default (`enabled: false`, `channel: stable`, zero background network access), supports manual upgrades with `SHA256SUMS` verification + explicit warning, and blocks unattended activation until cryptographic publisher authenticity (GitHub Artifact Attestations / Sigstore) is verified.

**Decision.** Adopt option 3 as optional group `[groups.upgrade]` (`upgrade`, `upgrade_versions`, `upgrade_trust`, `upgrade_plan`) behind `api.py` and exposed via `atlas upgrade` and its alias `atlas update`.
- Reuse `release.py` (`install_archive`, `verify`, `verify_coverage`, `activate`, `rollback`, `history`) — no second package manager.
- Default public policy: `enabled: false`, `channel: stable`, `interval_hours: 6`, `require_idle: true`, `allow_major: false`, `allow_breaking_migrations: false`, `preserve_previous: true`, `auto_rollback: true`, `auto_apply: false`.
- Unauthenticated public GitHub Releases API discovery only; never read `GITHUB_TOKEN`, `GH_TOKEN`, or harness credentials.
- Distinguish five trust dimensions: `origin`, `download_integrity`, `publisher_authenticity`, `release_authorization`, and `installed_and_dependency_integrity`. Treat `SHA256SUMS` alone as `unverified_sha256_only`, never sufficient for unattended activation.
- Require owner-channel approval (`changes.stage` with `risk="high"` and interactive TTY confirmation) to enable automatic upgrades or activate manual upgrades; deny delegated workers on all mutating upgrade operations.
- Bind auto-upgrade grants to the exact SHA-256 digest of the approved policy (`auto-grant.json`).
- Run a 14-step transactional lifecycle with an exclusive advisory lock, cross-home maintenance gate (`atlas-runtime-maintenance`), isolated candidate smoke check, fail-closed idle-only deferral (reusing `job_states.ACTIVE`), strict post-activation health verification (`healthy` | `failed` | `incomplete` | `unsupported` | `inconclusive`), automatic rollback on failed health checks, failed-release suppression, managed scheduler service coordination (or truthful `blocked`/`deferred` for pinned/unmanaged/unsupported services), and a standalone stdlib-only `recover.py` wrapper outside `.venv` using an independent Python interpreter and shared recovery state machine.
- Support self-upgrade only for `managed_runtime` installations; report accurate manual commands for `uv_tool`, `installer_venv`, `pipx`, and `source_checkout` without silently converting between methods.
- Register OS-native timers (`launchd`, `systemd --user` timer, Windows Task Scheduler) only through explicit user action; `auto enable` and `auto plan` never register silently.

**Why.** Preserves Atlas's security boundaries, zero-default-network guarantee, modular architecture, and zero new third-party dependencies while delivering full transactional upgrade and rollback support today and a fail-closed path to signed unattended upgrades later.

**Consequences.**
- Easier: discovering releases, checking compatibility, staging/activating/rolling back managed runtimes, recovering from interrupted switches.
- Harder: unattended activation stays blocked until release-side GitHub Artifact Attestations / Sigstore signing workflow is approved and enabled.
- Never allowed: weakening `runtime activate` owner confirmation, enabling auto-updates by default, installing timers silently, using harness credentials for release checks, or treating `SHA256SUMS` alone as publisher authenticity.

**Compatibility.** No change to `HOME_SCHEMA` (remains `1`). Existing `atlas runtime` commands stay unchanged. New `atlas upgrade` and `atlas update` commands are additive.

**Checked by.** `tests/test_upgrade_versions.py`, `tests/test_upgrade_trust.py`, `tests/test_upgrade.py`, `tests/test_upgrade_cli.py`, `python3 dev/check.py`.
