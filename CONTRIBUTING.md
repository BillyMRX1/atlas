# Contributing

> No license has been chosen yet. Until there is one, please open an issue to talk about an idea and do not send code: it would be unclear how it may be used.

## Set up

You need macOS, git and [uv](https://docs.astral.sh/uv/).

```sh
uv sync --frozen
.venv/bin/python -m pytest
```

Tests use a temporary home and a fake user folder. They start no real AI tool or model, and need no account. They take several minutes: some check time limits and recovery with real processes. The sandbox tests need a Python installed by uv or Homebrew.

`integrations/hooks/` holds optional hooks for contributors to try. They are not installed or documented for users.

`tests/browser_workflow.cjs` is a manual check of the web page. It is not part of the test run.

## Rules

1. **Nothing personal.** No names, home paths, private project names, model choices or time zones as defaults. `tests/test_repository_boundary.py` checks this.
2. **Nothing switched on.** A new home has no provider, project, agent or schedule.
3. **No quiet fallback.** If something is unavailable, refuse and say why.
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
