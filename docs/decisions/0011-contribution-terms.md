# 0011 Running, delivering, accepting and verifying are counted apart

**State:** accepted. **Kind:** record of an earlier decision, read from the module's documentation; the count of unknown endings is new. **Date recorded:** 2026-12-31. **Replaces:** none.

**Context.** The ledger answers how much accepted work a local model did.

**Problem.** Early versions took a process that ended well for accepted work, and let later attempts change the owner.

**Options.** One number; or separate sections in which unknown stays unknown.

**Decision.** Separate sections. The owner is fixed when work is accepted; only an explicit event moves it. No estimate, no saving in money.

**Why.** A flattering number would lead to wrong decisions about what to give to a local model.

**Consequences.** Reports are longer, and often say that something cannot be measured.

**Compatibility.** Old ledgers are read by the same rules. New in 2.6: attempts whose ending nobody saw have a line of their own.

**Checked by.** `tests/test_contribution_binding_25d.py`, `tests/test_job_states.py`.
