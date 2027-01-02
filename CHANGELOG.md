# Changelog

## 0.5.0a4 (tag `v0.5.0-alpha.4`), 2027-01-02

Preview release introducing the self-upgrade and optional automatic update system plus tag-triggered GitHub Artifact Attestations.

- **Self-upgrade and automatic update checks ([decision 0017](docs/decisions/0017-self-upgrade-and-automatic-updates.md)):** added optional `[groups.upgrade]` modules (`upgrade`, `upgrade_versions`, `upgrade_trust`, `upgrade_plan`) and CLI commands `atlas upgrade` / `atlas update` supporting `--check`, `--dry-run`, `--version`, `--channel` (`stable` | `preview`), `--rollback`, `--recover`, `--retry-failed`, `--allow-major`, and `auto enable|disable|status|plan|tick` with `--json`.
- **Reuses `release.py`:** added `release.install_archive`, `release.history`, and `release.verify_coverage` (explicitly noting `.venv` exclusion and `uv.lock` digest) without introducing a second package manager or new dependencies.
- **Security and authenticity:** unauthenticated public GitHub Releases API discovery (never reads `GITHUB_TOKEN`, `GH_TOKEN`, or harness credentials), normalized PEP 440 / SemVer ordering (`v0.5.0-alpha.3` == `0.5.0a3`, `a9 < a10`), archive traversal/link checks, SHA-256 verification before atomic commit, strict distinction between `SHA256SUMS` integrity and independent cryptographic publisher authenticity (unattended activation fails closed until GitHub Artifact Attestations / Sigstore provenance exists), automatic upgrades disabled by default with zero unsolicited network calls, owner-channel digest-bound grant (`auto-grant.json`), worker denial on all mutating upgrade operations, idle-only deferral, automatic rollback on failed health checks, failed-release suppression, and standalone stdlib-only `recover.py` outside `.venv`.
- **Audit hardening (Revision 2.8A.6):** hardened post-activation `verify_production_health` (`healthy` | `failed` | `incomplete` | `unsupported` | `inconclusive`, never accepting empty/malformed output), made `check_idle` fail closed reusing canonical `job_states.ACTIVE` (`starting` and `running`) with cross-home `atlas-runtime-maintenance` gating in `runner.start()` and `sched.admission.Admission.decide()`, unified the transaction recovery state machine across `upgrade.py` and stdlib-only `recover.py` (with `upgrade.lock` coordination, SHA-256 rollback target verification, independent Python selection, and no `--json version` false commits), added real scheduler service inspection and macOS `launchd_current` stop/start/verify coordination (returning truthful `blocked`/`deferred` for pinned legacy/unmanaged/unsupported services), separated all nine `auto status` dimensions and staged `recover.py` during `stage_auto_enable`, verified OS timer removal errors in `disable_auto`, bound `release.install_archive` to `archive_sha256` with `identity_mismatch` rejection on silent reuse, added per-hop HTTPS redirect validation and `resolve_tag_commit()` (dereferencing annotated tags instead of trusting `target_commitish`), required `SHA256SUMS` by default, deduplicated `upgrade`/`update` parser registration in `cli.py` (with `dev/check.py` loop tracking), and expanded the least-privilege GitHub Artifact Attestations proposal in `docs/releasing.md`.
- **Final activation & updater corrections (Revision 2.8A.7):** made `check_idle()` fail closed on unknown runner job statuses (reusing `job_states.ENDED`) and scheduler status dicts missing boolean `running` (including `{}`), validated real `location` / `source` in `verify_production_health()`, separated runtime switching (`switched`) from health verification (`health_verified`) across `rollback_upgrade()`, automatic rollback in `perform_upgrade()`, `recover_upgrade()`, and standalone `recover.py` (new terminal states `rollback_unhealthy` and `recovered_unhealthy`), and made `atlas upgrade --rollback` / `--recover` / upgrade return exit code `2` whenever health verification fails or is inconclusive.
- **GitHub Artifact Attestations (`.github/workflows/release.yml`):** added a least-privilege, tag-only (`v*`) workflow that builds wheel, sdist, and `SHA256SUMS` from the committed tag tree and attests them with `actions/attest-build-provenance` (pinned by commit SHA; top-level `contents: read`, job-scoped `id-token: write` and `attestations: write`, no secrets, no pull-request trigger, no PyPI upload). `upgrade_trust.verify_publisher_authenticity()` enforces `--repo`, `--signer-workflow`, and `--deny-self-hosted-runners`, while `auto_status()` reports actual `gh` verifier availability.
- **Cross-platform CI:** added `tests/test_upgrade_versions.py`, `tests/test_upgrade_trust.py`, `tests/test_upgrade.py`, and `tests/test_upgrade_cli.py` to `.github/workflows/tests.yml`.

