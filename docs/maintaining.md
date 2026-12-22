# Maintaining Atlas

For people who change Atlas. [CONTRIBUTING.md](../CONTRIBUTING.md) says how to make a change; this page says where things belong.

## Core, user content or extension?

| It is | If | It lives in |
|---|---|---|
| **Core** | every user needs it, or a safety rule depends on it | `core/`, `schemas/`, `sandbox/` |
| **Shipped fact** | it describes a supported tool and is true for everybody | `defaults/`, `integrations/adapters/` |
| **Example** | it helps somebody start, and they will change it | `starter/`, `examples/` |
| **User content** | it depends on a person, project, machine or model | the user's home, never here |
| **Extension** | some users need it and it can use the documented interfaces | outside this repository |

If you are unsure, leave it out of the core.

## What extensions may rely on

| Interface | State |
|---|---|
| Formats of agents, skills and settings files (`schemas/`) | versioned; an incompatible change needs a new `schema_version` |
| `atlas --json …`, its exit codes, and error codes | kept where possible in the alpha; changes are in the changelog |
| `interface` in `atlas --json version` | a number; it rises only when something in [companion-programs.md](companion-programs.md) stops working as described |
| MCP tools named `atlas_*` | the same |
| Everything else, including all Python modules | internal; may change at any time |

Extensions depend on the core. The core never imports, looks for or names one. An extension uses the same front doors as a person: it can stage a change but not approve it, and cannot loosen a policy, a sandbox or a project's access.

## Never commit

Agents, installed skills or settings from a real home; `state`, `logs`, databases and backups; keys, tokens or real addresses; home paths and user names; names of private projects, clients or models. `tests/test_repository_boundary.py` finds the common cases. It cannot know your private names, so check those yourself, outside this repository.

## Add a harness

1. Write `integrations/adapters/<id>.yaml`. The schema is `schemas/harness-adapter.schema.json`.
2. In the tests, install, sync and uninstall in a fake user folder. The user's own entries must survive byte for byte.
3. Start the real program in an empty user folder and see that it lists the Atlas tools. Record the version in [compatibility.md](compatibility.md). Write "not tested" where that is so.

## Add a worker type

This touches `runner.py` (command, environment, output reader), `resolver.py` (program name), `config.py` (isolation), `defaults/providers.yaml` and `schemas/providers.schema.json`. State its isolation as it is, not as you hope. It must be off by default, fail closed, and report which model answered if the tool tells.

## Backward compatibility

- A user's home must work after an update without edits. If its format has to change, raise `HOME_SCHEMA` in `home.py`; an older program then refuses the home.
- Entries in coding tools are written by the installed version. If their form changes, `atlas sync` must replace the old form, and a test must show it.
- Removing or renaming a command, setting or error code needs a changelog entry that says what to do instead.

## Decisions that stand

- **No plugin runtime.** Agents, skills, MCP servers, local providers, checks and commands cover the known needs. Loading foreign code into the process that enforces the limits would weaken them.
- **No default model or provider.** A guess would send somebody's work to a place they did not choose.
- **The registration names the home**, always, because a coding tool starts without the user's environment.
- **macOS only until isolation is equal elsewhere.**
