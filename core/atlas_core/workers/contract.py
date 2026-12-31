"""What the execution engine (`runner`) asks of a harness, and what it hands over. An adapter translates; it decides nothing.

Whether a run may start, with which rights, for how long and with which model is settled before an adapter is called. The
engine starts the process, watches it, ends it, masks its output and judges the result. An adapter must raise (`errors.fail`)
rather than start its program with less protection than `Run` describes, and must never run the user's task itself.
"""
from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..paths import AtlasPaths

EFFORTS = frozenset({"none", "minimal", "low", "25", "50"})         # a caller may only lower the configured effort


@dataclass(frozen=True)
class Run:
    """One authorized run."""
    program: str
    model: str | None                       # None: the harness's own default
    task: str
    instructions: str                       # the agent's; may be empty
    write: bool
    filesystem: str                         # none | read_only | workspace_write: `none` means no file tools at all
    cwd: Path
    job_dir: Path                           # private to this job; its `work` and `tmp` folders exist
    paths: AtlasPaths
    provider: Mapping[str, Any]             # the provider's settings, with the endpoint that this run uses
    env: Mapping[str, str]                  # for questions to the program before the start
    demands: frozenset[str] = frozenset()   # limits that the agent requires
    prepared: tuple[str, ...] = ()          # what `Adapter.prepare` answered
    context_dir: Path | None = None
    mark: str | None = None                 # confined harnesses: names this run's processes to the kernel
    closed_inside: Mapping[str, Any] = field(default_factory=dict)      # confined harnesses: folders in the project with stricter rules
    no_tools: bool = False
    max_output_tokens: int | None = None
    effort: str | None = None

    def prompt(self) -> str:
        """The agent's instructions in front of the task, for a harness that cannot take them apart from it."""
        return f"{self.instructions}\n\n---\n\n{self.task}" if self.instructions else self.task


@dataclass(frozen=True)
class Launch:
    argv: list[str]                         # without the prompt
    prompt: str
    stdin: bool                             # True: the prompt arrives on standard input; False: as the last argument
    env: dict[str, str] = field(default_factory=dict)
    stage: Path | None = None               # the list of a staged copy, whose changes the engine brings into the project when the worker has ended
    cwd: Path | None = None                 # where the launcher starts, when that is not the project


class Adapter:
    omits_model = ""                        # why its answer may not name the model that ran

    def refusal(self, program: str) -> str | None:
        """Why this installed program may not be a worker (its version, for example). Asked for listings: quick, and it changes nothing."""
        return None

    def prepare(self, program: str, cwd: Path, env: Mapping[str, str]) -> tuple[str, ...]:
        """Questions to the program before a place in the queue is taken. Raises if it cannot be isolated."""
        return ()

    def launch(self, run: Run) -> Launch:
        raise NotImplementedError

    def parse(self, stdout: str, *, context_dir: Path | None = None, cwd: Path | None = None) -> dict:
        """text, observed_model, model_verification, error, parsed; and if the harness tells: ended, stop, empty, image_reads, context_reads."""
        raise NotImplementedError

    def unfinished(self, parsed: dict, still_open: bool) -> str | None:
        """Why this may not be the final answer, else None."""
        return "a leftover process still held the output open, so the end of the answer is not certain" if still_open else None


def answer(text: str | None, model: str | None, source: str, error: str | None, parsed: bool = True, **more: Any) -> dict:
    return {"text": text, "observed_model": model, "model_verification": source if model else None, "error": error, "parsed": parsed, **more}


def json_lines(stdout: str) -> Iterator[dict]:
    for line in stdout.split("\n"):          # not splitlines(): a JSON text may contain other line separators
        line = line.strip()
        if line.startswith("{"):
            try:
                yield json.loads(line)
            except ValueError:
                continue


def last_json(stdout: str, kind: str | None = None) -> dict | None:
    """The whole output as one JSON object, or else its last line that is one (of this type)."""
    try:
        found = json.loads(stdout.strip())
    except ValueError:
        found = next((e for e in reversed(list(json_lines(stdout))) if kind is None or e.get("type") == kind), None)
    return found if isinstance(found, dict) else None
