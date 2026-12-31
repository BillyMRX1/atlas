# Extending Atlas

Most needs are met without code:

| You want | Use |
|---|---|
| a new role | [an agent](agents.md) |
| a repeatable method | [a skill](skills.md) |
| a connection to a service | [an MCP server](mcp.md) |
| another local model server | [a provider entry](providers.md#several-servers) |
| your own project checks | a profile in `config/verify_profiles.yaml` |
| scheduled scripts | [a registered command](scheduling.md#commands-you-register-yourself) |
| messages to a chat service | a registered command in a schedule, or an MCP server |
| work that somebody asks for, with choices | [a schedule with trigger `manual`](scheduling.md#work-on-request) |
| your own program, bot or service around Atlas | [a companion program](companion-programs.md) |

There is no plugin interface, and none is planned while these cover the known needs. Your code never runs inside Atlas. What an outside tool may rely on is listed in [maintaining.md](maintaining.md#what-extensions-may-rely-on). These need a change to the code:

- **A harness**: one YAML file in `integrations/adapters/`, checked by `schemas/harness-adapter.schema.json`.
- **A worker type**: an adapter in `core/atlas_core/workers/`, its entry there, and a provider in `defaults/providers.yaml`. It must state its isolation truthfully.
- **A check result format**: a parser in `verify_loop.py`.

Atlas itself reports schedule events in its inbox and, if you turn it on, as macOS notifications. It contains no chat, email or messaging integration.

## For contributors: rules for optional parts

1. The core must start without it. Import it inside the function that uses it.
2. It is off until a user configures it, and does nothing at import time.
3. It keeps the core's limits: registered projects, staged changes, sandboxing, masking.
4. It says clearly what is missing if a dependency or setting is absent.
