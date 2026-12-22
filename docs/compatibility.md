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
| `pi-local` and your own local entries | on this Mac | macOS sandbox set up by Atlas | a real task with Pi 1.10.0 and a local server, directly and from a schedule |
| `codex` | cloud | Codex's sandbox; it does not limit reading | with a stand-in program; and the real 0.179.0 reports your MCP servers as off for a worker. [Needs 0.169.0 or later](#codex-versions) |
| `claude` | cloud | the tool's own permission settings; refused until you accept that | with a stand-in program |
| `antigravity` | cloud | the tool's own permission settings; refused until you accept that | with a stand-in program |

A stand-in program checks what Atlas sends and how it reads the answer. It does not prove that the current version of the real tool answers the same way.

## Codex versions

| Use | Oldest Codex version |
|---|---|
| Codex as a worker | **0.169.0**. Atlas checks this before each run and refuses an older version, a preview of 0.169.0, or a version it cannot read, with `isolation_unavailable` |
| Codex as a harness (connecting it, loading agents, skills, MCP tools) | no limit is enforced; 0.179.0 was tested |

Before 0.169.0, `codex exec` with permission to write marked a project it did not know as trusted and then started the MCP servers from that project's `.codex` folder, after Atlas had checked. This limit comes from Codex's source code and its own tests for these versions. Atlas ran only 0.179.0.

`atlas doctor --system`, `atlas models` and `atlas resolve` ask Codex for its version and say the same before a run.

To fix a refusal, update Codex, use another provider, or load the agent into your own session.

## Local model servers

A server fits if it runs on this Mac, offers an OpenAI-compatible API with streaming, and has an address that answers `200` when it is healthy. The model must support tool calls to read files. Examples are in [providers.md](providers.md#local-models). How well a model does a task is up to the model.

## Systems

| | |
|---|---|
| macOS 27 on Apple silicon | tested |
| other macOS versions, Intel Macs | not tested |
| Linux, Windows | refused |
| Python | 3.12 or later; uv installs it |
