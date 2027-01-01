# Atlas in five minutes

No model, account or paid service is needed. Install Atlas first: [installation.md](installation.md), on Windows [windows.md](windows.md). Type the commands in the folder that you downloaded; they use the examples in it. They are the same in PowerShell.

## 1. Your home

```sh
atlas setup
```

Atlas asks, then creates your **home**, `~/.atlas`. Agents, skills and settings live there. Nothing is switched on. The table says what works on your system, and *Next* what you can do.

## 2. A skill and an agent

A **skill** says how one kind of task is done. An **agent** is a role: what it should do, which skills it uses, and what it may touch. Neither is a model.

```sh
atlas skills import examples/skills/meeting-summary
atlas agents create notes-helper --file AGENT.md=examples/first-steps/agent/AGENT.md --file profile.yaml=examples/first-steps/agent/profile.yaml
atlas agents apply notes-helper
```

Each change is shown first. `y` accepts it. Have a look at the two files in `examples/first-steps/agent`: `AGENT.md` is the role, `profile.yaml` its limits. This agent may read and may not write.

```sh
atlas agents load notes-helper
```

This prints what an AI tool gets when you ask it to *"use Atlas to load the notes helper"*: the role, the skill and the limits. Atlas calls no model here. The thinking is done by the tool that you work in.

## 3. Why skills are approved too

An agent is only as trustworthy as the skills it follows.

```sh
atlas agents dependencies
```

It says `approved`, with a fingerprint of the skill. Now change the skill: open `~/.atlas/skills/global/meeting-summary/SKILL.md` in an editor, add a line, save, and run the command again. It says `changed`. The agent keeps using the content that you approved, until you look at the difference and accept it with `atlas agents pin notes-helper`.

## 4. A project, and your yes

Atlas lets nothing into a folder that you did not register:

```sh
atlas projects set first-steps --path examples/first-steps/project --access read_only --reason "trying Atlas"
```

This gives access, so `y` is not enough: Atlas asks for a short code. It accepts the code only from a terminal or its own web page. An AI tool can prepare such a change, and you decide. Try a wrong code first: nothing changes. ([What an approval protects](security-model.md#what-an-approval-protects), and what not.)

```sh
atlas projects list
```

## 5. Connect your AI tool

```sh
atlas doctor
atlas install claude --dry-run
```

`doctor` lists the AI tools it found. Instead of `claude` you can write `codex`, `opencode`, `pi` or `antigravity`. The second command shows which files would change, and changes nothing. With `--apply` you approve it, by code. Then start a new session in that tool and ask: *"Use Atlas to load the notes helper and summarize examples/first-steps/project/notes.txt."* That uses the tool's own model and account.

Cursor and others: [by hand](harnesses.md#cursor-and-other-mcp-clients).

## What needs a model, and what does not

| Without any model | With the model of the AI tool you work in | With a provider that you authorize (on Linux and Windows: [which ones](../README.md#known-limits)) |
|---|---|---|
| agents, skills, projects, approvals, schedules, `atlas review`, `atlas verify` | using a loaded agent | `atlas run`: a separate worker |

## Run a check in the sandbox

Atlas can run a project's tests without network access and with little to read beyond the project. Make a small project and register it:

```sh
mkdir -p ~/atlas-demo
printf 'def add(a, b):\n    return a + b\n' > ~/atlas-demo/calc.py
printf 'from calc import add\nassert add(2, 2) == 4\nprint("calc works")\n' > ~/atlas-demo/check.py
atlas projects set demo --path ~/atlas-demo --access write --reason "trying Atlas"
```

Add a profile to `~/.atlas/config/verify_profiles.yaml`:

```yaml
schema_version: 1
profiles:
  demo-check:
    description: Run the demo check
    sandbox: python
    steps:
      - id: check
        argv: [python3, check.py]
        cwd: "{project}"
        parser: exit_code
        timeout_s: 60
```

```sh
atlas verify demo-check --cwd ~/atlas-demo
```

The result says `"status": "passed"`. Change `a + b` to `a - b` and run it again: the status is `failed`, `output_tail` shows why, and the exit code is 4. On Linux and Windows the check runs only where a trial shows that the sandbox closes; `atlas doctor --system` says so. On macOS it needs a Python from uv, Homebrew or Apple's command line tools. One from python.org is not accepted yet; see [troubleshooting](troubleshooting.md) if the check is `blocked`.

## Commands you will use

| | |
|---|---|
| `atlas setup` | what works here, what is missing, what is next |
| `atlas doctor` | everything in detail |
| `atlas agents list`, `atlas skills list`, `atlas projects list` | what you have |
| `atlas agents load <agent>` | an agent for the session you are in |
| `atlas changes list`, `atlas changes apply <id>` | what waits for you |
| `atlas install <tool> --dry-run` | what connecting a tool would change |
| `atlas backups`, `atlas rollback <backup>` | undo a change |
| `atlas gui` | the same in a web page on your computer |
| `atlas <command> --help` | every option |

## Next

Your own agent from scratch: [customization.md](customization.md). A worker: [providers.md](providers.md). Undo everything here: [uninstalling.md](uninstalling.md).
