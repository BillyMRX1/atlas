# 0009 One module knows the operating systems

**State:** accepted. **Kind:** record of an earlier decision, read from its changes and tests. **Date recorded:** 2026-12-31. **Replaces:** none.

**Context.** Atlas was written for macOS and now starts on Linux and Windows.

**Problem.** Questions like `sys.platform == 'darwin'` in many modules cannot be tested or completed.

**Options.** A package for each system; or one module with one function for each capability.

**Decision.** One module, `platforms`, and one for process ownership, `owned`. Callers ask what is possible.

**Why.** The differences are small functions. A package for each system would be mostly empty.

**Consequences.** A new system is a change of `platforms`, `owned` and the service plans.

**Compatibility.** None.

**Checked by.** The rule in `dev/architecture.toml`; `tests/test_platforms_25d.py`.
