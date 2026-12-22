---
name: write-release-notes
description: Use when preparing release notes or a changelog entry from commits, merged changes or a diff. Produces notes for users, not a commit list.
---

# Write release notes

1. List the changes between the two versions from the repository, not from memory.
2. Drop what a user cannot notice: refactoring, internal tests, formatting.
3. Group the rest: **Breaking**, **Added**, **Changed**, **Fixed**, **Security**. Leave out empty groups.
4. Write each entry from the user's side: what is different and what they need to do. One sentence is usually enough.
5. For every breaking change, give the old behaviour, the new behaviour and the steps to move over.
6. Check each statement against the code. Remove anything you cannot confirm.

Put breaking changes first. Do not announce features that are switched off or unfinished.