## 0.5.0a3 (tag `v0.5.0-alpha.3`), 2027-01-02

Prepared as the first Apache-2.0 open-source preview release.

- **License (Apache License 2.0):** added unmodified Apache License 2.0 (`LICENSE`), `NOTICE` (`Atlas`, `Copyright 2026-2027 Brilian Ade Putra`), `License-Expression: Apache-2.0` package metadata, and updated contributor guidance ([decision 0016](docs/decisions/0016-apache-2-0-license.md)). Previously published `v0.5.0-alpha.1` and `v0.5.0-alpha.2` assets predate license selection.
- **Verification and accounting integrity (`strictly_verified_coverage`):** added strict evidence accounting beside the unchanged older measure ([decision 0015](docs/decisions/0015-strict-verification.md)). Enforces persistent, monotonic unresolved failures (`tests_failed`, test-based `verification_category`/`check_kind`, `tests_required: true`), single unified execution binding and acceptance-time event ordering (rejecting `locality_conflict`, ambiguous multi-attempt bindings, and future attempts), artifact fingerprint consistency against recorded worker content (retaining singular `artifact_fingerprint` under `_strict_artifact_fingerprint` for strict checks only so legacy attribution matches `v0.5.0-alpha.2`), checks across all known author identities (`author`, `authored_by`, `model`), non-succeeded attempt denial, cross-task `evidence_ref` replay denial, conflicting duplicate `acceptance_id` denial, and separation of `independently_accepted_weight`, `self_accepted_weight`, `unknown_accepter_weight`, `unknown_author_weight`, `unresolved_execution_binding_weight`, `verified_with_executed_tests_weight`, and `verified_without_test_count_weight`.
- **Verified runs (`verify_loop.py`):** verdicts claim only steps that actually passed, report skipped steps and failed advisory `deterministic_checks`, and record `verifier_kind`, `verifier`, `tests_executed`, and `checks_skipped` in the ledger.
- **Documentation & tests:** redesigned `README.md` with categorized `AVAILABLE TODAY`, `EXPERIMENTAL`, `PLANNED`, and `UNSUPPORTED OR REFUSED` tables, a multi-tool/no-local-AI workflow separating preview (`--dry-run`), staging, inspection (`atlas changes show`), and approval/apply, and clarified that `atlas resources` currently manages local coordination and locks; added portable contribution invariant tests (`tests/test_contribution_invariants.py`); extended cross-platform CI to run portable contribution and release-document checks on Windows, Linux, and macOS; fixed `tests/test_linux_page.py` so future releases do not fail the historical `0.5.0a2` Linux/bubblewrap check; refreshed `uv.lock`.

## 0.5.0a2 (tag `v0.5.0-alpha.2`), 2027-01-01

