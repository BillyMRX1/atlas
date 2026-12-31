"""contribution accounting regressions.

Each test pins one semantic contract introduced or fixed by the contribution model
redesign (defects 4.1/4.2/4.3 and the twenty attribution scenarios). Expectations are
computed independently of the implementation; historical defect reproductions are included
as negative controls against the OLD conflated behavior.
"""
import json
import threading

import pytest

from atlas_core import contribution as c

PROJECT = "synthetic-project"


def _reg(task_id, **extra):
    return {"event_type": "task_registered", "task_id": task_id, **extra}


def _attempt(task_id, **extra):
    return {"event_type": "attempt_recorded", "task_id": task_id, **extra}


def _accept(task_id, **extra):
    return {"event_type": "acceptance_recorded", "task_id": task_id, **extra}


# ---------------------------------------------------------------- defect 4.1: execution != acceptance


def test_defect_4_1_execution_statistics_separate_from_acceptance():
    """22 attempts / 21 successful processes / 1 cancelled / 14 tasks / 8 retries, no acceptances.

    OLD behavior reported succeeded=0 (it counted acceptances). NEW behavior reports the
    process outcomes and keeps accepted contribution at zero.
    """
    events = []
    for i in range(14):
        tid = f"t{i:02d}"
        events.append(_reg(tid, estimated_effort_weight=1.0, eligibility="eligible"))
        for j in range(2 if i < 8 else 1):
            status = "cancelled" if (i == 13 and j == 0) else "succeeded"
            events.append(_attempt(tid, job_id=f"j{i}_{j}", attempt_id=f"j{i}_{j}",
                                   local=True, process_status=status))
    s = c.summarize(events)
    ex = s["execution"]
    assert ex["jobs_submitted"] == 22
    assert ex["processes_succeeded"] == 21
    assert ex["processes_cancelled"] == 1
    assert s["A_jobs"]["attempted"] == 14
    assert ex["total_retries"] == 8
    # A successful process without an acceptance event stays a successful execution...
    assert s["A_jobs"]["succeeded"] == 21
    # ...and never becomes accepted contribution automatically.
    assert s["deliverables"]["accepted_deliverables"] == 0
    assert s["contribution"]["accepted_local_weight"] == 0.0
    assert s["C_accepted_local_implementation"]["accepted_weight"] == 0.0


def test_successful_process_without_acceptance_is_not_credit():
    events = [
        _reg("t1", estimated_effort_weight=2.0, eligibility="eligible"),
        _attempt("t1", job_id="j1", local=True, process_status="succeeded"),
    ]
    s = c.summarize(events)
    assert s["execution"]["processes_succeeded"] == 1
    assert s["deliverables"]["pending_acceptance"] == 1
    assert s["contribution"]["accepted_local_weight"] == 0.0


# ---------------------------------------------------------------- defect 4.2: accepted ownership is bound


def _accepted_local_then_later(**later_extra):
    return [
        _reg("w1", estimated_effort_weight=3.0, eligibility="eligible"),
        _attempt("w1", job_id="j_local", attempt_id="j_local", local=True, process_status="succeeded"),
        _accept("w1", attempt_id="j_local", final_acceptance="accepted", accepted_fraction=1.0),
        _attempt("w1", job_id="j_later", attempt_id="j_later", **later_extra),
    ]


@pytest.mark.parametrize("later_status,local,expected_ratio", [
    ("cancelled", False, 1.0),   # local acceptance, later remote cancellation (defect 4.2 repro)
    ("failed", False, 1.0),      # local acceptance, later remote failure
    ("cancelled", True, 1.0),    # local acceptance, later local cancellation
    ("succeeded", False, 1.0),   # later successful-but-unaccepted remote output
])
def test_defect_4_2_later_attempts_never_reattribute_accepted_credit(later_status, local, expected_ratio):
    s = c.summarize(_accepted_local_then_later(process_status=later_status, local=local))
    d = s["D_accepted_eligible_workload"]
    assert d["measurable"] is True
    assert d["ratio"] == expected_ratio
    assert d["accepted_local_eligible_weight"] == 3.0
    assert s["C_accepted_local_implementation"]["accepted_weight"] == 3.0
    assert s["C_accepted_local_implementation"]["deliverable_count"] == 1


