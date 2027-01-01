# Scheduling

## What it does

The scheduler runs work on your computer at times you choose, while you are not watching.
You write one small YAML file per schedule, Atlas checks it, you approve it, then it runs unattended.
Every run is recorded with its steps, its output and every state change; you can inspect history and logs.
Work runs only on the harness and model routes you list, only in a registered project, only under the limits you approve.
The scheduler is one process that you start; it never wakes the computer and never runs while the computer is off or logged out.

## Status

You start the scheduler yourself with `atlas scheduler start`. There is one per Atlas home, and
schedules run only while it does. Closing its terminal window does **not** stop it: press Ctrl-C there, or run `atlas scheduler stop`.
Stopping it does not stop work that is already running. This version does not
install a background service: `atlas scheduler install` says so and changes nothing. `atlas scheduler plan` prints a file and the
commands with which you could start it at login yourself, for macOS, Linux and Windows. On GitHub's machines such an entry was registered, run, stopped and removed with launchd, systemd and the Task Scheduler. A login of a person was not part of that.

## Quick start

1. Copy a template: `atlas schedule template` lists them, and `atlas schedule template daily-progress-report > my-report.yaml`
   saves one. Change `id`, `project` (an id from `atlas projects list`), the agent, the task and the model.
2. Check it without saving: `atlas schedule validate my-report.yaml` prints any problems, what needs your approval and the next run times.
3. Save and activate it — a high-risk change; in an interactive terminal Atlas shows the plan and asks you to type
   the first 6 characters of the plan id: `atlas schedule create my-report.yaml --activate`
4. Start the scheduler in the foreground: `atlas scheduler start`.
5. Queue one test run: `atlas schedule run my-report`. It starts when the scheduler is running.
6. See what happened: `atlas schedule history` (newest first), `atlas schedule logs <execution-id>` (one run in detail), `atlas scheduler status`.

## A schedule file explained

One complete example: a read-only local agent every weekday at 18:00.

```yaml
schema_version: 1
id: daily-report                       # short id; also the file name
name: Daily report
trigger:
  type: cron                           # once, interval or cron
  expression: "0 18 * * 1-5"           # minute hour day month weekday
  timezone: Europe/Berlin              # wall-clock time in this zone; UTC if left out
project: my-project                    # id in config/projects.yaml, never a path
work:
  - id: report                         # steps run in order; each needs the earlier ones
    kind: agent
    agent: my-agent                    # an invokable agent in your Atlas home
    task: Summarize today's progress in one short paragraph.
    execution:
      mode: fixed                      # exactly one route
      routes:
        - harness: pi
          provider: pi-local
          model: my-model
```

A schedule never contains a secret, a command line or a raw path; unknown keys are refused. A step that names
earlier steps in `needs` receives their text output (shortened, marked as data). A command step names
a registered command and its parameters, never a command line:

```yaml
work:
  - id: quota
    kind: command
    command: quota-report              # an id from config/commands.yaml
```

## When it runs

- Three trigger types: `once` (a date and a time), `interval` (every N seconds, at least 60) and `cron` (five
  fields: minute hour day month weekday). All times are local wall-clock times in the trigger's `timezone`; the
  default is UTC, whatever zone the computer uses. The web page offers your own zone first. `expires_at` stops a schedule after a date.
- The scheduler compares wall-clock time every few seconds. If the computer slept or the scheduler was stopped, missed
  times follow the `missed` policy: the default `coalesce` runs only the most recent missed time and only if it is
  at most 12 hours old (`catchup_window_seconds`); `skip` drops them; `run_all` runs up to `max_catchup_runs`
  (default 3) recent missed times inside the window. A time less than two minutes late still runs as on time.
- `overlap` decides what happens when an earlier run of the same schedule has not finished. The default `skip`
  skips the new time; `queue_one` lets one run wait; `cancel_previous` cancels the running one and needs
  `retry.idempotent: true`; `allow` runs several at once and needs a schedule without writing, command or approval steps.

## Which harness and model

- Every agent step lists `routes`: harness, provider and model. Atlas may choose among them as the mode below says, and never uses a route that is not listed. Listing several is how you allow an alternative; activating the schedule approves it.
- Validation checks each route against `config/providers.yaml`: the provider must be known and authorized for
  delegated runs, the harness must match, the model must be registered, inside the provider's allowlist and not marked unavailable.
- Four modes: `fixed` (exactly one route), `ordered` (try the routes in the order you list them), `local_first`
  (ordered, but local routes must come before cloud routes) and `quota_aware` (ordered, but every cloud route must state a quota limit).
