# Compatibility

"Compatible" can mean different things. Atlas uses these words:

| Term | Meaning |
|---|---|
| **Harness** | A tool you work in. Atlas connects your agents, skills and MCP tools to it. |
| **Provider** | A way to start a separate worker. Four exist. You can add local entries of your own, not new kinds of cloud provider. |
| **Native integration** | Atlas knows the tool's own settings and commands. All tools named below have one. |
| **Your own model** | A model on a server that you run and describe in `providers.yaml`. |

A tool can be a harness, a provider or both. Connecting it as a harness does not authorize it as a worker.

## Harnesses

| Tool | Tested version | The real program connected to Atlas | The real program found the skills |
|---|---|---|---|
| Claude Code | 2.1.354 | yes, tools listed | yes |
| Codex | 0.179.0 | yes, tools listed | yes |
| Pi | 1.10.0 | yes, tools listed | yes |
| OpenCode | 2.2.5 | yes | not tested |
| Antigravity | 1.6.1 | not tested; it reads the entry | not tested |

"Connected" means that the installed program started the gateway from the entry that Atlas wrote. A conversation in which a cloud model calls Atlas was not part of these tests, because it uses a paid account.

A tool without an integration can use the `atlas` command: [harnesses.md](harnesses.md#any-other-tool).

## Providers

| Provider | Model runs | Limits kept by | Tested |
|---|---|---|---|
| `pi-local` and your own local entries | on this computer | the sandbox of this system, set up by Atlas | a real task with a local server, directly and from a schedule: Pi 1.10.0 on macOS, Pi 1.12.0 on one Windows 11 computer. On Linux a real model only in an emulated machine |
| `codex` | cloud | Codex's sandbox; it limits reading only for agents that [require](#limits-of-each-worker) it | with a stand-in program; and the real 0.179.0 reports your MCP servers as off for a worker. [Needs 0.169.0 or later](#codex-versions) |
| `claude` | cloud | the tool's own permission settings; refused until you accept that | with a stand-in program |
| `antigravity` | cloud | the tool's own permission settings; refused until you accept that | with a stand-in program |

A stand-in program checks what Atlas sends and how it reads the answer. It does not prove that the current version of the real tool answers the same way.

## Limits of each worker

What each program really kept when a scripted model tried to break it. An agent can demand these limits with [`required.restrictions`](agents.md#what-a-worker-gets).

| Limit | Pi (local) | Codex | Claude Code | Antigravity |
|---|---|---|---|---|
| `read_project_only` | kernel | kernel, only if required; otherwise none | harness | unverified |
| `write_project_only` | kernel | kernel, only if required; otherwise partly | harness | unverified |
| `no_shell` | harness | none | harness | unverified |
| `no_network` | kernel | kernel, only if required; otherwise partly | harness | unverified |
| `no_mcp` | harness | harness | harness | unverified |

The column for Codex describes macOS; on Linux both file limits hold for every run. *kernel*: the operating system refuses. *harness*: the program does not offer the way, or refuses it itself. *partly*: with a known hole; for Codex the shared temporary folder can be written, and the provider's own web search is offered. *none*: nothing prevents it. *unverified*: not tested, so it counts as no. Only *kernel* and *harness* satisfy a requirement.

Tested with Pi 1.10.0, Codex 0.179.0 and Claude Code 2.1.357 on macOS. If an agent requires a file limit, Atlas lets Codex prove before every run that its sandbox works, and does not start the worker otherwise. On Linux Codex is a worker always with its limits to the project, and the proof runs for every run; tried with Codex 0.180.0 without an account: its sandbox on real Linux machines, not a whole task. Codex stays refused on Windows, and Claude stays refused on Linux and Windows. OpenCode cannot be used as a worker.

## Codex versions

| Use | Oldest Codex version |
|---|---|
| Codex as a worker | **0.169.0**. Atlas checks this before each run and refuses an older version, a preview of 0.169.0, or a version it cannot read, with `isolation_unavailable` |
| Codex as a harness (connecting it, loading agents, skills, MCP tools) | no limit is enforced; 0.179.0 was tested |

Before 0.169.0, `codex exec` with permission to write marked a project it did not know as trusted and then started the MCP servers from that project's `.codex` folder, after Atlas had checked. This limit comes from Codex's source code and its own tests for these versions. Atlas ran only 0.179.0.

`atlas doctor --system`, `atlas models` and `atlas resolve` ask Codex for its version and say the same before a run.

To fix a refusal, update Codex, use another provider, or load the agent into your own session.

## Local model servers

A server fits if it runs on this computer, offers an OpenAI-compatible API with streaming, and has an address that answers `200` when it is healthy. The model must support tool calls to read files. Examples are in [providers.md](providers.md#local-models). How well a model does a task is up to the model.

## Systems

| | |
|---|---|
| macOS 27 on Apple silicon | tested |
| Windows Server 2025, Ubuntu 26.04, macOS 26 | tested automatically at GitHub, without AI tools. Local workers with Pi and sandboxed checks run there on Ubuntu and Windows Server 2025. ARM64 only in a container on a developer's computer. [linux.md](linux.md), [windows.md](windows.md) |
| Windows 11 | one Windows 11 computer (x86-64, Home, a preview build), with the rights of an ordinary user, over SSH and in its owner's desktop session, automatic tests only: sandboxed checks, and workers with Pi 1.12.0 and a real local model |
| Windows 10, other Linux systems, other macOS versions, Intel Macs | not tested |
| Python | 3.12 and 3.14 tested on all three; 3.13 on macOS and Windows 11 |

Per feature: [platforms.md](platforms.md).