def test_remote_acceptance_then_local_failure_keeps_frontier_credit():
    events = [
        _reg("w1", estimated_effort_weight=3.0, eligibility="eligible"),
        _attempt("w1", job_id="j_remote", attempt_id="j_remote", local=False, process_status="succeeded"),
        _accept("w1", attempt_id="j_remote", final_acceptance="accepted", accepted_fraction=1.0),
        _attempt("w1", job_id="j_local", attempt_id="j_local", local=True, process_status="failed"),
    ]
    s = c.summarize(events)
    assert s["contribution"]["accepted_frontier_weight"] == 3.0
    assert s["contribution"]["accepted_local_weight"] == 0.0
    assert s["execution"]["processes_failed"] == 1


def test_acceptance_without_resolvable_attribution_is_unknown_not_inherited():
    """Negative control: an acceptance that arrives with NO attempt history must be unknown.

    The old model would have credited whatever the task-level `local` flag happened to say.
    """
    events = [
        _reg("w1", estimated_effort_weight=3.0, eligibility="eligible"),
        _accept("w1", final_acceptance="accepted", accepted_fraction=1.0),  # no attempts at all
    ]
    s = c.summarize(events)
    assert s["contribution"]["unknown_attribution_weight"] == 3.0
    assert s["contribution"]["accepted_local_weight"] == 0.0
    assert any(w["code"] == "attribution_unknown" for w in s["ledger_warnings"])


def test_unambiguous_single_locality_history_binds_attribution():
    """One recorded attempt with determinate locality is an unambiguous binding (legacy compat)."""
    events = [
        _reg("w1", estimated_effort_weight=2.0, eligibility="eligible"),
        _attempt("w1", job_id="j1", local=True, process_status="succeeded"),
        _accept("w1", final_acceptance="accepted"),
    ]
    s = c.summarize(events)
    assert s["contribution"]["accepted_local_weight"] == 2.0


def test_conflicting_attempt_history_yields_unknown():
    events = [
        _reg("w1", estimated_effort_weight=2.0, eligibility="eligible"),
        _attempt("w1", job_id="j1", local=True, process_status="succeeded"),
        _attempt("w1", job_id="j2", local=False, process_status="succeeded"),
        _accept("w1", final_acceptance="accepted"),
    ]
    s = c.summarize(events)
    assert s["contribution"]["unknown_attribution_weight"] == 2.0
    assert s["contribution"]["accepted_local_weight"] == 0.0


def test_fingerprint_binds_acceptance_to_its_attempt():
    events = [
        _reg("w1", estimated_effort_weight=2.0, eligibility="eligible"),
        _attempt("w1", job_id="j_remote", local=False, process_status="succeeded",
                 artifact_fingerprints={"art.py": "sha256:aaa"}),
        _accept("w1", artifact_id="art.py", artifact_fingerprint="sha256:aaa",
                final_acceptance="accepted", accepted_fraction=1.0),
    ]
    s = c.summarize(events)
    assert s["contribution"]["accepted_frontier_weight"] == 2.0
    assert s["contribution"]["accepted_local_weight"] == 0.0


# ---------------------------------------------------------------- multi-artifact, partial, mixed


def test_multiple_accepted_artifacts_cap_task_credit_at_one():
    events = [
        _reg("w1", estimated_effort_weight=4.0, eligibility="eligible"),
        _attempt("w1", job_id="j1", local=True, process_status="succeeded"),
        _accept("w1", acceptance_id="a1", artifact_id="art_a.py", final_acceptance="accepted",
                accepted_fraction=1.0, attribution_kind="local"),
        _accept("w1", acceptance_id="a2", artifact_id="art_b.py", final_acceptance="accepted",
                accepted_fraction=1.0, attribution_kind="frontier"),
    ]
    s = c.summarize(events)
    co = s["contribution"]
    # two artifacts on one task: 100% local + 100% frontier normalized to 50/50, never 200%
    assert co["accepted_local_weight"] == 2.0
    assert co["accepted_frontier_weight"] == 2.0
    assert s["deliverables"]["accepted_deliverables"] == 2


