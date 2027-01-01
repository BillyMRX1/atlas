# Contributing

> Contributions are accepted under the [Apache License 2.0](LICENSE) (see Section 5: Submission of Contributions). Only submit work you have the right to license under these terms. No separate CLA or DCO sign-off is required at this stage; that remains a separate project decision.

## Set up

You need git and [uv](https://docs.astral.sh/uv/).

```sh
uv sync --frozen
.venv/bin/python -m pytest
.venv/bin/python -m pytest tests/test_harness.py   # one area
```

The whole suite needs macOS. On Linux and Windows run `tests/portable` and `tests/test_setup.py`. Code that differs between systems belongs in `core/atlas_core/platforms.py`, and a test keeps it there.

Python 3.12 is the oldest supported version and 3.14 the newest tested one. Dependencies are pinned in `pyproject.toml` and `uv.lock`; change both together with `uv lock`.

Tests use a temporary home and a fake user folder. They start no real AI tool or model, and need no account. They take several minutes: some check time limits and recovery with real processes. The sandbox tests need a Python installed by uv or Homebrew.

`integrations/hooks/` holds optional hooks for contributors to try. They are not installed or documented for users.

`tests/browser_workflow.cjs` is a manual check of the web page. It is not part of the test run.

## Style

`python3 dev/check.py` checks the structure and the documents. No formatter is enforced. Follow the code around your change, keep functions small, and write a comment only for what the code cannot say. Documentation uses plain, short sentences and claims only what was tested.

Start with [AGENTS.md](AGENTS.md); it is for people too. Where a change belongs: [where-to-change.md](docs/development/where-to-change.md). What must stay compatible: [docs/maintaining.md](docs/maintaining.md). How a version is made: [docs/releasing.md](docs/releasing.md).

## Rules

1. **Nothing personal.** No names, home paths, private project names, model choices or time zones as defaults. `tests/test_repository_boundary.py` checks this.
2. **Nothing switched on.** A new home has no provider, project, agent or schedule.
3. **No quiet fallback.** If something is unavailable, refuse and say why. Alternatives are used only where the user listed them, as in a schedule's routes.
4. **Security limits are not preferences.** Do not make a sandbox, an approval or a deny rule optional to make something easier.
5. **One backend.** Put behaviour in `api.py` and the modules behind it, not in a front door.
6. **Program and home stay apart.** Code never writes to its own folder, and updates never change a user's content.
7. **Keep optional parts optional.** See [docs/extensions.md](docs/extensions.md).

## A change

- Keep it small and about one thing.
- Add a test that fails without it. Do not weaken or remove a test to make a change pass.
- Update the documentation that it makes wrong, and add a line to `CHANGELOG.md`.
- For content from elsewhere, say where it is from and under which license.

Report security problems as described in [SECURITY.md](SECURITY.md), not in a public issue.
