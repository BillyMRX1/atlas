# Architecture

```mermaid
flowchart TB
  subgraph you["You and your tools"]
    T[Terminal] ; H[Coding tool] ; W[Browser]
  end
  T --> CLI[atlas command]
  H --> MCP[atlas-mcp gateway]
  W --> GUI[local web page]
  CLI --> API[one backend: api.py]
  MCP --> API
  GUI --> API
  API --> CH[staged changes and approvals]
  API --> RES[provider and policy resolution]
  RES --> RUN[runner]
  RUN --> A1[Claude Code] & A2[Codex] & A3[Antigravity]
  RUN --> SB[macOS sandbox] --> A4[Pi + local model]
  API --> VER[verification sandbox]
  CH --> HOME[(Your home: ~/.atlas)]
  S[scheduler] --> RUN & VER
```

The three front doors call the same functions, so a rule holds whichever one is used.

## Three places

| Place | Contains | Updated by |
|---|---|---|
| Program | code, schemas, defaults, templates, starter content, web page | installing a version; never written at run time |
| Home (`~/.atlas`) | agents, skills, configuration, history, backups | you, through staged changes |
| Harness settings | one MCP entry that names your home, skill links, one marked text block | `atlas install`, `sync`, `uninstall` |

`paths.py` is the only module that knows this layout.

## Layers

- **Core**: home, configuration, agents, skills, changes, projects, policies, resolution, runner, verification, activity log.
- **Adapters**: one file per harness in `integrations/adapters/`, and one command builder per worker type in `runner.py`.
- **Optional parts**, which the core commands do not load: MCP gateway, web page, scheduler, quota readings, on-demand models, device and desktop QA (experimental).
- **Optional content**: `starter/`. Never installed by itself.
- **Your home**: never part of the program.

What belongs where, and which interfaces are stable: [maintaining.md](maintaining.md).

## A delegated run

```mermaid
sequenceDiagram
  participant C as Caller
  participant A as Atlas
  participant W as Worker
  C->>A: run(agent, task, folder)
  A->>A: agent active and unmodified? folder registered?
  A->>A: resolve provider and model, apply every worker policy
  A->>A: provider authorized? isolation good enough? free slot?
  A->>W: start with a small environment, time limit and sandbox
  W-->>A: output
  A->>A: mask secrets, check which model answered, store
  A-->>C: short result and a handle for the full text
```

A failed check ends the run with a reason; no other provider is tried. The scheduler can go on to another route only if the approved schedule lists it.

## Main modules (`core/atlas_core/`)

| Module | Does |
|---|---|
| `api.py` | every operation; used by all front doors |
| `changes.py` | staging, approval, backup, recovery |
| `agents.py`, `skills.py`, `starter.py` | content |
| `config.py`, `projects.py`, `policy.py` | settings and authorization |
| `resolver.py`, `worker_policy.py` | which provider and model |
| `runner.py`, `capture.py` | starting workers and keeping their output |
| `vsandbox.py`, `verify_loop.py` | sandboxed checks and repair |
| `harness.py`, `gateway.py`, `gui_server.py` | connections |
| `sched/` | scheduler |
| `release.py` | managed releases |

## Platform

These rely on macOS: the sandbox (`sandbox-exec`), process checks in `vsandbox.py`, keychain references, notifications, and memory and GPU readings. Configuration, agents, skills, changes and resolution are ordinary Python on a Unix system. A port would first need equal isolation for workers; until then Atlas refuses to start on other systems.