def test_partial_acceptance_receives_proportional_credit():
    events = [
        _reg("w1", estimated_effort_weight=4.0, eligibility="eligible"),
        _attempt("w1", job_id="j1", local=True, process_status="succeeded"),
        _accept("w1", final_acceptance="partially_accepted", accepted_fraction=0.25,
                attribution_kind="local"),
    ]
    s = c.summarize(events)
    assert s["contribution"]["accepted_local_weight"] == 1.0
    d = s["D_accepted_eligible_workload"]
    assert d["accepted_local_eligible_weight"] == 1.0
    assert d["ratio"] == 0.25


def test_mixed_attribution_without_declared_share_is_not_split():
    events = [
        _reg("w1", estimated_effort_weight=4.0, eligibility="eligible"),
        _attempt("w1", job_id="j1", local=True, process_status="succeeded"),
        _accept("w1", final_acceptance="accepted", accepted_fraction=1.0, attribution_kind="mixed"),
    ]
    s = c.summarize(events)
    assert s["contribution"]["mixed_contribution_weight"] == 4.0
    assert s["contribution"]["accepted_local_weight"] == 0.0
    assert s["contribution"]["accepted_frontier_weight"] == 0.0


def test_mixed_attribution_with_declared_share_splits_honestly():
    events = [
        _reg("w1", estimated_effort_weight=4.0, eligibility="eligible"),
        _attempt("w1", job_id="j1", local=True, process_status="succeeded"),
        _accept("w1", final_acceptance="accepted", accepted_fraction=1.0,
                attribution_kind="mixed", local_share=0.75),
    ]
    s = c.summarize(events)
    assert s["contribution"]["accepted_local_weight"] == 3.0
    assert s["contribution"]["accepted_frontier_weight"] == 1.0


def test_fractional_acceptance_precision():
    events = [
        _reg("w1", estimated_effort_weight=3.0, eligibility="eligible"),
        _attempt("w1", job_id="j1", local=True, process_status="succeeded"),
        _accept("w1", final_acceptance="partially_accepted", accepted_fraction=1 / 3,
                attribution_kind="local"),
    ]
    s = c.summarize(events)
    assert s["contribution"]["accepted_local_weight"] == pytest.approx(1.0, abs=1e-6)


# ---------------------------------------------------------------- revocation, supersession, invalidation


def test_acceptance_revocation_removes_credit_and_counts_it():
    events = [
        _reg("w1", estimated_effort_weight=3.0, eligibility="eligible"),
        _attempt("w1", job_id="j1", local=True, process_status="succeeded"),
        _accept("w1", acceptance_id="a1", final_acceptance="accepted", accepted_fraction=1.0,
                attribution_kind="local"),
        {"event_type": "acceptance_revoked", "task_id": "w1", "acceptance_id": "a1",
         "reason": "output found incorrect"},
    ]
    s = c.summarize(events)
    assert s["contribution"]["accepted_local_weight"] == 0.0
    assert s["deliverables"]["revoked_deliverables"] == 1
    assert s["tasks"]["w1"]["final_acceptance"] == "pending"


def test_explicit_supersession_moves_credit():
    events = [
        _reg("w1", estimated_effort_weight=3.0, eligibility="eligible"),
        _attempt("w1", job_id="j1", local=True, process_status="succeeded"),
        _accept("w1", acceptance_id="a1", artifact_id="art.py", final_acceptance="accepted",
                accepted_fraction=1.0, attribution_kind="local"),
        _accept("w1", acceptance_id="a2", artifact_id="art.py", accepted_revision="r2",
                final_acceptance="accepted", accepted_fraction=1.0, attribution_kind="frontier",
                supersedes="a1"),
    ]
    s = c.summarize(events)
    assert s["contribution"]["accepted_local_weight"] == 0.0
    assert s["contribution"]["accepted_frontier_weight"] == 3.0
    assert s["deliverables"]["superseded_deliverables"] == 1


