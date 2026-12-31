# Reuse and extension

## The order of questions

1. **Does it exist?** Search `docs/development/owners.md`, then the code for the noun (`lock`, `digest`, `budget`).
2. **Is it nearly right?** Extend the owner. A parameter with a default is fine if every caller could want it. A parameter that only says who is calling is not: then the rule belongs to the caller.
3. **Is it new, and about the same thing?** Add a function to that module.
4. **Is it a new thing?** Add a module, if you can say in one sentence what it decides or does and which group of `dev/architecture.toml` it stands in.

Two pieces of code are duplicates if a change of the rule must change both. Then join them. If they only look alike, leave them, and say so in the list at the end of owners.md.

## Real examples

| Before | What happened | Now |
|---|---|---|
| The ledger refused 4 shapes of credentials, the masking knew more | A key of a newer kind could be stored | `redact.holds_credential` |
| Each front door read files named by the user in its own way | Eleven commands ended in a Python traceback | one reader in `cli` |
| "timeout" was missing in one of several lists of final states | It would have been taken for running | `job_states` |
| `runner` had a branch for each harness in nine places | A new harness meant changing the engine | `workers/` with one adapter each |

## An abstraction needs two users

`workers/contract.py` exists because four harnesses use it. Do not add a base class, registry, factory or interface for one implementation, or for one that may come later. Data in a table is better than a class, a function better than an object.

There is no `utils`, `helpers`, `common` or `misc`. A function without a home shows that its owner is not yet clear; ask what it decides.

## A new dependency

First the standard library, then what `pyproject.toml` already has. A new package needs: a reason, a licence that allows use, a check of what it brings along, the entry in `dev/architecture.toml` with the only module that may import it, `uv lock`, and a line in the changelog. It must work or be absent on macOS, Linux and Windows.

## A new optional part

Its own module or folder, a group with `optional = true`, imported only inside the functions that use it, off until someone turns it on, and rows in `tests/test_optional_parts.py`. If it is missing or its settings are broken, whoever asks for it is told; everyone else notices nothing.
