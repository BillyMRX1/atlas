# Agents

An agent is a folder with two files: `profile.yaml` (identity, permissions, limits) and `AGENT.md` (instructions). It names no model unless you want it to.

## Start from an example

```sh
atlas starter list
atlas starter add software-engineer
```

The examples are `software-engineer`, `code-reviewer`, `research-assistant`, `documentation-writer` and `qa-engineer`. Agents that may write files need your approval by code. The copy belongs to you.

## Create one

```sh
atlas agents create release-manager --name "Release Manager" --description "Checks that a release is ready."
```

This makes a draft and prints its folder. Edit both files there, then:

```sh
atlas agents validate release-manager
atlas agents apply release-manager
```

You can also ask a connected coding tool: *"Use Atlas to create an agent that …"*. It can write a draft, but only you can approve wider permissions.

To create from finished files: `atlas agents create release-manager --file AGENT.md=./AGENT.md --file profile.yaml=./profile.yaml`. See [`examples/agents/release-manager`](../examples/agents/release-manager).

## Use it

| | `load` | `run` |
|---|---|---|
| Where | your current session | a separate worker process |
| Model | the session's | the provider's |
| Needs an authorized provider | no | yes |
| Sees your conversation | yes | no, only the task you write |
| Limits enforced by | your coding tool | Atlas |

```sh
atlas agents load code-reviewer
atlas run code-reviewer --provider codex --cwd ~/code/website --task "Review the last commit"
```

A run reads only, unless you add `--write` and both the agent and the project allow writing. If the agent does not, the run stays read-only and says so; if the project does not, the run is refused. Long output is stored for 72 hours; `atlas result <handle>` prints it. `succeeded` means that the worker finished, so check the result.

## Permissions

```yaml
permissions:
  filesystem: read_only          # none, read_only or workspace_write
  network: none                  # none, local_only or declared
  mcp_tools:
    - {tool: "issues.search", access: allow}
```

Adding an agent, updating it or widening its permissions goes through a staged change. Editing files in `~/.atlas/agents` directly does not grant anything: Atlas marks the agent `modified` and refuses to run it until you apply it again.

## Model and project preferences

```yaml
execution:
  provider: pi-local             # default: inherit
  model: my-model
  allow_provider_override: false
scope:
  availability: project
  projects: [website]
```

A pin is refused, not replaced, when that provider or model is unavailable.

## Update, versions and state

```sh
atlas agents create code-reviewer --from-agent code-reviewer   # a draft of the current version
atlas agents apply code-reviewer
atlas agents versions code-reviewer
atlas agents rollback code-reviewer 1                           # a draft of version 1
atlas agents disable code-reviewer
atlas agents enable code-reviewer
atlas agents delete code-reviewer
```
