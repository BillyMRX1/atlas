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

## What a worker gets

`atlas run` builds the worker's prompt for you. It puts in the agent's role, its skills and its reference files. Tools, scripts and pictures never arrive.

**delivery.** Each job record has a `delivery` field. It is separate from `status`: `status: succeeded` only means the worker finished, not that the parts arrived or the result is right — check that yourself. The record names every part with its size and a fingerprint of the text that was sent, never the text itself. It cannot show that the model *used* a part.

| delivery | meaning |
|---|---|
| `complete` | everything that was wanted arrived |
| `partial` | the worker ran, but some parts did not arrive |
| `blocked` | a required or chosen part cannot arrive, so no worker was started |

```
$ atlas run code-reviewer --provider codex --task "Review the last commit"
status: succeeded
delivery: partial
note: not delivered: skill release-rules: switched off (the shared skill is switched off)
```

The worker still ran. The notes name what it did not get, and so does the worker's own prompt, so that it does not search for it.

**required.** Name the parts a worker must have:

```yaml
required:
  skills: [meeting-summary]
  references: [style-guide.md]
  restrictions: [read_project_only, no_network]
```

A required reference inside a skill is written `skill-id/references/file.md`. If a required part cannot be delivered, the run is refused with `delivery_blocked` before any worker starts, and `atlas activity --kind run.refused` keeps the attempt. An agent whose required skills or references can never arrive is not approved either. Workers get no MCP tools, so an agent that requires one (`mcp_tools: [issues.search]`) can only be used with `load`. Without `required`, the agent still runs and the gaps are named. Older Atlas versions do not know this field; see [going back](upgrading.md#going-back-to-an-older-version).

**required limits.** `required.restrictions` names limits that the worker's program must reliably keep:

| limit | the worker can |
|---|---|
| `read_project_only` | read no file of yours outside the project |
| `write_project_only` | change nothing outside the project, and nothing at all in a read-only run |
| `no_shell` | run no commands |
| `no_network` | reach no network address except its own model |
| `no_mcp` | use none of your MCP servers |

If the provider does not keep one of them, the run is refused with `restriction_unsupported` and the answer names the providers that would do. Atlas does not switch by itself. `atlas resolve --agent <x>` says the same without starting anything. Which program keeps what: [compatibility](compatibility.md#limits-of-each-worker). Each job record shows under `restrictions` how every limit was kept, also those that nobody required.

**choosing skills.** `atlas run <agent> --skills a,b` sends the skills you name, plus all required ones. The agent's own references always come along. You may only name skills the agent declares; naming one it does not declare is refused. A chosen skill that cannot be delivered is refused too, with its size if it is too large. This never widens what the agent may do. `--skills ''` sends only the required ones. `--skills a/references/x.md` sends skill `a` with only this one of its extra files.

**size limit.** Parts are added in order — required parts first, then skill texts, then the agent's references, then skill attachments — up to 60,000 bytes (about 15,000 tokens; the role does not count). A part that does not fit is left out, never cut. The extra files of a skill come all together or not at all, so that spare room is never filled with a random part of them; name the ones a task needs. Raise the limit with `delivery.max_bytes` in `config/policy.yaml`; above the shipped value it needs `atlas policy approve`.

**private parts.** The agent's own skills and references go to a cloud provider only if it is listed in `delivery.private_to_providers`, which also needs approval. A `SKILL.md` of a shared skill does go to every provider you authorized. Unless the agent requires `read_project_only`, a Codex worker can still read files on this Mac by itself, so this limits what Atlas sends, not what such a worker can find.

**row states.**

| state | meaning |
|---|---|
| `delivered` | the full text is in the prompt |
| `available` | a capability Atlas confirmed |
| `unverified` | a capability nobody could check |
| `not_selected` | a skill left out because you chose others |
| `omitted` | did not fit in the byte limit |
| `missing` | not found, or required but not declared |
| `invalid` | a link, outside its folder, not text, or empty |
| `disabled` | the shared skill is switched off |
| `unapproved` | the agent was approved before Atlas recorded the content of its shared skills |
| `unsupported` | the worker cannot get this: tools, scripts, pictures |
| `denied` | not allowed for this run |

In a skill folder, everything below `references/` and every other `.md` file is a reference. A `README.md` or `CHANGELOG.md` directly in the skill folder, license files and hidden files are not sent and not listed. Values that look like secrets are masked, with a note.

## Approved skill content

When you approve an agent, Atlas records a fingerprint of each of its shared skills, with all files of the skill, and keeps a copy. Workers get that copy. If the installed skill changes later, they keep getting the approved content, and the job's notes say that a different version is installed.

```sh
atlas agents dependencies                          # every agent and skill: approved, changed, removed, damaged or unapproved
atlas agents dependencies --skill meeting-summary  # who is affected by a change of this skill
atlas agents pin code-reviewer                     # approve the installed content for this agent
atlas agents pin --skill meeting-summary           # ... of this skill, for every agent that uses it
atlas agents pin code-reviewer --skill meeting-summary --to 3f9a1c02   # go back to an earlier approved version
```

`pin` always needs your approval. It shows the differences and says which scripts changed and whether the skill now asks for other tools. It never changes the agent's permissions. Updating an agent keeps the approved content of the skills it already had; a newly added skill is approved with the update.

- Removing or switching off a shared skill withdraws it from every agent, whatever was approved.
- If the kept copy was changed, it is not used (`invalid`).
- An agent approved by an older Atlas has no fingerprints. Its workers start without those skills, and say so, until you run `atlas agents pin <agent>` or `--all`.
- An agent's own skills, references and scripts are part of the agent: changing them needs a new approval of the agent.
- This covers what `atlas run` sends. Skills that `atlas sync` connects to your tools, and skills read through MCP, are always the installed ones.
- `delivery.shared_skills: live` in `config/policy.yaml` sends the installed content instead. It needs `atlas policy approve`.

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
