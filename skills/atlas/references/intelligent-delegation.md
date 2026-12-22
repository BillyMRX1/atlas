# Intelligent delegation and long-session discipline

Read this before multi-step or long-running work that uses Atlas specialists. These rules are operating guidance: Atlas enforces policy, sandboxing, and approvals, but it does not enforce the rules below. Project-specific checks belong in the project, not here.

## 1. Choose the execution mode per subtask

Before each meaningful subtask, assess its complexity, the reasoning depth it needs, how far a mistake would spread, the capabilities it requires (vision, live editor or MCP, write access), what context is available, how capable the current leader is, whether the worker is available (`atlas_list kind=models`), and how earlier worker output turned out.

| Work | Mode | Typical examples |
|---|---|---|
| Strategic | `load` the relevant specialist into a capable leader | architecture, senior design or creative decisions, ambiguous requirements, complex or stateful debugging, high-risk changes, visual quality judgement, independent critical review, acceptance decisions |
| Professional execution | `run` on the authorized worker | implementing an approved spec, writing tests, scoped refactors, routine bug fixes, data or balance calculations, configuration, documentation, backlog drafts |
| Routine operations | deterministic tool or script, then `run` | log extraction, counting, formatting, file inventories, mechanical transforms, report assembly |

- Decide by what the work needs, not by the specialist's title. The same specialist can be used strategically and for execution.
- A common pattern for one feature: load to decide, run to build, check with deterministic tests, load to review.
- Do not delegate trivial one-line edits; the brief would cost more than the edit.
- Do not run the same investigation in the leader while a worker is doing it. Parallel duplicates are justified only for a deliberate independent comparison.
- If the leader is local (Pi or a local model), load mode does not add frontier intelligence. Report the limitation and let the owner decide whether to switch leaders or authorize another worker.
- Never invoke unauthorized cloud providers, paid APIs, or native cloud subagents to get around a worker policy.

## 2. Load a specialist with integrity

1. Call `atlas_load_agent slug=<x>` or `atlas --json agents load <x>`.
2. Read the whole `instructions` field. Do not shorten it with `head`, `jq`, a filter, or a summary.
3. From `skills[]`, open only the skills that apply to the current subtask (`atlas_get_skill skill_id=<id> full=true` or the listed `path`).
4. Load each skill's `references/` files only when a step needs them.
5. Load specialists one or two at a time, as their decisions come up, not all at once in advance. Do not reload a specialist or re-read skills or project context that are already in your context and unchanged.
6. Apply the guidance, and say in your plan or report which specialist and which skills shaped the decision.

Listing, resolving, or loading a specialist whose instructions you never read does not count as using it.

## 3. Write the worker task brief

Each worker job sees only its brief, the specialist's `AGENT.md` (which Atlas adds automatically), and the authorized project. It **cannot** read skill folders, the Atlas root, other projects, or anything outside the project. Native skills are disabled for isolation. Do not remove those restrictions; deliver context through the brief.

Write one complete brief rather than a series of follow-ups. Put longer briefs in a file and pass them with `--task-file` (the hard limit is 200 KB; aim for well under 30 KB).

```text
OBJECTIVE: one outcome, one area of the code
SPECIALIST: <slug>   MODE: read-only | write
CONTEXT: decisions already made; exact files/symbols to read first; interfaces to keep
SKILL GUIDANCE (inlined, relevant sections only): <excerpt from the skill — note that skill
  paths are not readable and skill scripts cannot be run by the worker>
PROJECT EXCERPTS: <authorized excerpts the worker cannot reach, e.g. design-doc sections>
ALLOWED SCOPE: files/directories that may be created or changed; everything else read-only
DELIVERABLES: files and their purpose
ACCEPTANCE CRITERIA: observable, checkable statements
VERIFICATION: the exact command(s) the leader will run afterwards
DEPENDENCIES: tasks that must be finished first
FINISH WITH:
RESULT: done | partial | blocked
FILES: <changed files>
CRITERIA: <each criterion: met / not met / unverified, with evidence>
OPEN ISSUES: <anything the leader must know>
```

## 4. Wait efficiently

- **Interface limits:** the CLI `atlas run` blocks until the job finishes, unless you pass `--background`. Through the MCP gateway in Code Mode (the default installation), each `execute` call has a 60 s wall clock (owner policy `code_mode.timeout_seconds`). A blocking `atlas_run_agent` therefore only suits jobs well under 60 s.
- **Long jobs, preferred:** run `atlas --caller <harness> run <agent> --cwd <project> --task-file <brief> [--write]` from the harness shell, with a command timeout longer than the job's timeout. If the harness moves long commands to the background, rely on its completion notification (Claude Code and Antigravity provide one) instead of checking.
- **Long jobs through MCP** (also the route to use when the harness shell is itself sandboxed, as Codex's workspace-write shell is likely to be, which can block the CLI's job state or nested sandbox): start with `wait=false`, then call `atlas_job` only when there is nothing else to do and only every few minutes. Expect a 2–5 minute job to need one or two checks, not ten.
- Never watch a job by listing processes, tailing logs, or reading Atlas `state/`.
- While a job runs, do only leader work that is genuinely independent of it (for example, reviewing a different area or writing the next brief). Never duplicate the worker's task. If there is nothing independent to do, wait.
- When the job finishes, retrieve the result once: the compact output, plus `atlas_result` paging only if needed.
- Respect the concurrency limit (`pi-local` runs one job at a time). If a run is refused with `concurrency_limit`, wait for the current job; do not retry in a loop.

