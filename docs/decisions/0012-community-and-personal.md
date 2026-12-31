# 0012 The repository holds nothing personal

**State:** accepted. **Kind:** record of an earlier decision, read from CONTRIBUTING.md and the boundary test. **Date recorded:** 2026-12-31. **Replaces:** none.

**Context.** One person's agents, models and projects grew together with the program.

**Problem.** Shipped personal content would be wrong for others and could reveal something.

**Options.** Two branches; a filter at release; or personal content only in the home, never in the repository.

**Decision.** The last. What helps others to start is an example that is never installed by itself.

**Why.** A filter forgets. What was never there cannot leak.

**Consequences.** Personal integrations use the documented interfaces from outside.

**Compatibility.** None. Which licence applies is still the owner's decision.

**Checked by.** `tests/test_repository_boundary.py`.
