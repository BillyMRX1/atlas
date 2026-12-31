# 0003 Optional parts are loaded when they are used

**State:** accepted. **Kind:** record of an earlier decision, read from docs/extensions.md and the code; the enforcement is new. **Date recorded:** 2026-12-31. **Replaces:** none.

**Context.** Continuity, review, the scheduler, the gateway, the web page and on-demand models serve some users only.

**Problem.** An optional part that is loaded at the start makes every command slower and can take all of them down.

**Options.** Separate packages to install; plugins; or modules of the same package that are imported inside the function that uses them.

**Decision.** The last. If a part is missing, whoever asks for it gets the error `part_missing`; nobody else notices.

**Why.** Separate packages multiply the versions to test. Plugins would run foreign code in the process that enforces the limits.

**Consequences.** Imports inside functions are right here and only here.

**Compatibility.** None.

**Checked by.** `tests/test_optional_parts.py`, `tests/test_architecture.py`.
