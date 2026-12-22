# Several homes

One home is enough for most people. Use more than one to keep things fully apart, for example personal work and a client's. Each home has its own agents, skills, projects, providers, approvals, schedules and history, and inherits nothing from another. What they still share is listed [below](#what-homes-share).

## Create and use a second home

```sh
atlas --home ~/atlas-work init
atlas --home ~/atlas-work starter add code-reviewer
atlas --home ~/atlas-work status
```

`--home` comes before the command. It wins over the `ATLAS_HOME` variable, which wins over `~/.atlas`. The path must be absolute; a shell turns `~` into one. Spaces and accents are fine. If you use a home often, an alias helps:

```sh
alias atlas-work='atlas --home ~/atlas-work'
```

If the named home does not exist, Atlas stops. It never uses another one instead.

## Connect a coding tool

A coding tool starts Atlas later, without your terminal's variables. So the entry that `atlas install` writes names the home:

```sh
atlas --home ~/atlas-work install codex --apply
```

From then on Codex uses that home, also after a restart, and whatever `ATLAS_HOME` says.

**Atlas manages one home per tool and user account.** If `codex` is connected to one home, installing from another reports a `conflict` and changes nothing. You can give each tool its own home, such as Claude Code the personal one and Codex the work one. To move a tool to another home:

```sh
atlas --home ~/atlas-work uninstall codex --apply
atlas install codex --apply
```

Codex, Antigravity, Pi and OpenCode read skills from the same folder, `~/.agents/skills`. If you connect two of them to different homes, both see the skills of both homes. Where a name exists twice, the first one stays and `atlas doctor` shows a `conflict` for the other home; this always happens with the `atlas` skill, is harmless there because it is the same file, and ends with `atlas sync --apply` after the first home is disconnected. For a full separation, use separate macOS accounts.

Atlas configures a tool's standard folder. It does not follow `CODEX_HOME` or `CLAUDE_CONFIG_DIR` when connecting.

## Entries made by an earlier version

Before 0.1.0a1 was finished, entries did not name the home, so a tool always opened `~/.atlas`. `atlas doctor` says that such an entry is out of date. Run `atlas sync --apply` with the home you want.

## What homes share

- **The program.** All homes use the version that is installed.
- **Locks** for model servers, the GPU and builds, so that two homes do not overload one machine.
- **Your macOS account.** Homes keep things apart; they are not a wall between them. A program running as you can read all of them.

## Move or delete a home

Entries in your tools contain the path. Disconnect first, move the folder, then connect again:

```sh
atlas --home ~/atlas-work uninstall --apply
mv ~/atlas-work ~/work/atlas
atlas --home ~/work/atlas install codex --apply
```

Projects inside a home are absolute paths and do not move with it.
