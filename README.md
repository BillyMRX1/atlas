# Atlas

**Build your own AI workforce.** Atlas gives the AI coding tools on your Mac one shared set of agents, skills, tools and workflows, and hands work to a sandboxed local worker or to a cloud tool, as you decide. Use local models, connect the providers you already have, and customize all of it.

For developers who use more than one AI coding tool, or who run models on their own Mac.

*Your models. Your tools. Your rules.*

> **Alpha (0.1.0a1), macOS only.** Expect changes between versions. **No license has been chosen yet**, so this repository gives no permission to use, copy or distribute the code. Until there is one, the steps below are for the owner and invited testers.

## Works with

| | Shares agents, skills and tools with it | Can work as a delegated worker |
|---|---|---|
| Claude Code | yes | cloud; built in, not yet tested with the real service; needs your consent to run without a sandbox |
| Codex | yes | cloud; built in, not yet tested with the real service |
| Antigravity | built in, not yet tested with a signed-in session | cloud; built in, not yet tested with the real service; needs your consent to run without a sandbox |
| Pi | yes | yes, with a model on your Mac |
| OpenCode | yes | no |
| Anything that runs shell commands | through the `atlas` command | no |

Every worker is off until you turn it on. What was tested, and with which versions: [docs/compatibility.md](docs/compatibility.md).

## Why

Each AI tool keeps its own instructions, skills, tool servers and permissions. If you use two of them, you maintain everything twice, and neither knows what the other may do. Atlas keeps one copy, in a folder that belongs to you, and connects it to each tool.

- **Agents.** Write a role once. *Load* it into your current session, or *run* it as a separate worker.
- **Skills.** One copy of each method, linked into every tool that supports skills.
- **MCP gateway.** Register tool servers once. Each tool is closed until you open it.
- **Delegated runs.** Hand a task to a worker you authorized. Local workers run in a macOS sandbox.
- **Verification.** Run a project's checks in a sandbox, and let a worker repair what fails.
- **Schedules.** Approved work at set times, on routes you listed.
- **Staged changes.** Changes made through Atlas are recorded and backed up. If one widens access, you see it first and approve it.

Atlas ships with nothing switched on: no provider, project, agent or schedule. It needs no account and has no limits on how many agents, skills or models you add.

## For example

- **An independent developer** uses the same reviewer agent in Claude Code and Codex.
- **A local AI enthusiast** sends routine work to a model on their own Mac, with no network access beyond it.
- **A game developer** runs the engine's tests in a sandbox with one command, or after a worker's change.
- **A small team** keeps agents and skills in a shared repository, and each member imports them into their own Atlas.

[docs/customization.md](docs/customization.md) shows how to build each of these.

## How it fits together

```mermaid
flowchart LR
  T["Your AI tools<br/>and terminal"] <--> A["<b>Atlas</b><br/>permissions, approvals,<br/>sandbox, history"]
  H[("Your home<br/>agents, skills,<br/>settings")] <--> A
  A --> L["Local worker<br/>(sandboxed)"] --> M["Your model server"]
  A --> C["Cloud worker<br/>(your own login)"]
  A --> S["Your MCP servers"]
  A --> V["Your project's checks<br/>(sandboxed)"]
```

An update replaces Atlas. It never replaces your home.

## Install

You need a Mac and [uv](https://docs.astral.sh/uv/). From a copy of this repository:

```sh
uv build --wheel
uv tool install dist/atlas_core-0.1.0a1-py3-none-any.whl
atlas init
atlas doctor
```

`atlas init` creates your home at `~/.atlas` and changes no other tool. More ways to install: [docs/installation.md](docs/installation.md).

## Try it

No model, account or paid service is needed:

```sh
atlas starter add code-reviewer    # copies an example agent into your home
atlas agents load code-reviewer    # its instructions, ready for the session you are in
atlas install claude --dry-run     # what connecting Claude Code would change
```

The [quickstart](docs/quickstart.md) goes on to a project, a sandboxed check and a connected coding tool.

## Make it yours

```sh
atlas agents create api-reviewer --name "API Reviewer" --description "Reviews API changes for breaking behaviour."
```

This prints a folder with two files to edit: what the agent knows, and what it may do. `atlas agents apply api-reviewer` checks them and puts the agent to work in every connected tool.

## Local and cloud models

- **Local:** any server on your Mac with an OpenAI-compatible API, for example llama.cpp's. Workers use it through the Pi command-line tool. You can list several servers.
- **Cloud:** Atlas starts the Claude Code, Codex or Antigravity command-line tool that you are signed in to. Usage counts toward that account.

Atlas never silently switches providers or models. A direct run asks for exactly one, or stops and says why; it records which model answered if the tool tells. A scheduled workflow may choose among alternative routes only if you listed and approved them. See [docs/providers.md](docs/providers.md).

## Security and privacy

Atlas limits what a worker can use, asks you before a change made through it widens access, stores references instead of keys, and masks common secret formats in stored output. It sends no telemetry. It does not protect you from programs that you let run freely under your own account, and cloud workers send what they read to their provider. Read the [security model](docs/security-model.md) before you give a worker write access.

## Words used here

| Word | Meaning |
|---|---|
| **Agent** | A role: instructions, permissions and limits. It is not a model. |
| **Skill** | A reusable instruction for one kind of task (`SKILL.md`). |
| **Harness** | The tool you work in, such as Claude Code or Codex. |
| **Provider** | A way for Atlas to start a worker, such as `codex` or `pi-local`. |
| **Load** | Bring an agent's instructions into your current session. Atlas makes no model call. |
| **Run** | Start a separate worker with the agent's instructions and limits. |
| **Home** | Your agents, skills, settings and history in `~/.atlas`. |

A run that `succeeded` means the worker finished. It does not mean that the answer is right.

## Documentation

**Start:** [Quickstart](docs/quickstart.md) · [Installation](docs/installation.md) · [Customization](docs/customization.md) · [Compatibility](docs/compatibility.md) · [Troubleshooting](docs/troubleshooting.md)

**Use:** [Agents](docs/agents.md) · [Skills](docs/skills.md) · [Providers](docs/providers.md) · [Harnesses](docs/harnesses.md) · [MCP](docs/mcp.md) · [Scheduling](docs/scheduling.md) · [Configuration](docs/configuration.md) · [Several homes](docs/homes.md) · [Upgrading](docs/upgrading.md) · [Uninstalling](docs/uninstalling.md)

**Understand:** [Security model](docs/security-model.md) · [Architecture](docs/architecture.md) · [Extensions](docs/extensions.md) · [Roadmap](ROADMAP.md)

## Known limits

- macOS only. Elsewhere Atlas stops with a message, because it has no equivalent of the macOS sandbox there.
- You start the scheduler yourself, and again after each login. `atlas scheduler stop` ends it.
- A coding tool can be connected to one Atlas home at a time.
- `atlas qa` and `atlas qa-review` are experimental and undocumented. They always refuse to start a desktop app, because Atlas cannot sandbox one yet.
- Subagents that your coding tool starts by itself run outside Atlas and its limits.

## Contributing and license

Ideas and bug reports are welcome; see [CONTRIBUTING.md](CONTRIBUTING.md). Report security problems as described in [SECURITY.md](SECURITY.md). The owner has not chosen a license yet, so please do not send code until then.
