# Maintaining Atlas

For people who change Atlas. [CONTRIBUTING.md](../CONTRIBUTING.md) says how to make a change; this page says what belongs in Atlas and what must stay compatible.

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

## Change something

[Where to change what](development/where-to-change.md) has a section for each kind of change, from a worker harness to a data format. The rules behind it: [one owner for each rule](development/owners.md), [architecture](development/architecture-rules.md), [reuse and extension](development/reuse-and-extension.md), [testing](development/testing.md).

A harness counts as supported only after the real program, started in an empty user folder, listed the Atlas tools. Record its version in [compatibility.md](compatibility.md), and write "not tested" where that is so.

## Backward compatibility

- A user's home must work after an update without edits. If its format has to change, raise `HOME_SCHEMA` in `home.py`; an older program then refuses the home.
- Entries in coding tools are written by the installed version. If their form changes, `atlas sync` must replace the old form, and a test must show it.
- Removing or renaming a command, setting or error code needs a changelog entry that says what to do instead.

## Decisions that stand

With their reasons in [decisions](decisions/README.md): no plugin runtime, no default model or provider, no worker without an equal sandbox, one package with enforced directions. One more has no page of its own: **the registration names the home**, always, because a coding tool starts without the user's environment.
