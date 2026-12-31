# 0008 Settings and records are local files that a person can read

**State:** accepted. **Kind:** record of an earlier decision, read from docs/homes.md and `paths`. **Date recorded:** 2026-12-31. **Replaces:** none.

**Context.** One person uses Atlas on one computer, with several tools at once.

**Problem.** A service or a database would have to run, be secured and be repaired.

**Options.** A daemon with a database; or files in the home with locks and atomic replacement. Only the scheduler has a database, because it must decide between two processes without a gap.

**Decision.** Files. The program's folder is never written; the home never holds code.

**Why.** Files can be read, compared, backed up and repaired without Atlas.

**Consequences.** Every writer needs `fsutil.atomic_write` and a lock where two may write.

**Compatibility.** A home written by an older version must keep working.

**Checked by.** `tests/test_home.py`, `tests/test_compatibility_25b.py`.
