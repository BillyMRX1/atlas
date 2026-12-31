# 0004 No default provider or model, and no quiet fallback

**State:** accepted. **Kind:** record of an earlier decision, read from docs/maintaining.md and the resolver. **Date recorded:** 2026-12-31. **Replaces:** none.

**Context.** Atlas can send work to paid services, to subscriptions and to a local model.

**Problem.** A guess would send somebody's work to a place, or a bill, that they did not choose.

**Options.** A sensible default; the first that answers; or a refusal that names the choices.

**Decision.** The refusal. Alternatives are used only where the user listed them, as in a schedule's routes.

**Why.** A refusal costs a minute once. Private code at the wrong provider cannot be taken back.

**Consequences.** The first run needs a setting. The result always says which model answered, or that it cannot be told.

**Compatibility.** None.

**Checked by.** `tests/test_repository_boundary.py`, `tests/test_worker_policy.py`.
