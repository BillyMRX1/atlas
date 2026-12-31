# 0001 One package with enforced directions, not layers of folders

**State:** accepted. **Kind:** new decision. **Date recorded:** 2026-12-31. **Replaces:** none.

**Context.** Before 0.5 `core/atlas_core` had 68 modules in one flat package and two subpackages. Twenty modules imported each other inside functions, eleven used private names of another one, and adding a harness meant editing the engine in nine places.

**Problem.** Nobody, human or AI, could tell from the code where a change belongs, and nothing stopped the next cycle.

**Options.** A: keep the folders, give shared rules one owner, break the cycles, enforce directions by a check. B: move everything into `domain/`, `application/`, `infrastructure/`, `interfaces/`. B shows the layers in the path, but it touches every import in 68 modules and about 80 test files, breaks open branches and the history of each file, and fixes none of the duplicated rules by itself. Services or a plugin runtime were not considered further: Atlas runs on one computer for one person.

**Decision.** A. The groups stand as data in `dev/architecture.toml`; a new module must be given a group.

**Why.** The faults were wrong directions and rules without an owner, not wrong folders. A cures both with about a tenth of the changed files.

**Consequences.** The layers are visible in a file and a diagram instead of the path. Large modules remain where they do one thing. Moving to B later stays possible, and is easier without cycles.

**Compatibility.** None. All commands, MCP tools and operations stayed.

**Checked by.** `dev/check.py`, `tests/test_architecture.py`.
