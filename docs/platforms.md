# Systems

What Atlas does on each system, and how that is known.

- **works**: used there by the real program, in the tests, on a real Mac
- **works (CI)**: the same on GitHub's Windows Server 2025, Ubuntu 26.04 and macOS 26 machines, with Python 3.12 and 3.14. These are clean machines without AI tools, a desktop or a person. Where the table says "emulated", it ran on a developer's virtual machine instead, not yet at GitHub. An ordinary Windows or Linux computer has not been tried yet.
- **no**: Atlas refuses and says why

<!-- parity: written by `python3 dev/check.py --write-parity` from dev/capabilities.toml -->
| | macOS, Apple silicon | Linux, x86-64 | Windows, x86-64 |
|---|---|---|---|
| The installer, with uv and without; replacing; removing | works | works (CI) | works (CI) |
| Home, agents, skills, loading an agent | works | works (CI) | works (CI) |
| Projects; refusing access without a person | works | works (CI) | works (CI) |
| Approving as a person, with the code | works | not verified: nobody has typed a code in a terminal there yet | not verified: nobody has typed a code in a terminal there yet |
| MCP gateway, handoffs, contribution records, `atlas review` | works | works (CI) | works (CI) |
| Shared plan of a project (continuity) | works | not verified: its tests have not run there | not verified: its tests have not run there |
| Connecting an AI tool | works: with the tools in [compatibility.md](compatibility.md) | not verified: no AI tool was connected there | not verified: only what would change was seen (CI) |
| Web page (`atlas gui`) | works | works (CI): starts and answers; not seen in a browser | works (CI): starts and answers; not seen in a browser |
| Scheduler in the foreground | works | works (CI): local workers and checks from a schedule: on one emulated Ubuntu 26.04 machine | works (CI): for commands that Atlas itself brings |
| Scheduler at login | **no**: text only: `atlas scheduler plan` | **no**: text only | **no**: text only |
| **Workers with a local model** (`atlas run`, Pi) | works | works (CI): on one emulated Ubuntu 26.04 machine, also with the real Pi and a local model; see [linux.md](linux.md) | not verified: built; its tests in the real sandbox have not passed there yet |
| **Workers with Codex or Claude** (`atlas run`) | works | **no**: their own isolation was not tested there | **no**: their own isolation was not tested there |
| **Checks in a sandbox** (`atlas verify`), `run --verify` | works | works (CI): on one emulated Ubuntu 26.04 machine; see [linux.md](linux.md) | not verified: built; its tests in the real sandbox have not passed there yet |
| Checks of running games and apps (`atlas qa`), experimental | works | **no**: it needs the macOS sandbox | **no**: it needs the macOS sandbox |
| Several versions side by side (`atlas runtime`) | works | not verified: in a container only (ARM) | **no**: one environment per version |
| Code mode of the gateway | works | not verified: in a container only (ARM) | not verified: not tried; there is no package for Windows on ARM |
<!-- /parity -->

The installer and the tests that need no sandbox also pass on macOS 26 (CI). Not tested: older macOS, Intel Macs, Windows 10 and 11, Windows on ARM.

`atlas setup --verify` tries your own computer in about a minute. [What came out](https://github.com/BillyMRX1/atlas/issues/new?template=8-evaluation.yml) on an ordinary Windows or Linux computer is what this table lacks.

## Workers and checks on each system

A worker reads and writes files on its own, and Atlas starts none that it cannot hold. On macOS the kernel holds it. On Linux bubblewrap does, and a worker that may write works on a copy whose changes Atlas brings back: [linux.md](linux.md) says what to install and what is refused there. The sandbox for Windows is built but not proven on a real computer, so Atlas refuses workers and checks there, and no setting changes that: `allow_unsandboxed_cloud_runs` does not either. Codex, Claude and Antigravity as workers need their own isolation to be tested, which is not the case on Linux or Windows.

You can still load every agent into the tool you work in. The limits are then that tool's own.

`atlas doctor --system` shows the state of the sandbox as one of: supported and verified, supported but unverified, unavailable, unsupported, misconfigured.

## Differences to know

**Windows**
- Skills are connected with directory junctions, which need no special rights. Atlas treats a junction like a link: it never follows one out of a folder.
- Files are private through your user profile. A home outside it, for example on `D:\`, is reported by `atlas doctor`.
- Git may turn line endings into CRLF. An approval covers exact bytes, so such an agent counts as changed; Atlas says when line endings are the only difference. In a repository with agents or skills, add `* text=auto eol=lf` to `.gitattributes`.
- `atlas scheduler stop` leaves a request that the scheduler reads within seconds, because Windows has no polite stop signal.
- Folders with very long paths need Windows' own long path setting.

**Linux**
- A home needs a file system with working locks. `atlas doctor` warns about network folders.

**All systems**
- A home on one system is not made to be used from another. Export agents and skills instead. Approvals, paths and grants belong to the computer where you gave them.

## Home and settings

Atlas looks for your home in this order: `--home`, `ATLAS_HOME`, `~/.atlas` (on Windows `%USERPROFILE%\.atlas`). It does not use `XDG_CONFIG_HOME`, and never moves a home by itself.
