# Technical debt

What is known to be weak, and why it is still so. Remove an entry when it is done. `python3 dev/check.py --advice` lists large code; what stands here was looked at.

| | Severity | Where | What | Why it stays for now | What to do |
|---|---|---|---|---|---|
| 1 | medium | `resolver.resolve` | 220 lines, 130 paths: provider, model and session policy in one function | Every branch is a rule with tests; the order of refusals is visible to users | Separate "which candidates" from "which one", when a rule is added next |
| 2 | medium | `delivery.collect` | 230 lines, 140 paths | The same: refusals in a tested order | Split by kind of item (skill, reference, tool) |
| 3 | medium | `agents.validate_dir` | 170 lines, 120 paths of independent checks | Long, but flat | A list of checks, one function each |
| 4 | medium | `runner.start` | 280 lines: the checks before a start, in order | The order is the safety property. Two steps that decide by themselves were taken out in 2.6 | Take out a further step only if it needs few values from the others |
| 5 | medium | Tests | Many reach into private names, so tidying breaks tests | Rewriting 100 tests brings no user anything | Use public names when a test is touched |
| 6 | low | `cli.py`, `gateway.py`, `api.py` | Over 1000 lines | Lists of commands, tools and operations; each entry is short | Move the commands of one topic to a file, as `cli_schedule.py` did |
| 7 | low | `workers` | `effort` and `max_output_tokens` act only for Pi; the others ignore them | Existing behaviour; to refuse would break schedules that set them | Report what was ignored in the job's notes |
| 8 | low | `compact.escalation_advice` and `verify_loop.run_loop` | Two places speak about "try again" | One advises a person, one acts | Common words for the reasons |
| 9 | low | Schemas and code | Kinds of steps and parsers stand in a schema and in code | A schema cannot import code | A test that compares them, where it is missing |
| 10 | medium on Linux | `local_models` | Switching to a model on demand asks `lsof` and `memory_pressure`; without them other programs on the server are not seen, and the switch is refused or less careful | Written for macOS; not tried on Linux | Ask `platforms` for both |
| 11 | high for users there | Windows | Workers and checks were seen on GitHub's Windows Server 2025 and on one Windows 11 computer, by automatic tests only; bash, `nul` and pipes do not work in the container (Atlas gives Node files instead); every run copies the project and the tools | Never used at the desktop of an ordinary computer: [decision 0014](../decisions/0014-one-fence.md) | The kit at the desktop of an ordinary computer, a cache of the copied tools |
| 12 | medium | Linux | No filter for system calls; a worker may start any system program; Claude is refused as a worker | Namespaces, mounts and dropped rights hold files and network; a filter needs its own list and tests | A small list of refused calls, given to bubblewrap |
| 13 | low | `runner`, unmarked runs | If the keeper of a cloud worker had to be ended itself, the job counts as clean and only a note says that detached processes were not looked for | Seen in a review, never in a run | Treat "unknown" like "not gone" for writing runs |
| 14 | low | `runner.start` | If the supervisor cannot be started at all, the job stays `starting` as long as its caller lives | Seen in a review; needs a computer that cannot start processes | Close the job where the start fails |
| 15 | low | `owned.same_process` | Says yes when the start time of a process cannot be read (a `ps` that took over 5 seconds on macOS), so a cancel could reach a number that was given away again | Found in a review, never seen | Compare strictly where a process is ended |
| 16 | low | Windows | If the scheduler's process is killed hard, its reservation of the computer ends before its running step does | | The step takes the reservation itself |
