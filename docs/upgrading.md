# Upgrading

An update replaces the program. It does not touch your home: agents, skills, settings and history stay as they are, including agents you copied from the starter set. If a new version changes a sandbox, Atlas may ask you to approve a check's extra access again.

Before updating, wait for running jobs (`atlas jobs`) and stop the scheduler (`atlas scheduler stop`).

## Self-upgrade command (`v0.5.0-alpha.4` and later)

Starting with `v0.5.0-alpha.4`, `atlas upgrade` (alias `atlas update`) reuses the managed-runtime installer to discover published GitHub releases, verify origin, checksums, and cryptographic build attestations, stage alongside the active release, confirm idle state, activate with owner confirmation, verify health, and roll back automatically on failure.

```sh
atlas upgrade --check
atlas upgrade --dry-run
atlas upgrade --version 0.5.0a3
atlas upgrade --rollback
atlas upgrade --recover
atlas upgrade auto status
atlas upgrade auto enable --channel stable --interval-hours 6
atlas upgrade auto disable
atlas update --check
```

Add `--json` for machine-readable output.

### Channels, network requests, and trust

- **Default settings:** automatic upgrades are **disabled**, the channel is **`stable`**, and Atlas makes **no background network requests**.
- **Explicit checks only:** only `atlas upgrade --check`, `atlas upgrade --dry-run`, `atlas upgrade`, or an explicitly enabled `auto` timer contacts `https://api.github.com/repos/BillyMRX1/atlas/releases`. Atlas uses unauthenticated requests and never reads `GITHUB_TOKEN`, `GH_TOKEN`, or harness credentials.
- **Channels:** `stable` accepts published final releases only; `preview` accepts published alpha, beta, rc, and final releases. Drafts, `.dev` builds, arbitrary tags, and ordinary `main` commits are always ignored.
- **Authenticity and identity:** downloaded archives are bound to the resolved Git tag commit (dereferencing annotated tags, never relying solely on `target_commitish`), checked against `SHA256SUMS` (required by default), validated against per-hop HTTPS redirects, checked for archive identity mismatch on existing `versions/<id>` folders, and inspected for unsafe paths/links before extraction. Because `SHA256SUMS` from the same release proves transfer integrity rather than independent publisher authenticity, **unattended activation fails closed** unless `gh attestation verify` confirms GitHub Artifact Attestations (Sigstore) signed by `BillyMRX1/atlas/.github/workflows/release.yml` on a GitHub-hosted runner (`--deny-self-hosted-runners`).
- **Strict health & fail-closed idle checks:** post-activation health verification requires exit code 0, non-empty valid JSON list output from `doctor --system`, required checks (`platform`, `home`) passing with zero problems, matching active symlink, executable path, CLI version/source, and service runtime consistency. Empty, malformed, or unexpected output is classified as `inconclusive`/`incomplete` and triggers automatic rollback. Idle checks reuse canonical `job_states.ACTIVE` (`starting` and `running`), fail closed on unreadable records, scheduler inspection errors, waiting executions, or cross-home project locks, and hold a cross-home maintenance gate (`atlas-runtime-maintenance`) across the idle-check-to-activation window so neither `runner` nor `scheduler` admits new work during the switch.
- **Service coordination:** running schedulers on macOS whose LaunchAgent targets `current/` with `ATLAS_SERVICE=1` are stopped, restarted, and verified on the new runtime automatically. LaunchAgents pinned to a fixed legacy runtime (or missing `ATLAS_SERVICE=1`), foreground unmanaged schedulers, and unsupported platforms return truthful `blocked`/`deferred` states with actionable instructions instead of claiming service consistency.
- **Deferral & recovery:** upgrades defer when jobs, scheduled runs, or shared resources are active. Every activation preserves the previous working release and installs a standalone stdlib-only `recover.py` helper outside `.venv` (using a system Python interpreter outside the managed runtime). `recover.py` coordinates on `upgrade.lock`, never treats `--json version` alone as commit proof, verifies the rollback target's SHA-256 manifest from `RELEASE.json`, updates `history.json` and `failed-releases.json`, clears stale maintenance holds, and drives interrupted transactions (including `verifying` and `committing`) to a deterministic terminal state.
- **Automatic timer & status:** `atlas upgrade auto enable` stages an owner-approved policy, digest-bound revocable grant (`changes.stage`), and standalone `recover.py`. It does not silently register an OS timer. `atlas upgrade auto status` separates preference enablement, owner authorization, recovery helper & independent Python readiness, timer registration, timer health, publisher verification availability, unattended eligibility, last check, and last upgrade. `atlas upgrade auto plan` prints the OS-native timer (`launchd`, `systemd --user`, or Windows Task Scheduler) without registering it. `atlas upgrade auto disable` revokes the grant, verifies removal of the OS timer (reporting failures honestly), and leaves Atlas and your home intact.
- **Installation types:** self-upgrade supports `managed_runtime` installations only. For `uv tool`, `scripts/install.py` virtual environments, `pipx`, and source checkouts, `atlas upgrade --check` reports the exact manual upgrade command instead of converting installation methods.

## Package

Get the new release into a new folder and run its installer there. It says which version it replaces.

```sh
sh install.sh
atlas setup --verify
atlas doctor
atlas sync --dry-run
atlas sync --apply
```

The last two show and repair harness entries. That is needed when the program's folder or the form of the entries changed; `atlas doctor` then says that an entry is out of date. With [several homes](homes.md), run them for each home that a tool is connected to. To go back, run the installer of the earlier release in the same way.

## Managed releases

For installations as in [several versions side by side](installation.md#several-versions-side-by-side-managed-releases).

```sh
atlas runtime install <repository> --ref <tag>
atlas runtime activate <release-id>
atlas runtime rollback
atlas runtime remove <release-id>
```

`install` checks nothing out in your repository and leaves the active release alone. `activate` verifies every file first.

## From 0.5.0a1

Nothing in your home changes, and the way back is open. What is new: on Linux and Windows, workers and checks can run now where the sandbox closes. Ask `atlas doctor --system`.

## From 0.1.0a1

It had no installer. If you installed it with uv, `sh install.sh` recognises and replaces it. Your home keeps its format. Agents that use shared skills need `atlas agents pin --all` once: until then, workers do not get those skills, and say so.

## Going back to an older version

Older versions do not know every setting of newer ones. What happens then:

| In your home | An older version |
|---|---|
| an agent with `required` | does not start it: "needs a newer Atlas". Come back to this version, or remove `required` and apply the agent |
| an agent without `required` | runs it as before, with the installed content of its skills or without skills |
| a `delivery` section in `config/policy.yaml` | versions before `delivery` refuse every run. Remove the section first |
| a profile with a setting that this version does not know | this version does not start the agent and names the setting |

After an upgrade from a version without approved skill content, run `atlas agents dependencies`, then `atlas agents pin --all` if you agree with the installed skills.

## Your home

The home has a format number. A program that is older than the home refuses to use it, and says so. Until 1.0, read the changelog before updating and keep a copy:

```sh
cp -Rp ~/.atlas ~/atlas-backup
```