def test_newer_revision_of_same_artifact_supersedes_older_acceptance():
    events = [
        _reg("w1", estimated_effort_weight=3.0, eligibility="eligible"),
        _attempt("w1", job_id="j1", local=True, process_status="succeeded"),
        _accept("w1", artifact_id="art.py", accepted_revision="r1", final_acceptance="accepted",
                accepted_fraction=1.0, attribution_kind="local"),
        _accept("w1", artifact_id="art.py", accepted_revision="r2", final_acceptance="accepted",
                accepted_fraction=1.0, attribution_kind="local"),
    ]
    s = c.summarize(events)
    assert s["deliverables"]["accepted_deliverables"] == 1  # only the r2 acceptance is active
    assert s["deliverables"]["superseded_deliverables"] == 1


def test_artifact_changed_after_acceptance_invalidates():
    events = [
        _reg("w1", estimated_effort_weight=3.0, eligibility="eligible"),
        _attempt("w1", job_id="j1", local=True, process_status="succeeded"),
        _accept("w1", acceptance_id="a1", artifact_id="art.py", final_acceptance="accepted",
                accepted_fraction=1.0, attribution_kind="local"),
        {"event_type": "verification_observed", "task_id": "w1", "artifact_id": "art.py",
         "artifact_changed": True, "verification": "failed"},
    ]
    s = c.summarize(events)
    assert s["contribution"]["accepted_local_weight"] == 0.0
    assert s["deliverables"]["superseded_deliverables"] == 1  # invalidated_changed counts here


def test_rejected_output_followed_by_correction_is_accepted_once():
    events = [
        _reg("w1", estimated_effort_weight=3.0, eligibility="eligible"),
        _attempt("w1", job_id="j1", local=True, process_status="succeeded",
                 generated_artifacts=["art.py"]),
        _accept("w1", final_acceptance="rejected", accepted_fraction=0.0, attribution_kind="local"),
        {"event_type": "correction_recorded", "task_id": "w1", "rework_weight": 1.0, "lead_edits": 2},
        _attempt("w1", job_id="j2", local=True, process_status="succeeded",
                 generated_artifacts=["art.py"]),
        _accept("w1", final_acceptance="accepted", accepted_fraction=1.0, attribution_kind="local"),
    ]
    s = c.summarize(events)
    assert s["tasks"]["w1"]["final_acceptance"] == "accepted"
    assert s["contribution"]["accepted_local_weight"] == 3.0  # credit once, not twice
    assert s["deliverables"]["rejected_deliverables"] == 0    # the rejection was superseded
    assert s["deliverables"]["superseded_deliverables"] == 1
    assert s["contribution"]["rework_weight"] == 1.0
    assert s["contribution"]["lead_corrections"] == 1


# ---------------------------------------------------------------- duplicates, ordering, malformed history


def test_duplicate_attempt_and_acceptance_events_do_not_double_count():
    attempt = _attempt("w1", job_id="j1", attempt_id="j1", local=True, process_status="succeeded")
    accept = _accept("w1", acceptance_id="a1", final_acceptance="accepted", accepted_fraction=1.0,
                     attribution_kind="local")
    events = [_reg("w1", estimated_effort_weight=3.0, eligibility="eligible"),
              attempt, dict(attempt), accept, dict(accept)]
    s = c.summarize(events)
    assert s["execution"]["jobs_submitted"] == 1
    assert s["execution"]["total_retries"] == 0
    assert s["deliverables"]["accepted_deliverables"] == 1
    assert s["contribution"]["accepted_local_weight"] == 3.0


