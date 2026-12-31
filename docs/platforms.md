# Systems

What Atlas does on each system, and how that is known.

- **works**: used there by the real program, in the tests
- **simulated**: the code path ran on a Mac with the other system's differences imitated. It has not run on that system.
- **container**: ran on Linux itself, but only on ARM (Debian 12, Python 3.12) in a container. Not run on a Linux computer or on x86-64.
- **no**: Atlas refuses and says why

| | macOS 27, Apple silicon | Linux | Windows |
|---|---|---|---|
| Install with uv or pip; home, agents, skills, projects | works | container | simulated |
| Load an agent into your session, MCP gateway, handoffs | works | container | simulated |
| Staged changes and approvals | works | container | simulated |
| Contribution records, `atlas review` | works | container | simulated |
| Scheduler in the foreground | works | only commands that Atlas itself brings; container | the same; simulated |
| Scheduler at login | text only: `atlas scheduler plan` | text only | text only |
| **Workers**, local or cloud (`atlas run`) | works | **no** | **no** |
| **Checks in a sandbox** (`atlas verify`), `run --verify` | works | **no** | **no** |
| Several versions side by side (`atlas runtime`) | works | container | no: one environment per version |
| Code mode of the gateway | works | container | not run; there is no package for Windows on ARM |

macOS on Intel and older macOS versions: not tested.

`manual/` has a check for each system. It runs in a temporary folder, takes about a minute, and leaves one archive with the result. Until somebody has run it on a system, that column says *simulated* or *container*.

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
