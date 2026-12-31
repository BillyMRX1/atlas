"""Tests for the deterministic, advisory-only delegation planner (atlas_core.delegation).

Pure unit tests: no filesystem, network, or model access.
"""
import pytest

from atlas_core.delegation import (
    OBSERVABILITY_LIMIT,
    POLICY_NOTE,
    DelegationError,
    recommend,
    validate_plan,
    validate_task,
)


def _task(**overrides):
    """A minimal valid task dict, with any field overridable."""
    task = {
        "task_id": "t-1",
        "objective": "Do something useful",
        "deliverable": "A file",
        "acceptance_criteria": ["Tests pass"],
        "estimated_effort": 2,
        "local_eligibility": "eligible",
        "risk": "low",
        "execution_preference": "lead_decides",
    }
    task.update(overrides)
    return task


def _plan(tasks, **plan_overrides):
    plan = {"tasks": tasks}
    plan.update(plan_overrides)
    return plan


# --------------------------------------------------------------------------- #
# validate_task
# --------------------------------------------------------------------------- #

class TestValidateTask:
    def test_valid_full_task(self):
        task = validate_task(_task(
            dependencies=["a", "b"],
            relevant_files=["src/a.py"],
            allowed_write_scope=["src/"],
            suitable_agent="writer",
            required_skills=["python"],
            verification_method=["pytest"],
            takeover_reason="because",
            assigned_to="worker",
            retry_count=1,
        ))
        assert task["task_id"] == "t-1"
        assert task["dependencies"] == ["a", "b"]
        assert task["assigned_to"] == "worker"
        assert task["retry_count"] == 1
        assert task["suitable_agent"] == "writer"
        assert task["takeover_reason"] == "because"

    def test_defaults_for_optional_fields(self):
        task = validate_task(_task())
        assert task["assigned_to"] == "unassigned"
        assert task["retry_count"] == 0
        assert task["suitable_agent"] is None
        assert task["takeover_reason"] is None
        assert task["dependencies"] == []

    def test_non_dict_task_rejected(self):
        with pytest.raises(DelegationError):
            validate_task("not a dict")

    @pytest.mark.parametrize("task_id", ["", "  ", " lead", "-t", "_t", "a" * 81])
    def test_invalid_task_id(self, task_id):
        with pytest.raises(DelegationError):
            validate_task(_task(task_id=task_id))

    def test_valid_task_id_shapes(self):
        for tid in ("t1", "Task.2", "a:b-c_d.9" + "x" * 60):
            assert validate_task(_task(task_id=tid))["task_id"] == tid

    @pytest.mark.parametrize("field", [
        "task_id", "objective", "deliverable", "acceptance_criteria",
        "estimated_effort", "local_eligibility", "risk", "execution_preference",
    ])
    def test_missing_required_field(self, field):
        raw = _task()
        del raw[field]
        with pytest.raises(DelegationError):
            validate_task(raw)

    def test_empty_acceptance_criteria(self):
        with pytest.raises(DelegationError):
            validate_task(_task(acceptance_criteria=[]))

    def test_non_list_acceptance_criteria(self):
        with pytest.raises(DelegationError):
            validate_task(_task(acceptance_criteria="tests pass"))

    @pytest.mark.parametrize("effort", [True, False, 0, -1, -0.5, "2"])
    def test_invalid_estimated_effort(self, effort):
        with pytest.raises(DelegationError):
            validate_task(_task(estimated_effort=effort))

    @pytest.mark.parametrize("field,value", [
        ("local_eligibility", "maybe"),
        ("risk", "critical"),
        ("execution_preference", "whatever"),
    ])
    def test_invalid_choice_fields(self, field, value):
        with pytest.raises(DelegationError):
            validate_task(_task(**{field: value}))

    def test_relevant_files_rejects_nul(self):
        with pytest.raises(DelegationError):
            validate_task(_task(relevant_files=["ok.py", "bad\x00name.py"]))

    def test_relevant_files_rejects_empty_entry(self):
        with pytest.raises(DelegationError):
            validate_task(_task(relevant_files=["  "]))

    def test_relevant_files_must_be_list(self):
        with pytest.raises(DelegationError):
            validate_task(_task(relevant_files="src/a.py"))

    def test_relevant_files_defaults_empty(self):
        assert validate_task(_task())["relevant_files"] == []

    @pytest.mark.parametrize("retry", [True, -1, "2", 1.5])
    def test_invalid_retry_count(self, retry):
        with pytest.raises(DelegationError):
            validate_task(_task(retry_count=retry))


