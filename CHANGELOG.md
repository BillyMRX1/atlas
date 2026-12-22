# Changelog

## 0.1.0a1 (not released)

First version prepared for the public.

### Added

- Shared agents, skills and MCP tools for Claude Code, Codex, Antigravity, Pi and OpenCode. What was tested: `docs/compatibility.md`.
- Delegated runs with worker policies, project permissions and a macOS sandbox for local workers.
- Sandboxed verification and an optional repair loop.
- Scheduler with approvals, resource limits, quota limits and an inbox.
- Staged changes with approval, backup and recovery; a local web page.
- `atlas starter`: five example agents and two skills, installed only when you add them.
- `atlas skills delete` and `atlas schedule template`.
- `atlas version` and `atlas doctor --system`.
- Installation as a Python package, besides managed releases.
- For local model servers: `health_path`, `max_concurrent_runs`, `model_processes` and `keychain:` key references.

- Work on request: schedules with trigger `manual`, declared inputs, request limits and promised output files.
- For programs around Atlas (`docs/companion-programs.md`): `atlas schedule events`, `atlas schedule run --reference`, `atlas schedule logs --artifact … --save`, `atlas run --reference/--no-tools/--discard-trace`, `atlas jobs --reference`, and `interface` in `atlas version`.
- `config/commands.d/`: one file of commands per integration.
- Exit code 65 in work on request: the program refuses these inputs. Such a run does not count towards pausing the schedule.
- `extend: {gpu: true}` for commands and checks: Metal without a window, after your approval. A Python environment outside the project keeps its packages.
- `--home` for `atlas` and `atlas-mcp`, and guides for customizing Atlas, several homes, compatibility and maintaining.

### Fixed before the first release

- `atlas --json schedule logs <run> --artifact <name>` ignored `--artifact`. It now returns the artifact.
- A run without tools is refused for workers that cannot do it, instead of ignoring the restriction.
- `atlas doctor --system`, `atlas models` and `atlas resolve` say whether Atlas accepts delegated runs on a provider, and why not. Before, an authorized provider without a sandbox or with an old Codex was called ready.
- The web page no longer shows a command for the standard home if it cannot find out which home it serves.
- A requested run starts within about a second instead of at the scheduler's next round.
- Stopping the program that asked for an on-demand model could also end the process that brings the main model back, and its hold then blocked every later local run. That process now runs on its own and finishes, writes its outcome to `model-switch.log`, and a refusal names a hold left by a job that has ended and how to remove it. The main model is also started again if the on-demand server ends at the very moment Atlas stops it.
- Codex workers got the MCP servers, plugins and connectors from your Codex settings. The Atlas gateway among them could have been used to start further workers. They are now switched off for workers, and a run is refused if that fails or if Codex is older than 0.169.0.
- Connected tools always opened `~/.atlas`, even if they were connected from another home. Entries now name their home. If you tried an earlier build, run `atlas sync --apply`.

### Known limits

- macOS only. No background service for the scheduler. Desktop QA always refuses to start an app.