The second preview, for evaluation: workers and sandboxed checks on Linux and Windows. The systems are still not equal: [known limits](README.md#known-limits).

- **Linux:** local workers with Pi and sandboxed checks (`atlas verify`) run confined with bubblewrap. What to install, what is protected, and what is still refused: [docs/linux.md](docs/linux.md). Schedules can start them too: the scheduler now reads the memory pressure of Linux and Windows.
- A writing worker on Linux works on a copy of the project, and Atlas brings the allowed changes back afterwards. A file that changed in the project meanwhile keeps the project's version, and the job ends with `workspace_conflict` and names the folder with the worker's version.
- **Windows:** local workers with Pi and sandboxed checks (`atlas verify`) run in a sandbox made of Windows' own parts, also from a schedule, where a short trial on your computer shows that it closes. No administrator rights are needed. The first worker after an installation can take more than five minutes to start. Seen on GitHub's Windows Server 2025 and on one Windows 11 computer, there also in its owner's desktop session: [docs/windows.md](docs/windows.md).
- **Windows over SSH:** a session over SSH, and a service, has no desktop of a person. Atlas gives the container of the run a few rights to that invisible session, and takes them back at the end: to start and to make windows, but not the clipboard, the screen, or the keys of others. Tried on GitHub's Windows Server 2025 through a real SSH server, with an administrator account and with an ordinary one. If the trial still fails, Atlas refuses as before.
- **Linux:** Codex works as a worker, always with its limits to the project, also when the agent does not ask for them. Before every run Codex must prove that its own sandbox starts a command, and refuses to read or change a file outside and to list `/tmp` and `/var/tmp`. Tried with Codex 0.180.0 without an account: its sandbox on real Linux machines, not a whole task. It needs user namespaces, as bubblewrap does. Pi's `grep` and `find` work there when Atlas finds `rg` and `fd`, and are copied into the folder of the run.
- **`atlas qa` and `atlas runtime`:** Android apps in an emulator work on every system, since Atlas only speaks to them through `adb`; iOS needs a Mac; a desktop build is refused on every system, because it would run with the user's own rights. `atlas runtime` supports several versions side by side on Windows too, with a directory junction instead of a link; switch and go back included.
- **Verification kits** for Windows, Linux and macOS on the release page: they try Atlas and its sandbox on your computer, in a temporary folder, and remove everything. They overwrite no file of yours, count a skipped test as not checked, and say whether something was left. `START-HERE.cmd --at-desktop`, typed over SSH, runs the Windows kit in the desktop session of the same person, if they are logged in. Kits of development versions (`.dev` in the name) have faults: do not use them.
- A worker that was lost now says where its changes are.
- **Corrected on Windows:** a command such as `atlas cancel` no longer fails with "permission denied" when another Atlas process replaces the same record at that moment.
- **Corrected:** deleting a temporary folder changes no permissions outside it.
- A list of what works on which system, `dev/capabilities.toml`, is checked by `python3 dev/check.py` and fills the table in [docs/platforms.md](docs/platforms.md).
- **Corrected on Windows,** found on a Windows 11 computer: a worker no longer hangs with a busy processor when the model uses `grep` or `find`: programs that Node starts in the container write into files instead of pipes, and the two tools are offered where `rg` and `fd` are found; the program copies of a run, 136 MB and more, are deleted when it ends, also read-only files; a scheduled worker is no longer refused because of a missing processor name; a session without a desktop, for one over SSH, no longer ends with `nonzero_exit`; checks with pytest run with Python 3.13 also where `nul` can be opened; a project file that is open elsewhere is named; a link that Windows does not follow is refused in words.
- **Corrected:** the self-check (`atlas setup --verify`) works when the home it tests in is another folder than your `HOME`.
- **Corrected:** a worker's changes over 200,000 files or 4 GB are not brought back from its copy.

## 0.5.0a1 (tag `v0.5.0-alpha.1`), 2026-12-31

The first published preview, for evaluation. The versions between 0.1.0a1 and this one were not published.

**New**
- **Installer:** `install.sh` and `install.cmd` show a plan, ask, install for your account with uv or in an environment of their own, replace an earlier version, and remove it again. [AI-INSTALL.md](AI-INSTALL.md) lets an AI coding tool do it.
- **`atlas setup`:** creates the home, says what works on this system, which AI tools were found and what is next. `--verify` tries the installation in a throwaway home. `--report FILE` writes it down without keys and private names.
- **Linux and Windows:** everything except workers and sandboxed checks, which Atlas refuses there: [docs/platforms.md](docs/platforms.md).
- **What a worker gets:** an agent's skills and reference files arrive in its task, up to a size limit, and the job says what was left out. An agent can demand skills, references and limits with `required`; without them it does not start.
- **Approved skill content:** approving an agent records a fingerprint of its shared skills. Workers get that content until you accept a change: `atlas agents dependencies`, `atlas agents pin`.
- **Work on request:** `atlas run --reference`, and an interface for [companion programs](docs/companion-programs.md).
- **Verified runs:** `atlas run --verify` repairs within a budget, notices weakened tests, and continues after an interruption with `--resume`; `atlas loops` lists them.
- **Shared plans (optional, off):** [continuity](docs/continuity.md) of a project's tasks between tools.
- **Review without a model:** `atlas review` names file and line and gives each change an id.
- **Contribution records:** who did which part of a project's work, counted only for work that was checked.
- `atlas jobs ID --brief`, `atlas context preview`, `atlas scheduler plan`, `atlas resources queue`.

**Changed**
- A worker needs a sandbox that Atlas can rely on. Codex as a worker needs version 0.169.0 or later.
- `--json` also works at the end of `atlas setup` and `atlas doctor`.
- Files named on the command line that are missing or not valid give a message and not a Python error.

**Corrected**
- Scheduler: with a Python that has an older SQLite, for example 3.12.10 from python.org, a job could stay `queued` for Atlas although it had finished.
- On Windows, output to a file or another program is UTF-8. Before, a name outside the Western character set ended Atlas with a Python error.
- On Windows, projects with paths such as `C:\work` can be registered.

**For contributors**
- [AGENTS.md](AGENTS.md), `docs/development/` and `docs/decisions/`; `python3 dev/check.py` enforces the structure.

**Known limits**
- No workers and no sandboxed checks on Windows and Linux.
- No AI tool has been connected on Windows or Linux yet. Cloud workers were tested with stand-in programs only.
- You start the scheduler yourself. No license has been chosen.

**Upgrade and going back:** [docs/upgrading.md](docs/upgrading.md). From 0.1.0a1, run `atlas agents pin --all` once if your agents use shared skills.

## 0.1.0a1 (not released)

First version prepared for the public.

### Added

- Shared agents, skills and MCP tools for Claude Code, Codex, Antigravity, Pi and OpenCode. What was tested: `docs/compatibility.md`.
- Delegated runs with worker policies, project permissions and a macOS sandbox for local workers.
- Sandboxed verification and an optional repair loop.
- Scheduler with approvals, resource limits, quota limits and an inbox.
- Staged changes with approval, backup and recovery; a local web page.
- `atlas starter`: five example agents and two skills, installed only when you add them.
- `atlas skills delete` and `atlas schedule template`.
- `atlas version` and `atlas doctor --system`.
- Installation as a Python package, besides managed releases.
- For local model servers: `health_path`, `max_concurrent_runs`, `model_processes` and `keychain:` key references.

- Work on request: schedules with trigger `manual`, declared inputs, request limits and promised output files.
- For programs around Atlas (`docs/companion-programs.md`): `atlas schedule events`, `atlas schedule run --reference`, `atlas schedule logs --artifact … --save`, `atlas run --reference/--no-tools/--discard-trace`, `atlas jobs --reference`, and `interface` in `atlas version`.
- `config/commands.d/`: one file of commands per integration.
- Exit code 65 in work on request: the program refuses these inputs. Such a run does not count towards pausing the schedule.
- `extend: {gpu: true}` for commands and checks: Metal without a window, after your approval. A Python environment outside the project keeps its packages.
- Waiting for a busy local model: `atlas run --queue SECONDS --priority …` and `queue` in the policy. Turns go by urgency and arrival, and nobody waits forever. Without a setting a busy model is refused as before.
- An interrupted model switch is finished by the next run or by `atlas resources recover`; `atlas resources status` tells busy, switching, loading, reserved, offline, failed and stale apart. An on-demand server that outlived its guardian is ended by the recovery, and only that one. Before a switch, Atlas waits for programs that still use the main server.
- `--home` for `atlas` and `atlas-mcp`, and guides for customizing Atlas, several homes, compatibility and maintaining.

### Fixed before the first release

- A program that a worker started and detached could run on after its job had ended, and change files. Atlas now ends everything a local worker, check or command started, however the run ends, and what it can recognise of a cloud worker's children (`docs/security-model.md`, "When a run ends").
- A local worker whose watching process was killed ran on without a time limit. It is now ended at once.
- A project that contained the Atlas home let a local worker read Atlas's state, logs and backups; writing was refused. The kernel rules for protected places closed writing but not reading.
- The kernel rules of local workers now also close stricter projects inside the folder, besides the refusal before the start.
- `atlas skills delete` did not name the agents that use the skill.
- `atlas --json schedule logs <run> --artifact <name>` ignored `--artifact`. It now returns the artifact.
- A run without tools is refused for workers that cannot do it, instead of ignoring the restriction.
- `atlas doctor --system`, `atlas models` and `atlas resolve` say whether Atlas accepts delegated runs on a provider, and why not. Before, an authorized provider without a sandbox or with an old Codex was called ready.
- The web page no longer shows a command for the standard home if it cannot find out which home it serves.
- A requested run starts within about a second instead of at the scheduler's next round.
- Stopping the program that asked for an on-demand model could also end the process that brings the main model back, and its hold then blocked every later local run. That process now runs on its own and finishes, writes its outcome to `model-switch.log`, and a refusal names a hold left by a job that has ended and how to remove it. The main model is also started again if the on-demand server ends at the very moment Atlas stops it.
- Codex workers got the MCP servers, plugins and connectors from your Codex settings. The Atlas gateway among them could have been used to start further workers. They are now switched off for workers, and a run is refused if that fails or if Codex is older than 0.169.0.
- Connected tools always opened `~/.atlas`, even if they were connected from another home. Entries now name their home. If you tried an earlier build, run `atlas sync --apply`.

### Known limits

- macOS only. No background service for the scheduler. Desktop QA always refuses to start an app.
