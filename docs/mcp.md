# MCP

Atlas is an MCP server for your coding tool, and a gate in front of other MCP servers.

## Atlas as a server

`atlas install <harness>` sets this up. By hand, the command is `atlas-mcp --caller <harness> --home <your home, as an absolute path>` over stdio. Its tools list and load agents, start and follow runs, read results, and stage changes. A change that needs the owner cannot be approved through MCP.

`--mode codemode` (default) offers search and a small sandboxed script runner, which keeps the tool list short. `--mode search` offers search only. `--mode direct` lists every tool.

## Other servers behind Atlas

```sh
cat > issues.json <<'JSON'
{"transport": "stdio", "command": "/usr/local/bin/issues-mcp", "args": [],
 "env_refs": {"ISSUES_TOKEN": "keychain:issues-token"},
 "data_locality": "remote", "project": "website",
 "tools": {"search": {"effect": "read", "default_access": "read_only"}}}
JSON
atlas mcp add issues issues.json
```

`data_locality` says where the server sends your data. Use `local` only if everything stays on this Mac. A `remote` server, or one that does not say, is tied to one registered `project`, and works only in sessions started with `atlas-mcp --project <id>`.

Adding a server needs your approval, because it is a program that Atlas will start. Secrets are references (`keychain:`, `file:` or `env:`), never values.

Each tool states its `effect` and its `default_access`:

| `default_access` | In a session |
|---|---|
| not set, or `ask` | refused: nobody can approve a single call there |
| `deny` | refused |
| `read_only` or `allow` | may be called, in a session without `--agent` too |

So a tool that you register without `default_access` stays closed. A tool with `effect: execute` is never opened this way, nor is one whose name suggests that it runs other tools or commands, such as `batch` or `shell`, unless you state `composite: false` for it. A server's name cannot contain `_`.

A session started with `atlas-mcp --agent <slug>` is limited further, to what that agent was granted. For the server above, the agent's `profile.yaml` needs:

```yaml
permissions:
  network: declared                      # needed for a remote server
  external_destinations: ["mcp:issues"]  # this server, by name
  mcp_tools:
    - {tool: "issues.search", access: allow}
```

Commands that would download a package when they start, such as a plain `npx some-server`, are refused: install the server first.

MCP servers are other people's programs and run with your user account. Atlas controls which tools may be called; it does not sandbox the server.
