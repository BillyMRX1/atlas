# 0005 A worker gets the skill content that was approved with its agent

**State:** accepted. **Kind:** record of an earlier decision, read from the changelog and `dependencies`. **Date recorded:** 2026-12-31. **Replaces:** none.

**Context.** Agents use shared skills, which change on their own.

**Problem.** An approved agent would silently work by other instructions after a skill was updated.

**Options.** Always the newest content; a copy in each agent; or a digest approved with the agent and the content stored once.

**Decision.** The digest. `delivery.shared_skills: live` chooses the other behaviour explicitly.

**Why.** Approval must mean this content. Copies would lose the reason to share.

**Consequences.** After an update of a skill the agent is shown as out of date until somebody approves again.

**Compatibility.** The digest of a folder is a format: changing how it is computed invalidates every approval.

**Checked by.** `tests/test_dependencies.py`.
