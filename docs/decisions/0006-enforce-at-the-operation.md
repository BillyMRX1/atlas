# 0006 Permissions are enforced behind the front doors

**State:** accepted. **Kind:** record of an earlier decision, read from docs/architecture.md and `policy`. **Date recorded:** 2026-12-31. **Replaces:** none.

**Context.** The command line, MCP and the web page reach the same operations.

**Problem.** A rule in one door is no rule for the others.

**Options.** Checks in each door; or checks in the operation and one middleware for all MCP tools.

**Decision.** The second. Deny wins; the home can tighten; a looser value counts only with the owner's approval of that exact file.

**Why.** The number of doors grows, the number of rules should not.

**Consequences.** A door never holds a rule. A tool can stage a change and cannot approve it.

**Compatibility.** None.

**Checked by.** `tests/test_mcp_authorization.py`, `tests/test_security_boundaries.py`.
