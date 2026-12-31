# Systems

What Atlas does on each system, and how that is known.

- **works**: used there by the real program, in the tests, on a real Mac
- **works (CI)**: the same on GitHub's Windows Server 2025, Ubuntu 26.04 and macOS 26 machines, with Python 3.12 and 3.14. These are clean machines without AI tools, a desktop or a person. An ordinary Windows or Linux computer has not been tried yet.
- **no**: Atlas refuses and says why

| | macOS 27, Apple silicon | Linux, x86-64 | Windows, x86-64 |
|---|---|---|---|
| The installer, with uv and without; replacing; removing | works | works (CI) | works (CI) |
| Home, agents, skills, loading an agent | works | works (CI) | works (CI) |
| Projects; refusing access without a person | works | works (CI) | works (CI) |
| Approving as a person, with the code | works | not tested | not tested |
| MCP gateway, handoffs, contribution records, `atlas review` | works | works (CI) | works (CI) |
| Connecting an AI tool | works with the tools in [compatibility.md](compatibility.md) | not tested | only what would change (CI) |
| Web page (`atlas gui`) | works | starts and answers (CI); not seen in a browser | the same |
| Scheduler in the foreground | works | works (CI), for commands that Atlas itself brings | the same |
| Scheduler at login | text only: `atlas scheduler plan` | text only | text only |
| **Workers**, local or cloud (`atlas run`) | works | **no** | **no** |
| **Checks in a sandbox** (`atlas verify`), `run --verify` | works | **no** | **no** |
| Several versions side by side (`atlas runtime`) | works | in a container only (ARM) | no: one environment per version |
| Code mode of the gateway | works | in a container only (ARM) | not tested; there is no package for Windows on ARM |

The installer and the tests that need no sandbox also pass on macOS 26 (CI). Not tested: older macOS, Intel Macs, Windows 10 and 11, Windows on ARM.

`atlas setup --verify` tries your own computer in about a minute. [What came out](https://github.com/BillyMRX1/atlas/issues/new?template=8-evaluation.yml) on an ordinary Windows or Linux computer is what this table lacks.

## Why workers are refused on Linux and Windows

A worker reads and writes files on its own. On macOS the kernel keeps it inside the project. Atlas has no equal limit for Linux or Windows yet, and does not start a worker that it cannot hold. No setting changes this: `allow_unsandboxed_cloud_runs` does not either. `atlas doctor --system` shows the state as one of: supported and verified, supported but unverified, unavailable, unsupported, misconfigured.

You can still load every agent into the tool you work in. The limits are then that tool's own.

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