- Atlas checks which model answered. For a local model, the step fails unless exactly the one you asked for is reported. For a cloud tool, Atlas can check only if the tool names its model, and it compares the names loosely. A step that failed this way is never retried.
- Cloud providers are refused in schedules until you list them in `config/scheduler.yaml` (`unattended_cloud: [codex]`). Being authorized for
  delegated runs is not enough: Codex's own sandbox, for example, lets it read every file of yours.
- A route with `requires_approval: true` waits for your approval every time it is used (see Approvals).
- A route with a `quota` block states `min_remaining` per quota pool. `atlas quota refresh` lists your pools, such as `session` and `weekly`.
  Below your limit the route is skipped and the next route is tried. If the reading is unknown, the run waits; `on_unknown` can be `next_route` or `fail` instead.
- If no route can run, the run waits (the default) or fails (`on_unavailable: fail`). It fails at once if waiting cannot help, for example
  because the provider is not authorized. It never picks a provider you did not list.

## Results and what each state means

| State | Meaning |
|---|---|
| queued | waiting for room or for a condition |
| running | a step is running |
| verifying | a verification step is running |
| waiting_resources | the computer is too busy or held |
| waiting_quota | quota is low or unknown |
| waiting_approval | waiting for your approval |
| succeeded | every step finished and every check passed |
| completed_unverified | the work finished, but nothing checked the result |
| failed | a step failed |
| timed_out | a time limit was reached |
| cancelled | you or a newer run stopped it |
| interrupted | a process died; what it did is unknown |
| skipped | the due time was skipped, or a step it needed did not succeed |

**`completed_unverified` is not success.** An agent finished and no check looked at the result: the step set no
`success` check. (A command step succeeds when the command does.) Add one (`artifact`, `result_json_schema` or `verify_profile`) or use kind `agent_verified` to get a real `succeeded`.

## Retries and crashes

- A step is repeated only if you said repeating it is harmless: `retry.idempotent: true`, for the whole schedule or
  for one step. Read-only agent steps that use only local models may repeat without it. `max_attempts` is 1 to 5 (default 1); the
  delay starts at `backoff_seconds` (default 60), doubles and is capped at 6 hours.
- Never retried: permission and authorization problems, a wrong model, changed configuration, an unknown project,
  agent or command, approval required, an invalid definition, cancellation, a failed setup check.
- If a step never started (a provider is down, the machine is busy), the run waits and tries again later; that is not a retry and does not use up attempts.
- Each run is carried by a small host process that may die; a new host takes over and continues. Work that may
  already have happened is repeated only when repeating it is harmless. A run that dies repeatedly (five takeovers)
  ends as `interrupted`; a run whose host cannot start three times fails.

## Time limits

| What | Setting | Default |
|---|---|---|
| the whole run | `max_runtime_seconds` in the schedule | 1 hour |
| one step | `timeout_seconds` of the step | 30 minutes |
| a registered command | `timeout_seconds` of the command | 10 minutes |
| an agent step | also the agent's own `timeout_seconds` and your policy | the smallest counts |

A run that reaches a limit ends as `timed_out`.

## Waiting for the computer

- Four resource classes: `light` (the default), `local_llm` (any work on a local model), `build` and `gpu_exclusive`.
- Before a run starts, Atlas reads the machine: free disk (default at least 20 GB), free memory, load per core and,
  for `gpu_exclusive`, GPU use (default limit 30%; an unreadable value means not idle). `build` and `gpu_exclusive`
  also need the machine idle (default 600 seconds). All but `light` need conditions steady for 10 seconds; limits live in `config/scheduler.yaml`.
- A run that cannot start waits in `waiting_resources`. The first wait sets one deadline, `max_wait_seconds` later (default
  6 hours), and work done after that wait counts too. A run that must wait past the deadline ends as `skipped`, even if earlier steps already changed files. At most `max_running` runs go at once (default 2).
- For benchmarks, hold a class (any but `light`) yourself so Atlas keeps away: `atlas scheduler hold build --reason "benchmark run"
  --hours 2`; later `atlas scheduler release build`. Heavy verification (Unity, Gradle) takes the shared `build`
  resource automatically; holds from other Atlas homes also block, and an unreadable hold blocks (fail closed).

## Commands you register yourself

You register commands in `config/commands.yaml`; only you edit it. A schedule names a command id and its parameters,
never a command line. Each entry needs a description, an `argv` list (never a shell) and a `sandbox` name from
`sandbox/verification_profiles.yaml` (for example `generic`).

