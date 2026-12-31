# Giving a task to an AI worker

A small model does well what is small, complete and checkable. Most rejected work failed for lack of one of these three, not for lack of skill. **CONTRACT and EDGE CASES decide**; the other fields save reading. Use this for any worker, and most strictly for a local model.

```text
TASK        One sentence. One result.
WHY         What is wrong now, or who needs it. One or two sentences.
FILES       Where to start. "Read every file before you change it."
USE         Existing functions to call, with their signatures. "Do not write your own."
CONTRACT    Exact names, inputs, outputs, errors. One worked example with real values.
EDGE CASES  Each that will be checked, with the expected answer.
DO NOT      What must stay as it is.
CHECK       The exact command, and what it must print. A worker that Atlas starts through Pi cannot run it: run it yourself.
ANSWER      What to report: files changed, the last output of CHECK, what is uncertain.
```

- **Say every condition that you will judge by.** If the reviewer knows a rule that the task does not state, the task is wrong, not the work.
- **Paste, do not point,** when a worker cannot open files. A signature it has to guess, it will guess.
- **One file, one idea, about 100 lines.** Cut larger work at places where a check can stand.
- **The check comes from you,** not from the worker. Its own statement that it works counts for nothing.
- **Correct once with the output of the failed check,** nothing more general. After a second failure change the task, or do it yourself.
- **Another model, or none, reviews.** Never the one that wrote it.

## What was measured

Eight changes to Atlas, each given twice to a fresh session of a local 35B model in three ways, judged by the same hidden tests (December 2026):

| Assignment | Right at the first answer | Right after one correction |
|---|---|---|
| Only the wish, in one or two sentences | 4 of 16 | 14 of 16 |
| Every condition written down, no file named | 16 of 16 | 15 of 16 |
| The same, with files, functions, edge cases and prohibitions | 12 of 16 | 16 of 16 |

Conditions made the difference. Naming the files saved reading but not mistakes: the worker then quoted lines from memory, and two of the four failures were edits that did not fit the file. One correction with the output of the failed test repaired most of the rest, and once broke what was right.

Record why work was refused: `model`, `task unclear`, `context missing`, `check missing`, `environment`. Only the first says something about the model.
