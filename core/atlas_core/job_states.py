"""How a worker job can stand, in one place.

Three records use their own words for the same facts, and files on disk already hold them, so the words stay different:
the job record (`runner`), the scheduler's execution (`sched.store`) and the contribution ledger. Only this module may
translate between them. A new state is added here first; `tests/test_job_states.py` then names what else must know it.
"""
from __future__ import annotations

from typing import Any

ACTIVE = ("starting", "running")
SUCCEEDED = "succeeded"
FAILED = ("failed", "timeout", "cancelled", "lost")     # over, without a success; "lost": nobody saw how it ended
ENDED = (SUCCEEDED, *FAILED)
STEP_DONE = ("succeeded", "completed_unverified")     # a scheduled step that later steps may build on
_ALIASES = {"timed_out": "timeout", "timedout": "timeout", "canceled": "cancelled"}      # older records and hand-written ones


def canonical(value: Any) -> str:
    """A state in the words of the job record; anything unknown comes back in lower case."""
    s = value.strip().lower() if isinstance(value, str) else ""
    return _ALIASES.get(s, s)


def failed(value: Any) -> bool:
    return canonical(value) in FAILED


def schedule_outcome(value: Any) -> str:
    """The outcome of a scheduled step whose worker ended without success. A worker that was stopped from outside did not fail."""
    return {"timeout": "timed_out", "lost": "interrupted", "cancelled": "interrupted"}.get(canonical(value), "failed")


_LEDGER = {"succeeded": "succeeded", "failed": "failed", "error": "error", "cancelled": "cancelled", "timeout": "timed_out",
           "blocked": "blocked", "refused": "blocked", "deferred": "deferred", "interrupted": "interrupted"}


def ledger_status(value: Any) -> str:
    """The ledger's word. What is not a known outcome, `lost` included, is `unknown`: it is counted, never as a success."""
    return _LEDGER.get(canonical(value), "unknown")
