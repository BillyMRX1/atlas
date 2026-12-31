# Working on Atlas

For every contributor, human or AI. Read this page, then only the page that your task needs.

Atlas gives the AI coding tools on one computer the same agents, skills and MCP tools, and runs approved work in a sandboxed worker. It is one Python package, `core/atlas_core`, without a server or a database of its own except the scheduler's. It starts with nothing switched on.

## Before you edit

1. Find your task in [where-to-change.md](docs/development/where-to-change.md). It names the module, the existing code, the tests and the usual mistakes.
2. Look for the rule you need in [owners.md](docs/development/owners.md). If it has an owner, call it. If it is nearly right, extend the owner. Do not write a second version.
3. Read the code around your change and one test of it.

## Where code goes

A front door (`cli`, `gateway`, `gui_server`) translates and calls an operation in `api` or `sched.service`. The operation uses modules that decide (`policy`, `resolver`, `changes` …). `runner` starts processes; `workers/` holds one adapter for each harness. Shared ground (`errors`, `paths`, `platforms`, `redact`, `fsutil`, `owned`, `job_states`) knows none of them. Imports go only downward: [architecture-rules.md](docs/development/architecture-rules.md).

- A rule about what is allowed never stands in a front door.
- `runner` never names a harness. `platforms` is the only place that asks which system this is.
- A sandbox is described once, as a `fence.Fence`; one backend for each system keeps it or refuses. No second engine for a system: [0014](docs/decisions/0014-one-fence.md).
- Continuity, review and the scheduler are optional: import them inside the function that uses them.

New function, module, dependency or abstraction? [reuse-and-extension.md](docs/development/reuse-and-extension.md) says when. No `utils`, `helpers` or `common`.

## Never

- Weaken a sandbox, an approval, a deny rule, a digest check or the masking of secrets, or make one optional. If something cannot be done safely, refuse and say why. No quiet fallback.
- Make a worker run where `platforms.sandbox_refusal` refuses.
- Write to the program's own folder, to a real `~/.atlas`, or to a coding tool's settings, in code or in a test.
- Commit names, home paths, private projects, keys, or a default model, provider or time zone.
- Remove or loosen a test so that a change passes.

## Check your change

```sh
python3 dev/check.py                               # structure, two seconds, no installation needed
.venv/bin/python -m pytest tests/test_<area>.py    # the area; the table in where-to-change.md names it
.venv/bin/python -m pytest                         # everything, before you say that it is done; about 12 minutes
```

A change is done when a test fails without it, `dev/check.py` passes, the documents it makes wrong are corrected, and `CHANGELOG.md` has a line if a user can notice it. Report what you ran and what you did not. More: [testing.md](docs/development/testing.md).

## Every system

Say in `dev/capabilities.toml` what your change does on macOS, Linux and Windows, and claim only what ran there: [parity.md](docs/development/parity.md). `dev/check.py` compares the list with the program.

## Also

- What may not break for users: [maintaining.md](docs/maintaining.md). Security model: [security-model.md](docs/security-model.md).
- Why things are as they are: [decisions](docs/decisions/README.md). Known weak spots: [technical-debt.md](docs/development/technical-debt.md).
- Giving a task to a small or local model: [assignments.md](docs/development/assignments.md).
