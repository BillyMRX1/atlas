# Decisions

Why Atlas is built as it is. Read one before you change what it decided. A record is not edited to say something else: write a new one that replaces it.

"New" was decided for version 0.5. "Earlier" was written down on 2026-12-31 from the code, tests, documents and changelog of that day; the options are a reconstruction, not minutes of a discussion.

| | Decision | Kind |
|---|---|---|
| [0001](0001-modular-monolith.md) | One package with enforced directions, not layers of folders | new |
| [0002](0002-one-owner.md) | Every shared rule has one owner | new |
| [0003](0003-optional-parts.md) | Optional parts are loaded when they are used | earlier |
| [0004](0004-no-default-provider.md) | No default provider or model, and no quiet fallback | earlier |
| [0005](0005-pinned-skills.md) | A worker gets the skill content that was approved with its agent | earlier |
| [0006](0006-enforce-at-the-operation.md) | Permissions are enforced behind the front doors | earlier |
| [0007](0007-fail-closed-workers.md) | No worker where there is no equal sandbox | earlier |
| [0008](0008-local-files.md) | Settings and records are local files that a person can read | earlier |
| [0009](0009-one-platform-module.md) | One module knows the operating systems | earlier |
| [0010](0010-plan-ownership.md) | The owner of a plan is proven by a private lease | earlier |
| [0011](0011-contribution-terms.md) | Running, delivering, accepting and verifying are counted apart | earlier |
| [0012](0012-community-and-personal.md) | The repository holds nothing personal | earlier |
| [0013](0013-harness-adapters.md) | The engine names no harness | new |
| [0014](0014-one-fence.md) | One description of a sandbox, one backend for each system | new |
| [0015](0015-strict-verification.md) | Strictly verified coverage counts only evidence that names its proof | new (proposed) |
| [0016](0016-apache-2-0-license.md) | Apache License 2.0 for Atlas Community | new (candidate) |
| [0017](0017-self-upgrade-and-automatic-updates.md) | Self-upgrade and automatic update checks | new (proposed) |

Write one, from the [template](template.md), when a choice is hard to undo, touches safety or a file format, adds a dependency, or changes `dev/architecture.toml`. Not for a normal change: that is what the commit message is for. Take the next number.
