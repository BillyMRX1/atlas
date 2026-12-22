# Programs around Atlas

A chat bot, a dashboard or your own service can use Atlas without being part of it. It is a separate program that calls
`atlas --json …`. It never imports Atlas's Python modules, opens its database or reads its `state` folder: those may change at any time.

**It has your rights.** A companion program runs as you, so Atlas cannot protect itself from it. Atlas does keep its rules for
everything asked through the front door: only projects, agents, providers and commands you allowed, sandboxed, and nothing
that needs your approval without it. A program that serves other people must itself check who they are and what they may ask.

## The interface (number 1)

| Need | Call |
|---|---|
| Is this Atlas suitable? | `version` → `interface` |
| Start approved work of a project | `schedule run <id> --inputs - --reference <yours>` → `execution` |
| What can be asked, with which inputs and outputs | `schedule list`, `schedule show <id>` |
| Notice progress and results | `schedule events --after <next>` |
| May this provider do delegated work? | `resolve --agent <agent> --provider <p> --model <m> --cwd <project>` → `delegation` |
| One run: steps, errors, files | `schedule logs <execution>` |
| Get a file | `schedule logs <execution> --artifact <name>`, with `--save <file>` for any type |
| Stop a run | `schedule cancel <execution>` |
| Ask an agent, without waiting | `run <agent> --task-file <file> --cwd <project> --provider <p> --model <m> --background --reference <yours>` → `job_id` |
| Follow, stop, read it | `jobs <job_id>` or `jobs --reference <yours>`, `cancel <job_id>`, `result <handle>` |

- **Answers** are JSON on standard output with exit code 0. Errors are JSON with `error` and `code` on standard error with exit code 2. Decide by `code`, not by the text.
- **Compatibility**: ignore fields you do not know. New fields and commands can appear at any time; the number rises only
  when something here is removed or changes its meaning. Stop with a clear message if the number is not one you know.
- **After a crash** use the same reference again. For runs you get the run that already exists. For jobs a second start is refused with `duplicate_ref`; `jobs --reference` finds the first one.
- **Events** arrive at least once if you store `next` after you have acted. `position_unknown` means the history was replaced: start from `--after -1` and look at current runs. Old events disappear with their runs.
- **Text from strangers** in a task: use `--no-tools`, so the worker can only answer, and `--discard-trace`, so only the answer is kept.
- **Images**: put one into the job's folder as `image.png` or `image.jpg`. The job says `visual_image_read: true` only if a Pi worker really opened it.
- **Environment**: start `atlas` with a short, fixed `PATH` that has your worker programs. Do not pass on the environment of a larger host program.

## Where its things belong

Keep the program, its settings, its history and its keys in its own folders, not in the Atlas home or program folder. Then either side can be
updated or removed alone. What belongs in the Atlas home is only what you approve there: a file in `config/commands.d/` and the schedules that use it.

To remove one: stop the program, `atlas schedule delete <id>` for its schedules, delete its file in `commands.d`.
