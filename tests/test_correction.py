"""The retry budget.

Pure in-memory tests against atlas_core.correction; no network, no personal
paths, no shipped-file mutation.
"""
import pytest

from atlas_core.correction import RetryBudget


# ---------------------------------------------------------------------------
# RetryBudget
# ---------------------------------------------------------------------------

def test_retry_budget_remaining_and_exhausted():
    budget = RetryBudget(budget_id="b1", max_attempts=2)
    assert budget.remaining == 2
    assert budget.exhausted is False

    budget.consume("test_failure")
    assert budget.remaining == 1
    assert budget.exhausted is False

    budget.consume("compilation_failure")
    assert budget.remaining == 0
    assert budget.exhausted is True


def test_retry_budget_consume_updates_history():
    budget = RetryBudget(budget_id="b1", max_attempts=3)
    record = budget.consume("test_failure", job_id="job-1", note="fix tests")
    assert budget.attempts_used == 1
    assert record == {
        "budget_id": "b1",
        "category": "test_failure",
        "job_id": "job-1",
        "note": "fix tests",
        "attempt_number": 1,
    }
    assert budget.history == [record]


def test_retry_budget_consume_raises_when_exhausted():
    budget = RetryBudget(budget_id="b1", max_attempts=1)
    budget.consume("test_failure")
    with pytest.raises(ValueError, match="exhausted"):
        budget.consume("test_failure")
    assert budget.attempts_used == 1  # no extra consumption
    assert len(budget.history) == 1


def test_retry_budget_consume_refuses_uncertain_external_action():
    budget = RetryBudget(budget_id="b1", max_attempts=5)
    budget.external_action_uncertain = True
    with pytest.raises(ValueError, match="uncertain"):
        budget.consume("test_failure")
    assert budget.attempts_used == 0
    assert budget.history == []


def test_retry_budget_round_trip():
    budget = RetryBudget(budget_id="b1", max_attempts=3)
    budget.consume("test_failure", job_id="job-1", note="n")
    budget.external_action_uncertain = True
    restored = RetryBudget.from_dict(budget.to_dict())
    assert restored.budget_id == budget.budget_id
    assert restored.max_attempts == budget.max_attempts
    assert restored.attempts_used == budget.attempts_used
    assert restored.history == budget.history
    assert restored.external_action_uncertain is True
    # restored budget is still usable
    restored.external_action_uncertain = False
    restored.consume("compilation_failure")
    assert restored.attempts_used == 2


def test_retry_budget_from_dict_defaults():
    restored = RetryBudget.from_dict({"budget_id": "b1"})
    assert restored.max_attempts == 2
    assert restored.attempts_used == 0
    assert restored.history == []
    assert restored.external_action_uncertain is False
