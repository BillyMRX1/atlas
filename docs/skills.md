# Skills

A skill is a folder with a `SKILL.md`: a short header and instructions for one kind of task. An agent is *who* does the work; a skill is *how* to do one thing. One skill can serve many agents, and your own session.

```markdown
---
name: meeting-summary
description: Use when turning meeting notes into decisions and actions.
---

# Summarize a meeting

1. ...
```

`name` must equal the folder name. The description tells a tool when to use the skill, so begin it with the situation.

## Add and use

```sh
atlas starter add reproduce-a-bug
atlas skills import ./meeting-summary
atlas skills list
atlas skills show meeting-summary
atlas skills disable meeting-summary
atlas skills delete meeting-summary
```

An example to import: [`examples/skills/meeting-summary`](../examples/skills/meeting-summary). Importing a skill that already exists replaces it and needs your approval; the old copy is backed up. Links inside a skill folder are refused.

After adding, disabling or deleting skills, run `atlas sync --apply` so that your connected tools see the change.

To give a skill to an agent, add its id to `skills:` in the agent's `profile.yaml` and apply the agent. `atlas run` then puts the skill's text into the worker's prompt, because a worker cannot read skill folders; scripts and pictures do not arrive. See [what a worker gets](agents.md#what-a-worker-gets). Replacing a shared skill does not change what workers get until you approve the new content: [approved skill content](agents.md#approved-skill-content).

## Skills from other people

A skill is instructions that your AI tool will follow. Before importing one, read every file in it, check its license, and check any script it asks to run. Atlas checks the format, not the intent.

Atlas ships only the skills in `starter/skills` and its own `atlas` skill, all written for this project.
