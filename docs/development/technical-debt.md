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
| 10 | low | `local_models` | Switching to a model on demand asks `lsof` and `memory_pressure`, which only macOS has; without `lsof` other programs on the server are not seen | It starts for workers only, and they run only on macOS | Ask `platforms`, together with workers on Linux |
| 11 | high for users there | Linux, Windows | No workers | No equal sandbox: [decision 0007](../decisions/0007-fail-closed-workers.md) | Needs a design and real machines |