def test_events_without_identity_are_never_dropped():
    events = [
        _reg("w1", estimated_effort_weight=1.0, eligibility="eligible"),
        _attempt("w1", local=True, process_status="succeeded"),  # no attempt_id, no job_id
        _attempt("w1", local=True, process_status="succeeded"),
    ]
    s = c.summarize(events)
    assert s["execution"]["jobs_submitted"] == 2
    assert s["execution"]["total_retries"] == 1


def test_ledger_ordering_matters_acceptance_binds_history_so_far():
    """An acceptance binds the history recorded BEFORE it; a later attempt cannot re-resolve it."""
    events = [
        _reg("w1", estimated_effort_weight=2.0, eligibility="eligible"),
        _attempt("w1", job_id="j1", local=True, process_status="succeeded"),
        _accept("w1", final_acceptance="accepted"),  # binds the single local attempt
        _attempt("w1", job_id="j2", local=False, process_status="cancelled"),
    ]
    s = c.summarize(events)
    assert s["contribution"]["accepted_local_weight"] == 2.0
    assert s["execution"]["processes_cancelled"] == 1


def test_resilient_load_reports_corrupt_lines_without_crashing(tmp_path):
    c.append_event(tmp_path, PROJECT, _reg("t1"))
    path = c.ledger_path(tmp_path, PROJECT)
    path.write_text(path.read_text() + "{truncated\n\n[1,2]\n")
    c.append_event(tmp_path, PROJECT, _reg("t2"))
    events, warnings = c.load_events_resilient(tmp_path, PROJECT)
    assert [e["task_id"] for e in events] == ["t1", "t2"]
    assert len(warnings) == 2
    assert all(w["code"] == "corrupt_entry" and "line" in w for w in warnings)
    # strict mode still raises (backward compatible)
    with pytest.raises(c.ContributionError) as ei:
        c.load_events(tmp_path, PROJECT)
    assert ei.value.code == "corrupt_entry"
    assert len(c.load_events(tmp_path, PROJECT, strict=False)) == 2


def test_concurrent_appends_never_interleave(tmp_path):
    barrier = threading.Barrier(8)
    errors = []

    def writer(i):
        try:
            barrier.wait()
            for j in range(10):
                c.append_event(tmp_path, PROJECT, _reg(f"task-{i}", estimated_effort_weight=1.0))
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    lines = c.ledger_path(tmp_path, PROJECT).read_text().splitlines()
    assert len(lines) == 80
    for line in lines:
        json.loads(line)  # every line is a complete, intact JSON object


# ---------------------------------------------------------------- weight & eligibility integrity


def test_weights_frozen_and_scope_changes_explicit():
    events = [
        _reg("w1", estimated_effort_weight=3.0, eligibility="eligible"),
        _reg("w1", estimated_effort_weight=99.0, eligibility="lead_only"),  # duplicate: ignored entirely
        {"event_type": "scope_change", "task_id": "w1", "effective_weight": 5.0},
    ]
    s = c.summarize(events)
    t = s["tasks"]["w1"]
    assert t["estimated_effort_weight"] == 3.0
    assert t["effective_weight"] == 5.0
    assert t["eligibility"] == "eligible"  # duplicate registration cannot flip eligibility
    assert s["scope_changes"] == 1


def test_attempt_cannot_overwrite_declared_eligibility():
    events = [
        _reg("w1", estimated_effort_weight=2.0, eligibility="eligible"),
        _attempt("w1", eligibility="lead_only", local=True, process_status="succeeded"),
    ]
    s = c.summarize(events)
    assert s["tasks"]["w1"]["eligibility"] == "eligible"


def test_invalid_weights_are_honestly_classified():
    for bad in (0, -2.0, float("nan"), float("inf"), True, "3"):
        s = c.summarize([_reg("w1", estimated_effort_weight=bad, eligibility="eligible")])
        d = s["D_accepted_eligible_workload"]
        assert d["measurable"] is False, bad
        assert s["tasks"]["w1"]["estimated_effort_weight"] is None, bad


