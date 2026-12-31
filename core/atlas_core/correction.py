"""The retry budget: how often one logical task may be attempted, counted once however deeply callers are nested.

The verification loop (`verify_loop.run_loop`) decides whether and why to try again, and asks here for each attempt.
An external action whose completion is uncertain is never tried again."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class RetryBudget:
    """Single shared retry budget. One instance per logical job flow."""

    budget_id: str
    max_attempts: int = 2
    attempts_used: int = 0
    history: list[dict[str, Any]] = field(default_factory=list)
    external_action_uncertain: bool = False

    @property
    def remaining(self) -> int:
        return max(0, self.max_attempts - self.attempts_used)

    @property
    def exhausted(self) -> bool:
        return self.attempts_used >= self.max_attempts

    def consume(self, category: str, *, job_id: str | None = None, note: str = "") -> dict[str, Any]:
        """Consume one attempt; refuses when exhausted or uncertain.

        Raises:
            ValueError: if the budget is exhausted or an external action has
                uncertain completion (replaying it is never allowed here).
        """
        if self.external_action_uncertain:
            raise ValueError("retry budget has an external action with uncertain completion; refusing to retry")
        if self.exhausted:
            raise ValueError(f"retry budget '{self.budget_id}' exhausted ({self.attempts_used}/{self.max_attempts})")
        record: dict[str, Any] = {
            "budget_id": self.budget_id,
            "category": category,
            "job_id": job_id,
            "note": note,
            "attempt_number": self.attempts_used + 1,
        }
        self.attempts_used += 1
        self.history.append(record)
        return record

    def to_dict(self) -> dict[str, Any]:
        return {
            "budget_id": self.budget_id,
            "max_attempts": self.max_attempts,
            "attempts_used": self.attempts_used,
            "history": list(self.history),
            "external_action_uncertain": self.external_action_uncertain,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "RetryBudget":
        return cls(
            budget_id=str(data["budget_id"]),
            max_attempts=int(data.get("max_attempts", 2)),
            attempts_used=int(data.get("attempts_used", 0)),
            history=list(data.get("history", [])),
            external_action_uncertain=bool(data.get("external_action_uncertain", False)),
        )
