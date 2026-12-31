# 0002 Every shared rule has one owner

**State:** accepted. **Kind:** new decision. **Date recorded:** 2026-12-31. **Replaces:** none.

**Context.** Credentials, final states, ending of processes, errors, reading of files named by a user, and the facts about harnesses were each decided in two to eleven places, with different results in some.

**Problem.** A correction in one place left the others wrong. The ledger accepted kinds of keys that the masking knew.

**Options.** Merge everything that looks alike; or write a list of owners and merge only what must change together.

**Decision.** The second. [owners.md](../development/owners.md) is the list, and says also what is alike on purpose.

**Why.** Merging by looks would have joined masking with refusing, and the scheduler's words with those of the job record, which have different duties.

**Consequences.** Front doors and adapters translate and never decide. Whoever needs a variant extends the owner or explains the second one in the list.

**Compatibility.** The ledger refuses more kinds of credentials than before.

**Checked by.** The rules in `dev/architecture.toml`; `tests/test_job_states.py`.
