# Customizing Atlas

Everything here is made-up and can be typed as it stands. The first part is one walkthrough: an agent with two skills, a project, a check and a schedule. The second part answers single questions.

You need an installed Atlas with a home ([quickstart](quickstart.md), step 1). Nothing in the walkthrough uses a model or an account.

## Walkthrough: a release manager for a small web shop

### 1. A place to work

```sh
mkdir -p ~/atlas-tour/shop
cd ~/atlas-tour
printf '# Changelog\n\n## 1.2.0\n\n- Gift cards\n' > shop/CHANGELOG.md
printf '1.2.0\n' > shop/VERSION
```

### 2. Your own skill

A skill is a folder with a `SKILL.md`. The folder name and `name` must be equal.

```sh
mkdir version-check
cat > version-check/SKILL.md <<'EOF'
---
name: version-check
description: Use when checking that a version number is the same everywhere in a project.
---

# Check a version

1. Read the version file and the newest changelog heading.
2. Report both, with the file and line of each.
3. If they differ, say which one is older. Do not change either.
EOF
atlas skills import ./version-check
atlas starter add write-release-notes
```

### 3. Your own agent, with both skills

```sh
mkdir release-manager
cat > release-manager/AGENT.md <<'EOF'
# Release Manager

Decide from evidence in the project whether a release is ready.

1. Check the version with the version-check skill.
2. Read the changelog as a customer would. Use the write-release-notes skill to improve it.
3. End with one line: ready, or not ready and why. Do not publish anything.
EOF
cat > release-manager/profile.yaml <<'EOF'
schema_version: 1
id: release-manager
name: Release Manager
description: Checks from evidence whether a release of the shop is ready.
category: engineering
tags: [release]
scope: {availability: global}
instructions: AGENT.md
skills: [version-check, write-release-notes]
private_skills: []
requirements: [filesystem_read]
execution:
  provider: inherit
  model: inherit
  automatic_fallback: false
  sandbox_required: true
  timeout_seconds: 900
  max_delegation_depth: 1
  max_concurrency: 1
permissions:
  project_scope: invocation_authorized
  filesystem: read_only
  network: none
  mcp_tools: []
  tools: []
  external_destinations: []
EOF
atlas agents create release-manager --file AGENT.md=release-manager/AGENT.md --file profile.yaml=release-manager/profile.yaml
atlas agents validate release-manager
atlas agents apply release-manager
atlas agents load release-manager
```

`provider: inherit` keeps the agent independent of any model. The last command shows what a coding tool receives, with the skills it may open.

### 4. A project and its check

The next command writes a new `verify_profiles.yaml`. **If you already have one with your own checks**, for example from the quickstart, add the profile to it by hand instead.

```sh
atlas projects set shop --path ~/atlas-tour/shop --access read_only --reason "the tour"
cat > ~/.atlas/config/verify_profiles.yaml <<'EOF'
schema_version: 1
profiles:
  shop-version:
    description: The version file and the changelog agree
    sandbox: python
    steps:
      - id: version
        argv: [python3, -c, "v = open('VERSION').read().strip(); assert '## ' + v in open('CHANGELOG.md').read(), v; print('version', v)"]
        cwd: "{project}"
        parser: exit_code
        timeout_s: 60
EOF
atlas verify shop-version --cwd ~/atlas-tour/shop
```

The result is `passed`. Atlas fills in names in braces, such as `{project}`, so a command cannot contain other braces; put longer code in a script.

### 5. A schedule

A schedule runs commands you registered, never a free command line. As before, this writes a new `commands.yaml`; add the entry by hand if you have one.

```sh
cat > ~/.atlas/config/commands.yaml <<'EOF'
schema_version: 1
commands:
  file-digest:
    description: Print the SHA-256 of one file of the project
    argv: [shasum, -a, "256", "{file}"]
    sandbox: generic
    params:
      file: {type: string, required: true}
EOF
cat > changelog-digest.yaml <<'EOF'
schema_version: 1
id: changelog-digest
name: Changelog digest
trigger: {type: cron, expression: "0 9 * * 1-5", timezone: Europe/Berlin}
project: shop
work:
  - id: digest
    kind: command
    command: file-digest
    params: {file: CHANGELOG.md}
EOF
atlas schedule validate changelog-digest.yaml
atlas schedule create changelog-digest.yaml --activate
atlas schedule list
```

It runs while `atlas scheduler start` is running. See [scheduling.md](scheduling.md) for agent steps, routes and limits.

### 6. Use it in your tool

```sh
atlas install --all --dry-run
```

Connect the tool you use with `atlas install <tool> --apply`, start a new session in it and ask: *"Use Atlas to load the release manager and check the shop."*

### 7. Clean up

```sh
atlas schedule delete changelog-digest
atlas projects remove shop --reason "tour finished"
atlas agents delete release-manager
atlas skills delete version-check
```

Then delete `~/atlas-tour`. What stays is the check, the registered command and the starter skill `write-release-notes`; remove them if you do not want them.

## How do I …

### use my own local model, or several

Start your server, then describe it in `config/providers.yaml`: [Local models](providers.md#local-models), [Several servers](providers.md#several-servers). Complete files: [`providers-local.yaml`](../examples/providers-local.yaml) and [`providers-several-local.yaml`](../examples/providers-several-local.yaml).

### use a cloud tool as a worker

Turn on one line and read what that sends where: [Authorize a provider](providers.md#authorize-a-provider). Example: [`providers-cloud-harness.yaml`](../examples/providers-cloud-harness.yaml).

### keep a project on this Mac

```sh
atlas projects set client-notes --path ~/code/client-notes --access read_only --local-only --reason "confidential"
```

Atlas then refuses to start a cloud worker there. This covers Atlas runs. If you open the folder in a cloud coding tool yourself, that tool sees it.

### check another kind of project

Copy a profile from [`verify_profiles.yaml`](../examples/verify_profiles.yaml): Python, Node, Unity, Flutter and Rust. The sandboxes are explained in the [security model](security-model.md#verification-sandboxes).

### add an MCP server

See [mcp.md](mcp.md#other-servers-behind-atlas).

### keep work and private things apart

Use one home for each: [homes.md](homes.md).

### share agents and skills

Agents and skills are plain folders. Copy only those:

```sh
mkdir -p ~/shared/agents ~/shared/skills
cp -R ~/.atlas/agents/release-manager ~/shared/agents/
cp -R ~/.atlas/skills/global/version-check ~/shared/skills/
rm -f ~/shared/skills/version-check/.provenance.yaml
```

The removed file records where on your Mac you imported the skill from. Read the rest once before you pass it on, looking for names, paths and customer details. Do not share `config/`, `state/`, `logs/` or `backups/`: they describe your projects, tools and history. The other person adds them with `atlas skills import <folder>` and `atlas agents create <id> --file AGENT.md=… --file profile.yaml=…`, and approves what they may do. Permissions you gave are not passed on.

### update without losing my changes

Your home is not part of the program, so an update does not touch it. Starter agents you added are copies and stay as you changed them. See [upgrading.md](upgrading.md).

## Four starting points

| You are | Start with |
|---|---|
| an **independent developer** | `code-reviewer`, connected to each tool you use; a check for each project |
| a **local AI enthusiast** | `providers-local.yaml`; `--local-only` on your projects; `atlas run` with `--provider pi-local` |
| a **game developer** | a Unity profile from the examples, granted for that one project; an agent that knows your conventions |
| a **small software team** | a shared repository with `agents/` and `skills/` folders. Each person imports and approves for themselves: Atlas has no central management and no shared permissions |