def test_lead_takeover_stays_in_denominator_and_earns_no_local_credit():
    events = [
        _reg("w1", estimated_effort_weight=2.0, eligibility="eligible"),
        _attempt("w1", job_id="j1", local=True, process_status="succeeded"),
        _accept("w1", final_acceptance="accepted", attribution_kind="local"),
        {"event_type": "lead_takeover", "task_id": "w1", "takeover_reason": "needed lead context"},
    ]
    s = c.summarize(events)
    d = s["D_accepted_eligible_workload"]
    assert d["total_eligible_weight"] == 2.0
    assert d["accepted_local_eligible_weight"] == 0.0
    assert s["contribution"]["takeover_tasks"] == 1


# ---------------------------------------------------------------- defect 4.3: coverage scopes


def test_defect_4_3_registered_weights_alone_never_claim_whole_project_coverage():
    events = []
    for i in range(3):
        events.append(_reg(f"p{i}", estimated_effort_weight=2.0, eligibility="eligible"))
        events.append(_attempt(f"p{i}", job_id=f"j{i}", local=True, process_status="succeeded"))
        events.append(_accept(f"p{i}", final_acceptance="accepted", attribution_kind="local"))
    s = c.summarize(events)
    e = s["E_whole_project_contribution"]
    assert e["measurable"] is False  # OLD behavior claimed measurable=True here
    assert e["ratio"] is None
    assert "external work" in e["reason"]
    assert s["coverage"]["unknown_external_work"] is True
    # registered-workload coverage is still measurable and scoped honestly
    rw = s["coverage"]["registered_workload_coverage"]
    assert rw["measurable"] is True
    assert rw["ratio"] == 1.0
    assert rw["total_registered_weight"] == 6.0


def test_declared_complete_coverage_becomes_measurable():
    events = [
        _reg("p0", estimated_effort_weight=2.0, eligibility="eligible"),
        _attempt("p0", job_id="j0", local=True, process_status="succeeded"),
        _accept("p0", final_acceptance="accepted", attribution_kind="local"),
        {"event_type": "scope_declared", "task_id": "project", "coverage_scope": "declared_complete",
         "external_unknown_work": False, "declared_by": "lead"},
    ]
    s = c.summarize(events)
    assert s["E_whole_project_contribution"]["measurable"] is True
    assert s["E_whole_project_contribution"]["ratio"] == 1.0
    assert s["coverage"]["unknown_external_work"] is False


def test_partial_scope_declaration_keeps_unknown_external_work():
    events = [
        _reg("p0", estimated_effort_weight=2.0, eligibility="eligible"),
        {"event_type": "scope_declared", "task_id": "project", "coverage_scope": "partial_registered",
         "external_unknown_work": True, "declared_by": "lead"},
    ]
    s = c.summarize(events)
    assert s["E_whole_project_contribution"]["measurable"] is False
    assert s["coverage"]["unknown_external_work"] is True


# ---------------------------------------------------------------- verification bookkeeping


def test_repeated_verification_does_not_double_count():
    events = [
        _reg("w1", estimated_effort_weight=2.0, eligibility="eligible"),
        _attempt("w1", job_id="j1", local=True, process_status="succeeded", generated_artifacts=["art.py"]),
        {"event_type": "verification_observed", "task_id": "w1", "artifact_id": "art.py",
         "artifact_fingerprint": "sha256:aaa", "verification": "passed"},
        {"event_type": "verification_observed", "task_id": "w1", "artifact_id": "art.py",
         "artifact_fingerprint": "sha256:aaa", "verification": "passed"},
    ]
    s = c.summarize(events)
    assert s["deliverables"]["verified_artifacts"] == 1
    assert s["deliverables"]["pending_verification"] == 0