## 5. Judge results, then retry or escalate

1. A `succeeded` status means the process exited cleanly, not that the task is done.
2. Read the compact result and its `RESULT` block, and page long output with `atlas_result`.
3. Run the verification from the brief yourself.
4. If the result fails, inspect the actual output and find the root cause.
   - If the brief was the problem (missing context, too broad, unclear criteria), improve it and retry locally once.
   - If the gap is reasoning, architecture, or capability, load the specialist into the leader and finish or unblock the work there, recording the evidence for escalating.
   - Ask the owner before involving any other cloud provider.
5. Record the outcome (accepted, accepted after fixes, rewritten, or rejected) in your report and the next checkpoint.

## 6. Keep the leader's context lean

- Long native conversations re-send their whole history on every call. Context, not reasoning, usually dominates quota use.
- Treat roughly a third to half of the harness's real context window (about 150K–200K on 400K–512K windows) as an advisory checkpoint, when the harness exposes a measurement. Adjust for caching and the task in hand. This is a heuristic, not a hard limit.
- If the harness auto-compacts or summarizes, write a checkpoint before that happens. A summary is not a handoff.
- At a new major iteration, milestone, or unrelated objective, prefer a fresh session once the current one is large. Before switching:
  1. Update the handoff.
  2. Record the exact next task and its acceptance criteria.
  3. Then, either start fresh yourself if the harness allows, or give the owner a short resume instruction, such as: "New session: call `atlas_project_context` for <project>, then continue with <next task> against <criteria>."
- Never claim the session rotates automatically.
- Resume from `atlas_project_context`, the relevant project documents, and current workspace evidence. Do not redo onboarding, and do not paste old transcripts.
- Read large files by line range or symbol after a targeted search, not whole and repeatedly.
- Summarize logs with deterministic commands (counts, the last outcome lines, the first error) instead of printing them.
- Do not repeat historical requirements in every brief.
- Keep progress messages short.
- Do not read Atlas internals or re-verify the infrastructure during normal project work.

## 7. Treat handoffs as checkpoints

Update the handoff (small deltas, exact next action) when the project state meaningfully changes, after:
- important decisions
- completed implementation or delegated tasks, with their outcome
- builds that succeed, or that fail in a way that changes the plan
- significant test or runtime outcomes
- critical defects
- changes to the acceptance criteria

Also update it **before** starting a long build, test run, playtest, recording, or worker job, or when interruption looks imminent (context near its limit, quota nearly spent), so nothing is lost.

Checkpoints exist for continuity, not to report activity. Do not write one after routine commands, polling, or steps that leave the next action unchanged, and do not repeat state that hasn't changed. Each update costs a frontier call carrying your whole context. Several per hour is normal during eventful work; one per minute is too many. There is no hard cap.

Use these sections:
- `Completed`
- `In progress / next action`
- `Decisions`
- `Tests and evidence`, citing artifact paths and observed outcomes
- `Unresolved issues and approval gates`

If you hit a `base_version` conflict, re-read the handoff first. Never include secrets or transcripts.

## 8. Accept work only against evidence

- For multi-stage work, keep explicit acceptance criteria in a record the project already uses (a project backlog or checklist file, or the handoff's `Objective` and `Unresolved issues and approval gates` sections).
- Where available, use the project's QA expertise to verify and its production or management expertise to prioritize.
- At each milestone:
  1. Check every criterion against actual evidence.
  2. Record the evidence.
  3. List failed and unchecked criteria.
  4. Choose the next task from them.
- Do not declare completion just because a process exited successfully, a worker reported success, files were generated, unit tests passed while required runtime behaviour is unverified, a report was written, or artifacts were delivered.
- Name or label evidence (for example "victory" or "pass") only **after** checking the observed outcome.
- If you must stop while criteria remain unmet, list them explicitly. Do not imply readiness.

## 9. Record what ran

- Prefer the MCP tools: each harness's launcher passes its `--caller`.
- On the CLI, pass `--caller <harness>` (or set `ATLAS_CALLER`), and `--by <harness>` for handoffs.
- For each delegated run, report: originating harness, specialist, mode, requested and observed provider and model, run or job ID, and the task outcome judged against its criteria.
- State in your report which specialists you loaded.
- Do not fabricate missing telemetry, and do not describe shell processes or background terminals as subagents.
