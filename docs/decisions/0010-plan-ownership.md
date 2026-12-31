# 0010 The owner of a plan is proven by a private lease

**State:** accepted. **Kind:** record of an earlier decision (revisions 2.5A and 2.5B), read from the changelog and `continuity_lease`; the split into three modules is new. **Date recorded:** 2026-12-31. **Replaces:** none.

**Context.** Several tools can continue one project by a shared file, `.ai/tasks.json`.

**Problem.** Anything in the project can write that file. It cannot prove who may.

**Options.** Trust the file; lock the file; or keep a hash of a secret in Atlas's own state and let the file only inform.

**Decision.** The last. A transfer is complete only when the receiver claims it. A finished run records facts and never changes ownership or acceptance.

**Why.** A file in a project is input from outside.

**Consequences.** A lost session needs recovery by the owner or the end of the lease.

**Compatibility.** The format of the file did not change in 2.6.

**Checked by.** `tests/test_continuity.py`, `tests/test_continuity_25b.py`.
