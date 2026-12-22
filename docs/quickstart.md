# Quickstart

This takes about ten minutes and uses no model, account or paid service. Install Atlas first: [installation.md](installation.md).

## 1. Create your home and check the machine

```sh
atlas init
atlas doctor --system
```

`ok` means ready, `info` means optional or not set up yet, `problem` means something needs fixing. A new home shows `info` for providers, projects and agents.

## 2. Add an agent and load it

```sh
atlas starter add code-reviewer
atlas agents list
atlas agents load code-reviewer
```

Atlas shows the change and, in a terminal, asks `y/N` before it writes. The last command prints JSON. Its `instructions` field is what your coding tool reads when it loads the agent. The copy in `~/.atlas/agents/code-reviewer` is yours; Atlas never overwrites it.

## 3. Register a project

Workers and checks may use only folders that you register.

```sh
mkdir -p ~/atlas-demo
printf 'def add(a, b):\n    return a + b\n' > ~/atlas-demo/calc.py
printf 'from calc import add\nassert add(2, 2) == 4\nprint("calc works")\n' > ~/atlas-demo/check.py
atlas projects set demo --path ~/atlas-demo --access write --reason "trying Atlas"
```

This gives access to a folder, so Atlas shows the plan and asks you to type a short code. Atlas takes that code only from an interactive terminal or its local web page, so a worker or a connected AI tool cannot approve through Atlas. A program that you let control your terminal could still type it: see [what an approval protects](security-model.md#what-an-approval-protects). From this first approval on, access that someone adds by editing the settings file is refused.

## 4. Run a check in the sandbox

Add a verification profile to `~/.atlas/config/verify_profiles.yaml`:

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

The result says `"status": "passed"`. The check ran without network access and could read little beyond this project. Now change `a + b` to `a - b` and run it again: the status is `failed`, `output_tail` shows what the check printed, and the command exits with code 4.

This needs a Python from uv, Homebrew or Apple's command line tools. See [troubleshooting](troubleshooting.md) if the check is `blocked`.

## 5. Connect your coding tool

```sh
atlas install claude --dry-run     # or codex, antigravity, pi
atlas install claude --apply
```

The first command only shows what would change. The second asks you to approve. Start a new session in that tool and ask: *"Use Atlas to load the code reviewer and review my last change."* That uses the tool's own model and account.

## Next

- Let a worker do a task on its own: [providers.md](providers.md)
- Build your own agent, skill, check and schedule: [customization.md](customization.md)
- Undo everything here: [uninstalling.md](uninstalling.md)
