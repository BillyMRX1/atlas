# Testing

```sh
python3 dev/check.py                             # structure and documents
.venv/bin/python -m pytest tests/test_runner.py  # one area
.venv/bin/python -m pytest                       # all; macOS only
.venv/bin/python -m pytest tests/portable        # Linux and Windows
```

- **A test shows behaviour through a public name.** Prefer the operation, command or MCP tool over a private function. Tests that reach into `_names` break with every tidy-up.
- **It must be able to fail.** Undo your change and see it fail. A test that repeats the code, or checks that text stands in a source file, proves little.
- **No real tools.** `atlas_env` in `tests/conftest.py` gives a new home and a fake user folder. Workers are small scripts. Copy the shape of a real answer, not one that you imagine: a wrong stand-in hides the fault it should find.
- **A refusal is tested with what follows from it:** nothing started, nothing written, and a message that says why.
- **Processes and time.** Wait for a condition with a limit; do not sleep and hope. End only what the test started.
- **Files.** Name the encoding. Use `tmp_path`. A test never writes into the repository; the suite checks that.
- **Global state.** `cli.JSON`, the environment and `sys.modules` come back to what they were (`monkeypatch`).

Simulated systems (`tests/platform_simulation.py`) show that code takes the right branch. They are no proof that Atlas works on Windows or Linux; only a run there is.

Sandbox tests need the real system: a skipped sandbox test shows nothing. On GitHub `sandboxes.yml` runs them; `dev/sandbox_gate.py` reads pytest's JUnit file and fails when a required test was skipped, blocked or is missing. A new test named `test_real_*` belongs in `dev/sandbox-tests.toml`. The real Pi runs with `ATLAS_REAL_PI=1`.

A harness that exists only in the tests, `tests/fixtures/synthetic_harness.py`, shows that a new one needs no change of the engine.
