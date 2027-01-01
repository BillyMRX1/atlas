# 0016 Apache License 2.0 for Atlas Community

**State:** accepted. **Kind:** new decision. **Date recorded:** 2027-01-02. **Replaces:** none.

**Context.** Public preview releases `v0.5.0-alpha.1` and `v0.5.0-alpha.2` were published with all rights reserved while the owner evaluated license options.

**Problem.** Without a license, invited evaluators and the public cannot lawfully use, modify, or redistribute Atlas, and external contributors cannot submit code under clear terms.

**Options.** Apache-2.0 (express patent grant, contribution terms in Section 5, trademark exclusion), MPL-2.0 (file-level copyleft), or MIT (minimal notice).

**Decision.** License Atlas Community under the unmodified [Apache License, Version 2.0](../../LICENSE), with copyright notice in [NOTICE](../../NOTICE):

```
Atlas
Copyright 2026-2027 Brilian Ade Putra
```

- Package metadata declares `license = "Apache-2.0"` and `license-files = ["LICENSE", "NOTICE"]`.
- `Private :: Do Not Upload` remains in `pyproject.toml`; PyPI publication is a separate decision.
- No mandatory CLA or DCO sign-off is imposed in this decision; Section 5 of Apache-2.0 governs contributions by default. Whether to add a DCO or CLA remains a separate owner decision.
- Previously published prereleases (`v0.5.0-alpha.1`, `v0.5.0-alpha.2`) are not retroactively altered or retagged.

**Why.** Atlas integrates with third-party coding tools and accesses local workspaces; Apache-2.0 provides explicit patent, trademark, and contribution terms aligned with direct dependencies such as `fastmcp` and `tzdata`.

**Consequences.** Unresolved provenance questions (pre-history authorship, AI-assisted commit copyrightability across jurisdictions, employment/client IP agreements, and product-name trademark clearance) remain documented separately for owner review before any public release.

**Checked by.** `tests/test_release_documents.py::test_the_license_is_the_same_everywhere` and isolated wheel/sdist inspection.
