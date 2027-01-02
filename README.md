<a name="atlas"></a>

<h1 align="center">
  <img src="docs/brand/atlas-titan-banner.svg" alt="Atlas — Your agents. Your models. Your rules." width="100%">
</h1>

[![Preview Release](https://img.shields.io/badge/release-v0.5.0--alpha.4-blue)](https://github.com/BillyMRX1/atlas/releases/tag/v0.5.0-alpha.4)
[![CI](https://github.com/BillyMRX1/atlas/actions/workflows/tests.yml/badge.svg)](https://github.com/BillyMRX1/atlas/actions/workflows/tests.yml)
[![License](https://img.shields.io/badge/license-Apache--2.0-green)](LICENSE)

A portable orchestration layer for the AI coding tools you already use.

Define your specialists once. Reuse them across tools. Delegate work, preserve context and verify results while staying in control.

> **Preview release (`v0.5.0-alpha.4`, version `0.5.0a4`).** Expect changes before `1.0`. This release is prepared under the Apache License 2.0; earlier preview releases (`v0.5.0-alpha.1` and `v0.5.0-alpha.2`) predate license selection. See [License](#license).

Platform guides: [Windows](docs/windows.md) · [Windows evaluation](docs/windows-evaluation.md) · [Linux](docs/linux.md) · [All systems](docs/platforms.md).

## Why Atlas exists

Modern development often spans multiple AI coding tools—each with its own instruction format, skill folder, MCP configuration and permission model. Maintaining specialist roles separately across tools causes drift, duplicated setup and unclear boundaries.

- **Without local AI (ordinary laptops):** Define specialists once, load them into Claude Code, Codex, Pi, OpenCode or Antigravity, share MCP tools through one gateway and keep explicit approval gates over changes.
- **With local AI hardware:** Optionally delegate bounded, sandboxed tasks to local OpenAI-compatible model servers (for example llama.cpp, Ollama or LM Studio) via Pi, keeping routine work private and under a kernel sandbox.
- **With multiple subscriptions or approved APIs:** Keep explicit policy control over which provider and model each session or project may use, with no silent fallback and no unauthorized cross-account consumption.
- **Portable by design:** An agent is a readable local folder—copy it, review it, version it or delete it. No Atlas account, no mandatory server and no telemetry.

## A real-world workflow

Suppose you work on an ordinary laptop with both Claude Code and Codex subscriptions—and no local AI hardware:

1. **Add a specialist once:** copy an example role (`code-reviewer`) into `~/.atlas`—or write your own plain-text folder.
2. **Preview, stage, review and apply tool integrations:**
   - Preview without modifying tool settings: `atlas install claude --dry-run` (same for `codex`).
   - Stage the proposed change (creates a backup plan): `atlas install claude`.
   - Find the staged change ID: `atlas changes list`.
   - Inspect the actual staged diff: `atlas changes show <change-id>`.
   - Apply after review and approval: `atlas changes apply <change-id>`.
   A `--dry-run` only previews; nothing is connected until you review and apply the staged change.
3. **Use the same specialist in both tools:** load it inside either session (`atlas agents load code-reviewer`) using that tool's own model and subscription—no duplicate prompt files, no separate MCP configs and no extra model call.
4. **Optionally delegate bounded tasks:** when you explicitly authorize a worker, run `atlas run code-reviewer --cwd . --task "..."` and inspect its execution status, verification verdict and contribution record separately.

## What Atlas can do today

### Available today

| Category | What works now |
|---|---|
| **Portable capabilities** | Folder-based agents and `SKILL.md` skills synced across supported tools; approved skill-content pinning; local MCP gateway (`atlas-mcp`). |
| **Change control & security** | Staged changes with owner approval codes and backups; project permissions and deny rules; secret redaction; mandatory kernel sandboxing for local workers and checks. |
| **Delegation & workers** | Policy-controlled delegation (`inherit`, `local_only`, `fixed_worker`, `approved_pool`, `direct_only`); sandboxed local Pi workers and `atlas verify` on macOS, Linux (bubblewrap, CI verified) and Windows (AppContainer, CI + 1 Win 11 PC verified); Codex workers on macOS and Linux. |
| **Verification & tracking** | `atlas run --verify` repair loops; `atlas review` static checks; optional file-based project continuity (`.ai/tasks.json`); contribution ledger with strict verification metrics. |
| **Operations & runtime** | Local web UI (`atlas gui`); foreground scheduler; local resource coordination and locks (`atlas resources`); side-by-side `atlas runtime` versions with rollback; `atlas upgrade` / `atlas update` for managed runtimes with opt-in checks and GitHub Artifact Attestation verification (`--deny-self-hosted-runners`). |

### Experimental, planned and unsupported

| Status | Capability |
|---|---|
| **EXPERIMENTAL** | Android emulator and iOS Simulator QA checks (`atlas qa`); verification kits for checking sandbox behavior on fresh machines. |
| **PLANNED** | Cross-harness resource discovery, usage/quota awareness and transparent recommendation/routing (design only—not yet implemented); Linux seccomp filter; faster Windows worker cold-start; Codex real-account verification on Linux; optional background scheduler service; shareable agent/skill export bundles. See [Roadmap](ROADMAP.md). |
| **UNSUPPORTED OR REFUSED** | Automatic cross-subscription model routing; silent provider fallback; Codex and Claude workers on Windows; Claude workers on Linux; OpenCode as a delegated worker (skill integration only); desktop app QA launching; Atlas accounts, cloud servers or telemetry; unsandboxed workers where `sandbox_required` holds. |

## Quick start

Atlas requires [uv](https://docs.astral.sh/uv/) or Python 3.12 to 3.14.

### Install by hand

**macOS and Linux:**

```sh
git clone --branch v0.5.0-alpha.4 https://github.com/BillyMRX1/atlas.git
cd atlas
sh install.sh
```

**Windows (PowerShell):**

```powershell
git clone --branch v0.5.0-alpha.4 https://github.com/BillyMRX1/atlas.git
cd atlas
.\install.cmd
```

The installer previews every action, asks before making changes, installs for your account only and leaves existing tool settings untouched. Without Git, download *Source code (zip)* from the [release page](https://github.com/BillyMRX1/atlas/releases/tag/v0.5.0-alpha.4).

### Install with your AI coding agent

Point Claude Code, Codex, Antigravity, Pi, OpenCode or another CLI agent at [AI-INSTALL.md](AI-INSTALL.md) using the ready-to-copy prompt in that guide.

### First useful result (no model required)

```sh
atlas setup                        # create ~/.atlas and check what works on this system
atlas setup --verify               # test this installation inside a throwaway home
atlas starter add code-reviewer    # copy an example specialist agent into your home
atlas agents load code-reviewer    # print the instructions your coding tool receives
atlas install claude --dry-run     # preview only (does not modify any tool settings)
```

When you are ready to connect a tool, stage with `atlas install claude`, find the ID with `atlas changes list`, inspect the diff with `atlas changes show <change-id>`, and apply after review with `atlas changes apply <change-id>`.

Continue with the [five-minute quickstart](docs/quickstart.md) for projects, skills and owner approvals.

## Supported harnesses and platforms

### Coding tool integrations and worker support

| Tool | Shared instructions, skills & MCP | Delegated worker (`atlas run`) |
|---|---|---|
| **Claude Code** | Skills, MCP, instructions block (tested on macOS) | macOS only, requires explicit opt-in (no Atlas kernel sandbox); refused on Linux/Windows |
| **Codex** | Skills, MCP, instructions block (tested on macOS) | macOS and Linux (sandboxed inside project); refused on Windows |
| **Pi** | Skills, MCP, instructions block (tested on macOS) | macOS, Linux and Windows with local OpenAI-compatible model servers inside Atlas's sandbox |
| **Antigravity** | Built in (not verified signed in) | macOS only, requires explicit opt-in (no Atlas kernel sandbox); refused on Linux/Windows |
| **OpenCode** | Skills integration (not verified end-to-end) | **No** (not implemented as a delegated worker) |
| **Cursor / other MCP clients** | [Manual MCP config](docs/harnesses.md#cursor-and-other-mcp-clients) (untested) | **No** |
| **Shell / CLI** | Via `atlas` command | **No** |

### Operating systems

| Capability | macOS (Apple silicon) | Linux (x86-64) | Windows (x86-64) |
|---|---|---|---|
| Installer, home, agents, skills, MCP gateway, `atlas gui`, `atlas runtime` | works | works (CI) | works (CI) |
| Local workers (Pi) & sandboxed checks (`atlas verify`) | works | works (CI, bubblewrap verified) | works (CI + 1 Win 11 PC, AppContainer verified) |
| Codex worker | works (stand-in tested) | sandbox verified (CI); no real-account task yet | **no** |
| Claude / Antigravity worker | opt-in only (no Atlas sandbox) | **no** | **no** |
| Interactive terminal approvals & connected tools | works | not yet verified at a desktop | not yet verified at a desktop |

### Known limits

This is an alpha preview, not production software. Operating systems are not yet equal: Codex and Claude workers are refused on Windows, Claude workers are refused on Linux, and Codex on Linux has passed sandbox verification in CI without a real-account task yet. First local worker startup on Windows can take over five minutes while tools are copied (subsequent runs are faster). See [docs/platforms.md](docs/platforms.md) for full details and [docs/compatibility.md](docs/compatibility.md) for tested versions.

## How orchestration works today

Today Atlas provides **explicit, policy-controlled delegation**—not autonomous cross-subscription routing:

- You declare providers in `~/.atlas/config/providers.yaml` (none are enabled by default).
- Session and project `worker_policy` rules (`inherit`, `local_only`, `fixed_worker`, `approved_pool`, `direct_only`) enforce what may run. Project policies act as hard ceilings.
- `atlas resolve` explains which provider and model would run and every blocker before starting a process.
- If a chosen worker is unavailable, blocked by policy, or fails sandbox verification, Atlas stops and reports why. It never silently switches providers or spends another subscription.
- Execution (`succeeded`), delivery, verification and acceptance are tracked separately in the contribution ledger.

Intelligent recommendation and routing across authorized harnesses, accounts and quota windows is currently under design and not yet implemented.

## Local and cloud execution options

Local inference is completely optional. Atlas works with:

- **Cloud coding tools only:** Use `load` mode and the MCP gateway inside the tool you already subscribe to, or explicitly authorize supported cloud workers.
- **Local models only:** Connect Pi to any local OpenAI-compatible server (`llama.cpp`, Ollama, LM Studio) on `127.0.0.1`.
- **Hybrid:** Keep interactive architecture/review in your leading harness while delegating bounded tasks to approved local or cloud workers under explicit policy.

See [docs/providers.md](docs/providers.md) for configuration recipes.

## Security model and permissions

- **Staged changes & approvals:** Any change widening permissions, modifying active agents or installing integrations is staged as an exact plan and requires explicit owner confirmation.
- **Kernel sandboxing:** Local workers and `atlas verify` run under Seatbelt (macOS), bubblewrap (Linux, on a disposable copy) or AppContainer (Windows, on a disposable copy). If the sandbox cannot be proven on that host, Atlas refuses to run.
- **Secret handling:** Keys are referenced rather than embedded in defaults, and known credential patterns are redacted from stored output.
- **Honest boundaries:** An agent *loaded* into an external tool runs with that tool's permissions. Atlas does not protect against unrestricted processes you choose to run yourself.

Read [docs/security-model.md](docs/security-model.md) before enabling write access. Report vulnerabilities privately per [SECURITY.md](SECURITY.md).

## Architecture overview

Atlas is a single Python package (`core/atlas_core`) with strict downward-only import rules checked by `python3 dev/check.py` and no mandatory database or daemon.

```mermaid
flowchart LR
  T["Your AI tools & terminal"] <--> A["<b>Atlas</b><br/>policy, approvals, resolver,<br/>sandbox, ledger"]
  H[("~/.atlas home<br/>agents, skills, config")] <--> A
  A --> S["Your MCP servers"]
  A --> V["Sandboxed checks<br/>(atlas verify)"]
  A --> L["Local worker (Pi)<br/>(sandboxed)"] --> M["Optional local model server"]
  A --> C["Cloud workers<br/>(explicitly authorized)"]
```

Core principles: one owner per rule, front doors (`cli`, `gateway`, `gui_server`) translate without deciding, platform detection lives only in `platforms.py`, harness behavior lives in adapters (`workers/`), and one `Fence` contract describes sandbox isolation across operating systems. Updating Atlas never replaces `~/.atlas`.

## Optional capabilities

All optional modules stay inactive until enabled:

- **MCP gateway (`atlas-mcp`):** Single scoped front door for external MCP servers.
- **Project continuity (`.ai/tasks.json`):** Lease-backed shared plan across tools ([docs/continuity.md](docs/continuity.md)).
- **Scheduler (`atlas scheduler`):** Approved recurring tasks with resource and quota checks ([docs/scheduling.md](docs/scheduling.md)).
- **Verification loops (`atlas run --verify`):** Sandboxed checks with bounded repair attempts and test-integrity guards.
- **Contribution ledger (`atlas contribution`):** Append-only metadata ledger distinguishing execution, deliverables, independent acceptance and strict verification.
- **Local web UI (`atlas gui`):** Localhost interface backed by the same operations API.

## Roadmap

See [ROADMAP.md](ROADMAP.md) for current directions (no fixed dates). Major focus areas: field testing on Windows and Linux desktops, resource-aware routing design, Linux seccomp defense-in-depth, Windows worker startup speed, and optional scheduler background services.

Not planned: Atlas accounts, telemetry or artificial limits on agents, skills or models.

## Documentation

- **Start:** [Quickstart](docs/quickstart.md) · [Installation](docs/installation.md) · [AI Install](AI-INSTALL.md) · [Windows](docs/windows.md) · [Linux](docs/linux.md) · [Troubleshooting](docs/troubleshooting.md) · [Upgrading](docs/upgrading.md) · [Uninstalling](docs/uninstalling.md)
- **Use:** [Agents](docs/agents.md) · [Skills](docs/skills.md) · [AI tools](docs/harnesses.md) · [Providers](docs/providers.md) · [MCP](docs/mcp.md) · [Configuration](docs/configuration.md) · [Scheduling](docs/scheduling.md) · [Continuity](docs/continuity.md) · [Customization](docs/customization.md) · [Several homes](docs/homes.md)
- **Understand:** [Systems](docs/platforms.md) · [Compatibility](docs/compatibility.md) · [Security model](docs/security-model.md) · [Architecture](docs/architecture.md) · [Upgrading](docs/upgrading.md) · [Changelog](CHANGELOG.md) · [Roadmap](ROADMAP.md) · [Third-party packages](docs/third-party.md)

## Contributing

Contributions are welcome under the [Apache License 2.0](LICENSE) (Section 5). Read [CONTRIBUTING.md](CONTRIBUTING.md) and [AGENTS.md](AGENTS.md) before sending changes. Issues are public—never post credentials, private paths or unread logs.

## License

Atlas is licensed under the **Apache License 2.0**—see [LICENSE](LICENSE) and [NOTICE](NOTICE).

```text
Atlas
Copyright 2026-2027 Brilian Ade Putra
```

Previously published preview releases (`v0.5.0-alpha.1` and `v0.5.0-alpha.2`) were distributed prior to license selection and are not retroactively modified. Third-party runtime packages installed from PyPI remain under their own licenses: [docs/third-party.md](docs/third-party.md). The name "Atlas" is not granted under the trademark clause of the Apache License 2.0.

<p align="center">
  <a href="#atlas"><img src="docs/brand/atlas-titan-avatar.svg" alt="Atlas — back to top" width="64" height="64"></a>
</p>
