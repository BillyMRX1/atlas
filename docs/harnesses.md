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

## Seeing, undoing

`--dry-run` shows every file and line before anything changes. `--apply` asks for a code, saves the present files, and changes them. `atlas doctor` then says for each part: `installed`, `drift` (somebody changed the entry) or `conflict` (the name was taken; Atlas left it alone). To undo:

```sh
atlas uninstall claude --apply
atlas backups
```

`uninstall` removes Atlas's own entries and nothing else. `atlas rollback <backup> --apply` puts the saved files back.

## Cursor and other MCP clients

Atlas has no built-in connection for these, and it was not tested with them. Any client that starts MCP servers over stdio should work with this entry; Cursor reads it from `~/.cursor/mcp.json`:

```json
{
  "mcpServers": {
    "atlas": {
      "command": "/full/path/to/atlas-mcp",
      "args": ["--caller", "generic-shell", "--home", "/full/path/to/your/.atlas"]
    }
  }
}
```

1. Make a copy of the client's file.
2. Add only the `atlas` entry to the servers that are there. `atlas-mcp` stands next to `atlas`: `which atlas` shows the folder, on Windows `(Get-Command atlas).Source`. `atlas setup --plan` shows your home. In JSON, write Windows paths with `\\` or `/`, and `atlas-mcp.exe`.
3. Restart the client and ask it to *"list my Atlas agents"*.

To undo, remove the entry. The client gets the agents and tools, not the linked skills or the note in its instructions. For clients that show every tool to the model, add `"--mode", "direct"`.

## Any other tool

If it can run a shell command, no connection is needed:

```sh
atlas --json --caller mytool agents list
atlas --json --caller mytool agents load code-reviewer
```

`--caller` is a label for the activity log and for session policies. An unknown caller has no provider of its own, so runs must name one with `--provider`.

## Linux and Windows

`atlas install` writes the same entries; on Windows a skill is connected with a directory junction. Loading agents, skills and MCP tools needs no sandbox, so it is not limited there; as workers these tools are refused on Linux and Windows, except Pi: [platforms.md](platforms.md). None of these tools has been tried with Atlas on Linux or Windows yet. To try one:

```sh
atlas install codex --dry-run
atlas install codex --apply
```

Start a new session in that tool, ask it to *"list my Atlas agents"*, and compare with `atlas agents list`.
