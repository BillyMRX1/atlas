# 0013 The engine names no harness

**State:** accepted. **Kind:** new decision. **Date recorded:** 2026-12-31. **Replaces:** none.

**Context.** `runner`, `resolver`, `config`, `restrictions`, `capture` and three more modules had branches for Pi, Claude Code, Codex and Antigravity.

**Problem.** A new harness meant about nine edits in security-relevant code, and a forgotten one was silent.

**Options.** More branches; a plugin interface; or a table of facts and one adapter module for each.

**Decision.** The table `workers.HARNESSES` and `workers.contract.Adapter`. The engine keeps sandbox, processes, time limits, permission and masking; an adapter builds a command and reads an answer.

**Why.** Four real adapters show that the contract fits. A plugin interface would load foreign code (see 0003).

**Consequences.** A shipped harness needs three files: the entry, the adapter and the provider. An adapter cannot switch a limit off.

**Compatibility.** The setting `executor` accepts the same names; a wrong one is refused with the known ones.

**Checked by.** `tests/test_worker_adapters.py` with a harness that exists only there.
