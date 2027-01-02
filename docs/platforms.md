# Systems

What Atlas does on each system, and how that is known.

- **works**: used there by the real program, in the tests, on a real Mac
- **works (CI)**: the same on GitHub's Windows Server 2025, Ubuntu 26.04 and macOS 26 machines, with Python 3.12 and 3.14. These are clean machines without AI tools, a desktop or a person. On Windows also one Windows 11 computer, over SSH and in the desktop session of its owner, where the verification kit ran by itself; no person has worked with Atlas at a Windows or Linux desktop yet.
- **no**: Atlas refuses and says why

<!-- parity: written by `python3 dev/check.py --write-parity` from dev/capabilities.toml -->
| | macOS, Apple silicon | Linux, x86-64 | Windows, x86-64 |
|---|---|---|---|
| The installer, with uv and without; replacing; removing | works | works (CI) | works (CI) |
| Home, agents, skills, loading an agent | works | works (CI) | works (CI) |
| Projects; refusing access without a person | works | works (CI) | works (CI) |
| Approving as a person, with the code | works | not verified: nobody has typed a code in a terminal there yet | not verified: nobody has typed a code in a terminal there yet |
| MCP gateway, handoffs, contribution records, `atlas review` | works | works (CI) | works (CI) |
| Shared plan of a project (continuity) | works | works (CI): without the start of a worker from the plan | works (CI): without the start of a worker from the plan |
| Connecting an AI tool | works: with the tools in [compatibility.md](compatibility.md) | not verified: no AI tool was connected there | not verified: only what would change was seen (CI) |
| Web page (`atlas gui`) | works | works (CI): starts and answers; not seen in a browser | works (CI): starts and answers; not seen in a browser |
| Scheduler in the foreground | works | works (CI): also starts local workers and checks | works (CI): also starts local workers and checks; other commands only if Atlas brings them |
| Scheduler at login | works (CI): `atlas scheduler plan` says what to enter; you enter it. Registered, run, stopped and removed on GitHub's machines | works (CI): the same, with systemd | works (CI): the same, with the Task Scheduler |
| **Workers with a local model** (`atlas run`, Pi) | works | works (CI): also with the real Pi; see [linux.md](linux.md) | works (CI): also with the real Pi, also over SSH, and on one Windows 11 computer; see [windows.md](windows.md) |
| **Workers with Codex or Claude** (`atlas run`) | works | not verified: Codex only: its sandbox, and a run with a stand-in (CI); no task with an account yet. Claude is refused | **no**: the sandbox of Codex needs an administrator's setup there; Claude has none |
| **Checks in a sandbox** (`atlas verify`), `run --verify` | works | works (CI): see [linux.md](linux.md) | works (CI): also over SSH, and on one Windows 11 computer; see [windows.md](windows.md) |
| Checks of running games and apps (`atlas qa`), experimental | works: Android emulator and iOS Simulator; a program on the desktop is refused | works (CI): Android emulator, tried with a real one | not verified: Android emulator; only its logic was tried |
| Several versions side by side (`atlas runtime`) | works | works (CI) | works (CI) |
| Self-upgrade and automatic update checks (`atlas upgrade`, `atlas update`) | works | only simulated: logic and systemd timer plan verified on macOS; native Linux CI run pending | only simulated: logic and Task Scheduler XML plan verified on macOS; native Windows CI run pending |
| Code mode of the gateway | works | works (CI) | works (CI): there is no package for Windows on ARM |
<!-- /parity -->

The installer and the tests that need no sandbox also pass on macOS 26 (CI). Not tested: older macOS, Intel Macs, Windows 10, Windows on ARM.

`atlas setup --verify` tries your own computer in about a minute. [What came out](https://github.com/BillyMRX1/atlas/issues/new?template=8-evaluation.yml) on an ordinary Windows or Linux computer is what this table lacks.

## Workers and checks on each system

A worker reads and writes files on its own, and Atlas starts none that it cannot hold. On macOS the kernel holds it. On Linux bubblewrap does, and a worker that may write works on a copy whose changes Atlas brings back: [linux.md](linux.md) says what to install and what is refused there. On Windows AppContainer does, in one folder of Atlas' own: [windows.md](windows.md). On Linux and Windows Atlas starts a local worker with Pi and a model server on 127.0.0.1, and runs sandboxed checks, only when a trial on this computer shows that the sandbox closes. No setting changes that: `allow_unsandboxed_cloud_runs` does not either. Codex is also a worker on Linux, always inside the project, and it must show before every run that its own sandbox closes. Claude and Antigravity as workers are macOS only. What has been seen is on GitHub's machines (Ubuntu, Windows Server 2025) and on one Windows 11 computer.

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