# --------------------------------------------------------------------------- #
# validate_plan
# --------------------------------------------------------------------------- #

class TestValidatePlan:
    def test_dag_effort_aggregates_and_weights(self):
        plan = _plan([
            _task(task_id="a", estimated_effort=1, local_eligibility="eligible"),
            _task(task_id="b", estimated_effort=2.5, local_eligibility="conditional",
                  dependencies=["a"]),
            _task(task_id="c", estimated_effort=4, local_eligibility="lead_only"),
            _task(task_id="d", estimated_effort=0.5, local_eligibility="eligible",
                  dependencies=["b", "c"]),
        ], project="proj", revision="r1")
        validated = validate_plan(plan)
        assert validated["frozen_total_effort"] == pytest.approx(8.0)
        assert validated["eligible_effort"] == pytest.approx(1.5)
        assert validated["conditional_effort"] == pytest.approx(2.5)
        assert validated["lead_only_effort"] == pytest.approx(4.0)
        assert validated["weights_by_task"] == {
            "a": 1, "b": 2.5, "c": 4, "d": 0.5,
        }
        assert validated["project"] == "proj"
        assert validated["revision"] == "r1"
        assert validated["policy_mode"] == "lead_decides"

    def test_default_policy_mode_and_project(self):
        validated = validate_plan(_plan([_task()]))
        assert validated["policy_mode"] == "lead_decides"
        assert validated["project"] is None
        assert validated["revision"] is None

    def test_duplicate_task_id_rejected(self):
        with pytest.raises(DelegationError):
            validate_plan(_plan([_task(task_id="dup"), _task(task_id="dup")]))

    def test_unknown_dependency_rejected(self):
        with pytest.raises(DelegationError):
            validate_plan(_plan([_task(task_id="a", dependencies=["ghost"])]))

    def test_two_node_cycle_rejected(self):
        with pytest.raises(DelegationError) as exc:
            validate_plan(_plan([
                _task(task_id="a", dependencies=["b"]),
                _task(task_id="b", dependencies=["a"]),
            ]))
        assert exc.value.code == "cycle"

    def test_three_node_cycle_rejected(self):
        with pytest.raises(DelegationError) as exc:
            validate_plan(_plan([
                _task(task_id="a", dependencies=["c"]),
                _task(task_id="b", dependencies=["a"]),
                _task(task_id="c", dependencies=["b"]),
            ]))
        assert exc.value.code == "cycle"

    def test_self_cycle_rejected(self):
        with pytest.raises(DelegationError) as exc:
            validate_plan(_plan([_task(task_id="a", dependencies=["a"])]))
        assert exc.value.code == "cycle"

    def test_empty_tasks_rejected(self):
        with pytest.raises(DelegationError):
            validate_plan({"tasks": []})

    @pytest.mark.parametrize("policy_mode", ["lead_decides", "local_preferred", "local_only", "explicit_provider"])
    def test_valid_policy_modes(self, policy_mode):
        assert validate_plan(_plan([_task()], policy_mode=policy_mode))["policy_mode"] == policy_mode

    def test_invalid_policy_mode_rejected(self):
        with pytest.raises(DelegationError):
            validate_plan(_plan([_task()], policy_mode="nope"))


# --------------------------------------------------------------------------- #
# recommend
# --------------------------------------------------------------------------- #

