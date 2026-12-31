# Architecture rules

Atlas is one program made of modules with fixed directions of use. `dev/architecture.toml` holds the rules as data and `dev/check.py` enforces them, also in the test suite (`tests/test_architecture.py`).

```mermaid
flowchart TB
  I["interfaces: cli, gateway, gui_server"] --> O["operations: api, sched.service"]
  O --> S["scheduler (optional)"] & C["continuity (optional)"] & V["review (optional)"] & E
  S --> E["execution: runner, verify_loop"]
  C --> E
  E --> A["adapters: workers/*"]
  A --> R
  E --> X["sandbox: vsandbox"]
  A --> X
  R["rules: policy, resolver, changes, agents …"] --> H["harness facts"] --> F
  X --> F["foundation: errors, paths, platforms, redact, owned …"]
```

A group may use what is below it, not what is above or beside it.

## What is an error

| Check | Why |
|---|---|
| Every module has a group; imports follow the groups, also inside functions | A rule that knows its caller cannot be reused |
| No import cycles | With one, no module can be understood or tested alone |
| No use of another module's `_private` names | It would bind you to something its owner may change |
| `cli` and `api` load no optional part by themselves | Start-up time, and an optional part that fails must not take the rest along |
| Each package from elsewhere is imported only where listed; their number is fixed | Every dependency is something to update and to trust |
| Patterns of a rule appear only at its owner | [owners.md](owners.md) |
| Operations with their parameters and defaults, MCP tools, and commands (`agents show`) in `dev/interface.json` still exist | People and programs call them. Options of commands are not compared; that needs a test |
| Links, files and `module.name` references in the documents exist | A wrong guide is worse than none |

An unused exception and a rule that matches nothing are errors too, so the list cannot rot.

The patterns find the usual ways around an owner, not every one. The same rule in new words is for the reviewer to see.

`--advice` shows large and complicated code. It never fails: length alone is no reason to split. What to do about it stands in [technical-debt.md](technical-debt.md).

## If a check stops you

Usually the code belongs somewhere else; the message says who may import whom. If the structure itself is wrong for a good reason, change `dev/architecture.toml` in the same commit and write a [decision](../decisions/README.md). Do not disguise an import, for example with `importlib`, to pass.