```yaml
schema_version: 1
commands:
  file-digest:
    description: Print the SHA-256 of one file of the project
    argv: [shasum, -a, "256", "{file}"]
    sandbox: generic
    params:
      file: {type: string, required: true}
```

`{param}` and `{output}` (the attempt's own output folder) are replaced; every value stays inside the one argument
it was written in. Parameters are checked against the entry: type (string, integer, boolean), pattern, minimum, maximum, default, required.

- The entry is hashed into the schedule's approval. Change the command and the schedule becomes inactive ("command
  ... was changed after it was approved") until you approve it again; at run time a changed command fails with
  `configuration_changed`. Shipped commands cannot be reused or shadowed; your own entries may not use `builtin`.

- More access than the sandbox gives is named under `extend:` and shown to you before you approve: `toolchains` (folders
  to read and run from, for example a Python environment outside the project, then started by its full path), `read`,
  `executables`, `project_writes`, `network`, `loopback_ports` and `gpu: true` (Metal without a window). OpenGL and everything else that
  needs the window server stays closed, because it could move your mouse and type into other apps.
- An integration can bring its own file in `config/commands.d/`, in the same format. Adding or removing it leaves
  `commands.yaml` alone. A file with a mistake, a link, or a file that reuses an existing id is ignored as a whole; an id
  that two files claim belongs to neither. `atlas scheduler doctor` says so, and other files keep working.

## Work on request

With trigger `manual` a schedule has no time: it runs when asked. You approve once what may run, in which project and
within which limits; a request only fills in the inputs you declared.

```yaml
schema_version: 1
id: file-report
name: Digest of one file
trigger: {type: manual}
project: demo
inputs:
  file: {type: string, description: file in the project, pattern: "[a-z]+[.]txt", required: true}
requests: {max_waiting: 3, max_per_hour: 20}      # default 5 and 60
work:
  - {id: digest, kind: command, command: file-digest, params: {file: {input: file}}}
outputs:
  - {step: digest, file: stdout.txt, type: text/plain}
```

```sh
echo '{"file": "notes.txt"}' | atlas schedule run file-report --inputs - --reference request-17
```

- **Inputs** go only into parameters of registered commands. They are checked against the schedule and again against the
  command. They are stored and shown as they are, so anything that looks like a secret is refused. An agent step cannot
  use an input directly; it gets the output of the steps in its `needs`, as quoted data.
- **A reference** is your own id. Asking again with it returns the same run instead of starting another. This holds while
  the run is in the history (`history_days`).
- **Limits**: more requests than allowed are refused with `too_many_waiting` or `rate_limited`. Requests of one schedule run one after another.
- **Outputs** are files the step must leave in `{output}`; without them the run fails. `atlas schedule logs <run> --artifact <name> --save <file>` copies one, also if it is a video or an image. See [files](#files-a-run-produces).
- **Inputs that only the program can judge**, such as a chapter that does not exist: exit with code 65 and one plain
  sentence on standard error. The run fails with the category `input_refused` and that sentence as its reason. It is
  not tried again, and it does not count as a failure of the schedule, so a requester's mistakes never pause it.
- In the Atlas GUI, such a schedule shows a form with its inputs. You write or change the definition itself as text.
- An `approval` step makes each request wait for you. Pausing, failing several times in a row, and `expires_at` stop new requests.
- Atlas does not know who asks: everything that runs as you may ask. A program that serves other people must decide who may ask for what.

### Files a run produces

- **Any format.** Atlas copies bytes and never converts, opens or checks them. `type` is what you say it is, for whoever
  shows or delivers the file; Atlas checks only that it is written like a media type (`video/mp4`, `image/png`, `application/pdf`, `text/markdown`).
- **Size**: listings give the exact size of a file in `bytes`. Limits here and in settings that end in `_mb` count 1,048,576 bytes per MB. The limits are 512 MB for `--save`; the sandbox stops a program that writes a larger file than its `file_mb` (1024 MB in most). A chat service may take much less.
- **Count and names**: up to 50 files of each attempt are recorded, promised ones first. Names have up to 120 letters, digits, spaces, dots, dashes and underscores.
- **Text** is shown with secrets masked, and `--save` refuses text that looks like it holds one. Other files are copied as they are, so a secret inside a video or an archive is not found.
- **Time**: files are kept `output_days`. Copy what you want to keep.
- One command step cannot read the files of another. Do work that shares large files in one command. An agent step gets the text files of the steps in its `needs`.

## Approvals

- Saving and activating a schedule is a high-risk change; the plan lists what you must know: when it runs unattended,
  which cloud subscription a step may use, what each command does and any extra access it gets, and your statement
  that repeating the work is harmless.
- In an interactive terminal, `atlas schedule create <file> --activate` shows the plan and asks you to type the first
  6 characters of the plan id. Outside a terminal it refuses; run `atlas changes apply <id>` yourself in a terminal,
  or use the Atlas GUI. Saving a new schedule without activating
  it is low-risk: y/N. Replacing, switching off by saving, or deleting an existing one needs the same approval as activating.
- A run that needs approval (a route with `requires_approval`, or an `approval` step) waits in `waiting_approval`:
  `atlas schedule approvals` lists what waits, `atlas schedule approvals approve <execution-id>` stages your approval
  (typed in a terminal), and `atlas schedule approvals reject <execution-id>` cancels the run.
- A grant works once, for exactly that run, step and route, and expires with the run's wait deadline.

## Notifications

- By default Atlas records `failed`, `timed_out`, `interrupted`, `waiting_approval` and `skipped`; `paused` (after
  repeated failures) and `deactivated` (definition changed) are always recorded. `notify.events` in a schedule
  **replaces** that default list, so name every event you want, for example `[failed, timed_out, interrupted, waiting_approval, skipped, succeeded]`.
  `completed_unverified` and `waiting_quota` can be listed too.
- Every wanted event goes to the inbox, which you read with `atlas schedule inbox` or in the Atlas GUI. Add `channels: [macos]` to the schedule and
  `notify.macos: true` in `config/scheduler.yaml` for macOS notifications. At most one inbox message per schedule and event per hour.

## Files and how long they are kept

- `~/.atlas/schedules/<id>.yaml` — the definition (plain text; anything that looks like a secret is refused)
- `~/.atlas/state/schedules/<id>.json` — the activation record
- `~/.atlas/config/commands.yaml` and `config/scheduler.yaml` — your commands and settings
- `~/.atlas/state/scheduler/scheduler.db` — history: executions, attempts, output records, notifications; kept `history_days` (default 90)
- `~/.atlas/state/scheduler/runs/<execution>/<attempt>/out` — the output files of each attempt; kept `output_days` (default 30)
- `~/.atlas/state/scheduler/hosts.log`, `daemon.lock`, `daemon.json` and `grants/` — scheduler runtime
- Once a day, old output is removed first and then old history. Approval records are kept.

## Security rules

- Schedules never contain secrets, command lines or raw paths — only ids and routes you listed. Commands run in a
  sandbox of this system that denies by default, never through a shell.
- A provider must be authorized for delegated runs; a cloud provider without a sandbox is refused unless your policy allows unsandboxed cloud runs.
- A writing step needs a project with access `write` and an agent with `workspace_write` permission; otherwise the agent runs read-only.
- The model that answered is checked against the model you asked for, as far as the tool reports it; a mismatch fails the step. Error text is masked before it is stored or shown.
- The scheduler runs as you, one instance per Atlas home; its database and folders are private to you.

## What it does not do

- It does not run while the computer is off or logged out, and it never wakes the computer.
- It does not merge, push or deploy anything; a step runs an agent or a registered command in your project.
- It does not resume sessions; a schedule with `session.policy: resume` is refused at validation.
- It does not take approvals from a phone; approvals happen in an interactive terminal or the Atlas GUI.
- It never uses a provider, model or command that you did not list or register.

## Troubleshooting

`atlas scheduler doctor` checks the daemon, the database, every definition, the local model servers and OpenUsage; each check prints one plain sentence.

1. **Nothing runs.** `atlas scheduler status` says not running. Start it: `atlas scheduler start`.
2. **A schedule is inactive.** `atlas schedule list` shows why: the file changed after it was approved, a command changed, or it was never activated. Fix the file, then `atlas schedule enable <id>`.
3. **Runs sit in waiting_resources.** The Mac is too busy or held; `atlas scheduler status` and `atlas resources status` show what blocks. After `max_wait_seconds` the run is skipped.
4. **A run waits in waiting_quota.** `atlas quota refresh` reads OpenUsage now. Without OpenUsage, quota counts as unknown and the route waits.
5. **A schedule paused by itself.** It failed three times in a row (the default). Find the cause with `atlas schedule logs <execution-id>`, fix it, then `atlas schedule resume <id>`.
