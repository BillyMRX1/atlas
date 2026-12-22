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
| `codex` | cloud | Codex's sandbox; it does not limit reading | with a stand-in program; that the real 0.179.0 gives a worker none of your MCP servers. Use 0.172.0 or later: older versions may add a project's own servers after Atlas has checked |
| `claude` | cloud | the tool's own permission settings; refused until you accept that | with a stand-in program |
| `antigravity` | cloud | the tool's own permission settings; refused until you accept that | with a stand-in program |

A stand-in program checks what Atlas sends and how it reads the answer. It does not prove that the current version of the real tool answers the same way.

## Local model servers

A server fits if it runs on this Mac, offers an OpenAI-compatible API with streaming, and has an address that answers `200` when it is healthy. The model must support tool calls to read files. Examples are in [providers.md](providers.md#local-models). How well a model does a task is up to the model.

## Systems

| | |
|---|---|
| macOS 27 on Apple silicon | tested |
| other macOS versions, Intel Macs | not tested |
| Linux, Windows | refused |
| Python | 3.12 or later; uv installs it |
