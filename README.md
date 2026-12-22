# Atlas

Atlas gives the AI coding tools on your Mac one shared set of capabilities: specialist agents, skills, MCP tools, sandboxed delegated runs, and permissions per project. It works with Claude Code, Codex, Antigravity and Pi, and with any tool that can run a shell command.

You decide which models, agents, skills, projects and schedules exist. Atlas ships none switched on.

> **Status: alpha (0.1.0a1), macOS only.** Expect changes between versions. No license has been chosen yet, so nobody but the owner has permission to use, copy or distribute this code.

## What it does

- **Specialist agents.** Write a role once and use it from every tool. *Load* it into your current session, or *run* it as a separate worker.
- **Skills.** Keep one copy of each skill and link it into the tools that support skills.
- **MCP gateway.** Register MCP servers once. Tools are denied until you grant them.
- **Delegated runs.** Hand a task to a worker on a provider you authorized. Local workers run in a macOS sandbox.
- **Verification.** Run a project's checks in a sandbox, and let a worker repair what fails.
- **Schedules.** Run approved work at set times.
- **Staged changes.** Every change is listed before it is applied, and backed up. Anything that widens access needs you, in a terminal or the local web page.

Atlas is not a chat app and does not choose models. If a provider is unavailable, it says so and stops. It never switches to another one.

## Install

You need a Mac and [uv](https://docs.astral.sh/uv/). From a copy of this repository:

```sh
uv build --wheel
uv tool install dist/atlas_core-0.1.0a1-py3-none-any.whl
atlas init
atlas doctor
```

`atlas init` creates your home folder at `~/.atlas`. It registers no project, turns on no provider, installs no background service and changes no other tool. Other ways to install: [docs/installation.md](docs/installation.md).

## First steps

```sh
atlas starter list                 # example agents and skills; none is installed yet
atlas starter add code-reviewer    # copies one into your home
atlas agents load code-reviewer    # its instructions, ready for the session you are in
```

This needs no model, account or paid service. The [quickstart](docs/quickstart.md) continues with a project, a sandboxed check and a connection to your coding tool.

## Words used here

| Word | Meaning |
|---|---|
| **Agent** | A role: instructions, permissions and limits. It is not a model. |
| **Model** | What does the thinking. Any agent can use any model you allow. |
| **Skill** | A reusable instruction for one kind of task (`SKILL.md`). Agents and sessions can both use it. |
| **Harness** | The tool you work in, such as Claude Code or Codex. |
| **Provider** | A way for Atlas to start a worker, such as `codex` or `pi-local`. |
| **Load** | Bring an agent's instructions into your current session. No new process and no extra model call by Atlas. |
| **Run** | Start a separate worker with the agent's instructions and limits. |
| **Program** | The Atlas code. Replaced by an update. |
| **Home** | Your agents, skills, settings and history in `~/.atlas`. Never replaced by an update. |

A run that `succeeded` means the worker finished. It does not mean that the answer is right.

## Documentation

[Quickstart](docs/quickstart.md) · [Installation](docs/installation.md) · [Configuration](docs/configuration.md) · [Agents](docs/agents.md) · [Skills](docs/skills.md) · [Providers](docs/providers.md) · [Harnesses](docs/harnesses.md) · [MCP](docs/mcp.md) · [Security model](docs/security-model.md) · [Scheduling](docs/scheduling.md) · [Architecture](docs/architecture.md) · [Extensions](docs/extensions.md) · [Troubleshooting](docs/troubleshooting.md) · [Upgrading](docs/upgrading.md) · [Uninstalling](docs/uninstalling.md)

## Known limits

- macOS only. Elsewhere Atlas stops with a message, because it has no equivalent of the macOS sandbox there.
- Local workers need the [Pi](docs/providers.md#local-models) command-line tool and a model server with an OpenAI-compatible API.
- `atlas qa` and `atlas qa-review` are experimental and undocumented. They always refuse to start a desktop app, because Atlas cannot sandbox one yet.
- You start the scheduler yourself, and again after each login: this version does not install a background service. It keeps running if you close its terminal window; `atlas scheduler stop` ends it.
- Subagents that your coding tool starts by itself run outside Atlas and its limits.

## Contributing and security

See [CONTRIBUTING.md](CONTRIBUTING.md) and [SECURITY.md](SECURITY.md).
