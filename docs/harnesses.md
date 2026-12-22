# Harnesses

A harness is the tool you work in. Connecting one gives it your skills, the Atlas MCP server and a short note on how to use them. The same product can also be a [provider](providers.md); the two are separate, and connecting a harness does not authorize it as a worker.

| Harness | Skills | MCP | Instructions |
|---|---|---|---|
| `claude` | `~/.claude/skills` | `claude mcp add-json` | `~/.claude/CLAUDE.md` |
| `codex` | `~/.agents/skills` | `codex mcp add` | `~/.codex/AGENTS.md` |
| `antigravity` | `~/.agents/skills` | `~/.gemini/config/mcp_config.json` | `~/.gemini/GEMINI.md` |
| `pi` | `~/.agents/skills` | `~/.pi/agent/mcp.json` | `~/.pi/agent/AGENTS.md` |
| `opencode` | `~/.agents/skills` | `opencode.json` | `~/.config/opencode/AGENTS.md` |

```sh
atlas doctor                          # which tools are found, and their state
atlas install claude --dry-run        # show the change
atlas install claude --apply          # approve it by code
atlas install --all --component skills --dry-run
atlas sync --apply                    # after adding or disabling skills
atlas uninstall claude --apply
```

Atlas adds only its own entries: one MCP server named `atlas`, one link per skill, and one marked block in the instruction file. It leaves the rest alone, and does not replace an entry that you made or changed. Start a new session in the tool afterwards.

The entry names your Atlas home, because the tool starts Atlas without your terminal's settings. A tool can be connected to one home at a time: [homes.md](homes.md). Tested versions: [compatibility.md](compatibility.md).

`atlas import <harness>` lists the skills and MCP servers a tool already has. It changes nothing and shows no secrets.

## Any other tool

If it can run a shell command, no connection is needed:

```sh
atlas --json --caller mytool agents list
atlas --json --caller mytool agents load code-reviewer
```

`--caller` is a label for the activity log and for session policies. An unknown caller has no provider of its own, so runs must name one with `--provider`.