def test_failed_verification_is_not_a_pass():
    events = [
        _reg("w1", estimated_effort_weight=2.0, eligibility="eligible"),
        _attempt("w1", job_id="j1", local=True, process_status="succeeded", generated_artifacts=["art.py"]),
        {"event_type": "verification_observed", "task_id": "w1", "verification": "failed"},
    ]
    s = c.summarize(events)
    assert s["deliverables"]["verified_artifacts"] == 0


# ---------------------------------------------------------------- execution vocabulary


def test_process_status_normalization():
    cases = {
        "cancelled": "processes_cancelled", "canceled": "processes_cancelled",
        "timeout": "processes_timed_out", "timed_out": "processes_timed_out",
        "refused": "launches_blocked", "blocked": "launches_blocked",
        "error": "processes_failed", "failed": "processes_failed",
        "interrupted": "processes_interrupted", "deferred": "jobs_deferred",
    }
    for raw, key in cases.items():
        s = c.summarize([_reg("w1", estimated_effort_weight=1.0),
                         _attempt("w1", job_id="j1", process_status=raw)])
        assert s["execution"][key] == 1, raw
        assert s["execution"]["processes_succeeded"] == 0, raw


def test_unknown_locality_attempts_counted_separately():
    events = [
        _reg("w1", estimated_effort_weight=1.0),
        _attempt("w1", job_id="j1", process_status="succeeded"),  # no local field
    ]
    s = c.summarize(events)
    assert s["execution"]["unknown_locality_attempts"] == 1
    assert s["execution"]["local_attempts"] == 0
    assert s["execution"]["remote_attempts"] == 0


# ---------------------------------------------------------------- write-time guards


def test_secret_looking_values_rejected_under_safe_keys(tmp_path):
    for secret in ("sk-" + "A1b2C3d4" * 5, "ghp_" + "aB3" * 8, "Bearer abcdef123456xyz",
                   "-----BEGIN RSA PRIVATE KEY-----"):
        event = _attempt("t1", notes=secret)
        with pytest.raises(c.ContributionError) as ei:
            c.append_event(tmp_path, PROJECT, event)
        assert ei.value.code == "sensitive_field"
    assert not c.ledger_path(tmp_path, PROJECT).exists()


def test_observe_records_process_outcome_and_never_prompts(tmp_path):
    rec = c.observe(tmp_path, dict(project="p", provider="pi-local", job_id="j1", status="succeeded",
                                   duration_s=3.0, generated_artifacts=["a.py"], input_tokens=10))
    assert rec["process_status"] == "succeeded"
    assert rec["local"] is True
    assert rec["attempt_id"] == "j1"
    assert rec["generated_artifacts"] == ["a.py"]
    assert rec["input_tokens"] == 10
    assert "prompt" not in json.dumps(rec)  # no prompt content stored
    s = c.summarize([rec])
    assert s["execution"]["processes_succeeded"] == 1


def test_observe_explicit_local_flag_wins_over_provider_guess(tmp_path):
    rec = c.observe(tmp_path, dict(project="p", provider="pi-local", job_id="j1", local=False,
                                   status="failed"))
    assert rec["local"] is False
    s = c.summarize([rec])
    assert s["execution"]["remote_attempts"] == 1
    assert s["execution"]["processes_failed"] == 1


# ---------------------------------------------------------------- rendering


def test_render_cli_answers_operator_questions():
    events = [
        _reg("w1", estimated_effort_weight=3.0, eligibility="eligible"),
        _attempt("w1", job_id="j1", local=True, process_status="succeeded"),
        _accept("w1", final_acceptance="accepted", attribution_kind="local"),
    ]
    s = c.summarize(events, project="demo")
    text = c.render_cli(s)
    assert "Local AI" in text
    assert "1 local attempts" in text
    assert "accepted local weight 3" in text
    assert "%" not in text and "$" not in text


def test_render_markdown_keeps_unknowns_honest():
    s = c.summarize([_reg("t1")], project="demo")
    md = c.render_markdown(s)
    assert "unmeasurable" in md and "unobserved" in md
    assert "%" not in md and "$" not in md