# 0007 No worker where there is no equal sandbox

**State:** accepted. **Kind:** record of an earlier decision, read from docs/maintaining.md and `platforms`. **Date recorded:** 2026-12-31. **Replaces:** none. **Replaced in part by:** [0014](0014-one-fence.md), which gives Linux and Windows an equal fence, so a worker there is no longer refused as such; the rule of this decision stays.

**Context.** Workers run under a kernel sandbox of macOS. On Linux and Windows Atlas has nothing as strict.

**Problem.** Starting them there with weaker limits would look like support and give away the protection.

**Options.** Run with a warning; run in a container; or refuse there and offer the rest.

**Decision.** Refuse. `platforms.sandbox_refusal` is the single gate in front of every way to start a worker.

**Why.** A warning is no limit. A container would be a new trusted component, not tested here.

**Consequences.** Everything except workers and sandboxed checks works on the other systems. The gate opens only with an equal limit, shown on the real system.

**Compatibility.** None.

**Checked by.** `tests/test_platforms_25d.py`, `tests/portable`.