class TestRecommendEnvelope:
    def test_envelope_always_advisory(self):
        out = recommend(_plan([_task()]))
        assert out["kind"] == "advisory_plan"
        assert out["enforced"] is False
        assert out["observability_limit"] == OBSERVABILITY_LIMIT
        assert out["policy_note"] == POLICY_NOTE
        assert out["policy_mode"] == "lead_decides"
        assert out["recommendations"] == []

    def test_summary_counts(self):
        plan = _plan([
            _task(task_id="a", retry_count=2),                       # warn
            _task(task_id="b", assigned_to="lead"),                   # warn (takeover)
            _task(task_id="c"),                                       # silent, ready=False
        ])
        out = recommend(plan)
        s = out["summary"]
        assert s["task_count"] == 3
        assert s["recommendation_count"] == 2
        assert s["warn_count"] == 2
        assert s["eligible_share"] == pytest.approx(1.0)


class TestRecommendations:
    @staticmethod
    def _codes(out):
        return [r["code"] for r in out["recommendations"]]

    def test_delegate_to_local_when_ready(self):
        out = recommend(_plan([_task(task_id="a")]),
                        available_agents=["writer"], local_worker_ready=True)
        assert "delegate_to_local" in self._codes(out)
        rec = next(r for r in out["recommendations"] if r["code"] == "delegate_to_local")
        assert rec["severity"] == "info"
        assert rec["task_id"] == "a"

    def test_no_delegate_when_not_ready(self):
        out = recommend(_plan([_task()]), available_agents=None, local_worker_ready=False)
        assert "delegate_to_local" not in self._codes(out)

    def test_no_delegate_when_already_assigned(self):
        out = recommend(_plan([_task(assigned_to="worker")]),
                        available_agents=["worker"], local_worker_ready=True)
        assert "delegate_to_local" not in self._codes(out)

    def test_no_delegate_when_suitable_agent_unavailable(self):
        out = recommend(_plan([_task(suitable_agent="ghost")]),
                        available_agents=["writer"], local_worker_ready=True)
        assert "delegate_to_local" not in self._codes(out)

    def test_delegate_when_agent_none(self):
        out = recommend(_plan([_task(suitable_agent=None)]),
                        available_agents=[], local_worker_ready=True)
        assert "delegate_to_local" in self._codes(out)

    def test_unexplained_takeover_warns(self):
        out = recommend(_plan([_task(assigned_to="lead")]))
        rec = next(r for r in out["recommendations"] if r["code"] == "unexplained_takeover")
        assert rec["severity"] == "warn"
        assert rec["task_id"] == "t-1"

    def test_takeover_with_reason_does_not_warn(self):
        out = recommend(_plan([_task(assigned_to="lead", takeover_reason="handled manually")]))
        assert "unexplained_takeover" not in self._codes(out)

    def test_takeover_not_flagged_for_conditional_or_lead_only(self):
        for eligibility in ("conditional", "lead_only"):
            out = recommend(_plan([_task(local_eligibility=eligibility, assigned_to="lead")]))
            assert "unexplained_takeover" not in self._codes(out)

    def test_agent_missing_when_not_in_roster(self):
        out = recommend(_plan([_task(suitable_agent="ghost")]), available_agents=["writer"])
        rec = next(r for r in out["recommendations"] if r["code"] == "agent_missing")
        assert rec["severity"] == "warn"

    def test_agent_present_no_warning(self):
        out = recommend(_plan([_task(suitable_agent="writer")]), available_agents=["writer"])
        assert "agent_missing" not in self._codes(out)

    def test_agent_missing_not_emitted_without_roster(self):
        out = recommend(_plan([_task(suitable_agent="ghost")]), available_agents=None)
        assert "agent_missing" not in self._codes(out)

    def test_local_unavailable_under_local_preferred(self):
        out = recommend(_plan([_task(execution_preference="local_preferred")]),
                        policy_mode="local_preferred", local_worker_ready=False)
        rec = next(r for r in out["recommendations"] if r["code"] == "local_unavailable")
        assert rec["severity"] == "warn"

    def test_local_unavailable_under_local_only_mentions_no_silent_fallback(self):
        out = recommend(_plan([_task(execution_preference="local_only")]),
                        policy_mode="local_only", local_worker_ready=False)
        rec = next(r for r in out["recommendations"] if r["code"] == "local_unavailable")
        assert "fallback" in rec["message"]

    def test_local_unavailable_not_emitted_when_ready(self):
        out = recommend(_plan([_task()]), policy_mode="local_only", local_worker_ready=True)
        assert "local_unavailable" not in self._codes(out)

    def test_local_unavailable_only_for_eligible_tasks(self):
        out = recommend(_plan([_task(local_eligibility="lead_only")]),
                        policy_mode="local_preferred", local_worker_ready=False)
        assert "local_unavailable" not in self._codes(out)

    def test_poor_decomposition_at_retry_threshold(self):
        out = recommend(_plan([_task(retry_count=2)]))
        rec = next(r for r in out["recommendations"] if r["code"] == "poor_decomposition")
        assert rec["severity"] == "warn"

    def test_poor_decomposition_below_threshold_silent(self):
        out = recommend(_plan([_task(retry_count=1)]))
        assert "poor_decomposition" not in self._codes(out)

    @staticmethod
    def _history(executed):
        return [
            {"task_id": f"h{i}", "local_eligibility": "eligible", "executed_locally": flag}
            for i, flag in enumerate(executed)
        ]

    def test_drift_warning_below_threshold(self):
        out = recommend(_plan([_task()]),
                        policy_mode="local_preferred",
                        recent_history=self._history([True, False, False]),
                        drift_threshold=0.5)
        rec = next(r for r in out["recommendations"] if r["code"] == "local_drift_warning")
        assert rec["severity"] == "warn"
        assert rec["task_id"] is None

    def test_no_drift_warning_at_or_above_threshold(self):
        out = recommend(_plan([_task()]),
                        policy_mode="local_preferred",
                        recent_history=self._history([True, True, False]),
                        drift_threshold=0.5)
        assert "local_drift_warning" not in self._codes(out)

    def test_no_drift_warning_under_lead_decides(self):
        """No mandatory global 90% rule: lead_decides never drift-warns, even with zero local execution."""
        out = recommend(_plan([_task()]),
                        policy_mode="lead_decides",
                        recent_history=self._history([False, False, False, False, False]),
                        drift_threshold=0.9)
        assert "local_drift_warning" not in self._codes(out)

    def test_drift_warning_ignores_non_eligible_history(self):
        history = [
            {"task_id": "x", "local_eligibility": "lead_only", "executed_locally": False},
            {"task_id": "y", "local_eligibility": "eligible", "executed_locally": False},
        ]
        out = recommend(_plan([_task()]), policy_mode="local_preferred",
                        recent_history=history, drift_threshold=0.5)
        assert "local_drift_warning" not in self._codes(out)

    def test_empty_agents_and_history_handled_cleanly(self):
        out = recommend(_plan([_task()]), available_agents=[], local_worker_ready=False,
                        recent_history=[], drift_threshold=0.9)
        assert out["enforced"] is False
        assert out["summary"]["task_count"] == 1
        # agent is None, so no agent_missing; nothing local, so no drift or delegation.
        assert out["recommendations"] == []

    def test_policy_mode_override_and_validation(self):
        out = recommend(_plan([_task()]), policy_mode="local_only")
        assert out["policy_mode"] == "local_only"
        with pytest.raises(DelegationError):
            recommend(_plan([_task()]), policy_mode="bogus")

    def test_recommend_does_not_mutate_plan(self):
        plan = _plan([_task()])
        recommend(plan)
        assert plan == {"tasks": [_task()]}
