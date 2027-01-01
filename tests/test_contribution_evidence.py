"""Wrong evidence facts are refused at write time so that later measures never have to guess them."""
import pytest

from atlas_core import contribution as c

PROJECT = "synthetic-project"


def _reg(task_id, **extra):
    return {"event_type": "task_registered", "task_id": task_id, **extra}


@pytest.mark.parametrize("value", ["robot", "machine-model", "", "Machine", 42, 1.0, True, False, ["machine"], {"kind": "human"}])
def test_wrong_verifier_kind_is_refused(tmp_path, value):
    event = _reg("t1")
    event["verifier_kind"] = value
    with pytest.raises(c.ContributionError) as excinfo:
        c.append_event(tmp_path, PROJECT, event)
    assert excinfo.value.code == "invalid"
    assert "verifier_kind" in str(excinfo.value)
    assert all(word in str(excinfo.value) for word in ("machine", "model", "human"))
    assert c.load_events(tmp_path, PROJECT) == []  # nothing was written


@pytest.mark.parametrize("field", ["tests_executed", "checks_skipped"])
@pytest.mark.parametrize("value", [-1, -10, 1.5, "3", True, False, [], {}])
def test_wrong_count_is_refused(tmp_path, field, value):
    event = _reg("t1")
    event[field] = value
    with pytest.raises(c.ContributionError) as excinfo:
        c.append_event(tmp_path, PROJECT, event)
    assert excinfo.value.code == "invalid"
    assert field in str(excinfo.value)
    assert c.load_events(tmp_path, PROJECT) == []  # nothing was written


@pytest.mark.parametrize("field", ["tests_executed", "checks_skipped"])
@pytest.mark.parametrize("value", [0, 1, 7, 1000000])
def test_right_count_is_written(tmp_path, field, value):
    rec = c.append_event(tmp_path, PROJECT, _reg("t1", **{field: value}))
    assert rec[field] == value
    events = c.load_events(tmp_path, PROJECT)
    assert len(events) == 1 and events[0][field] == value


@pytest.mark.parametrize("field", ["tests_executed", "checks_skipped"])
def test_null_count_is_written(tmp_path, field):
    rec = c.append_event(tmp_path, PROJECT, _reg("t1", **{field: None}))
    assert rec[field] is None
    assert len(c.load_events(tmp_path, PROJECT)) == 1


@pytest.mark.parametrize("kind", ["machine", "model", "human"])
def test_right_verifier_kind_is_written(tmp_path, kind):
    rec = c.append_event(tmp_path, PROJECT, _reg("t1", verifier_kind=kind))
    assert rec["verifier_kind"] == kind
    assert len(c.load_events(tmp_path, PROJECT)) == 1


def test_missing_evidence_fields_are_written_as_absent(tmp_path):
    rec = c.append_event(tmp_path, PROJECT, _reg("t1"))
    assert "verifier_kind" not in rec and "tests_executed" not in rec and "checks_skipped" not in rec
    events = c.load_events(tmp_path, PROJECT)
    assert len(events) == 1


@pytest.mark.parametrize("independent", [True, False, "maybe", 3, None, ["yes"]])
def test_independent_of_any_kind_is_still_written(tmp_path, independent):
    event = _reg("t1", independent=independent, tests_executed=2, checks_skipped=0)
    rec = c.append_event(tmp_path, PROJECT, event)
    assert rec["independent"] == independent
    events = c.load_events(tmp_path, PROJECT)
    assert len(events) == 1 and events[0]["independent"] == independent


# --------------------------------------------------------------------------- strictly verified coverage


def reg(t="t", w=3, **k): return {"event_type": "task_registered", "task_id": t, "eligibility": "eligible", "estimated_effort_weight": w, **k}
def att(a="a1", j="j1", t="t", local=True, **k): return {"event_type": "attempt_recorded", "task_id": t, "attempt_id": a, "job_id": j, "local": local, "process_status": "succeeded", **k}
def acc(t="t", **k): return {"event_type": "acceptance_recorded", "task_id": t, "final_acceptance": "accepted", "accepted_fraction": 1.0, **k}
def ver(result="passed", t="t", **k): return {"event_type": "verification_observed", "task_id": t, "verification": result, **k}


BOUND = dict(attempt_id="a1", job_id="j1", artifact_id="x", artifact_fingerprint="f1")


def good(**k):
    """A result that names everything: who checked (machine "ci"), that it was independent, which attempt, which content."""
    return ver(**BOUND, independent=True, verifier_kind="machine", verifier="ci", tests_executed=5, **k)


def strict(*events):
    return c.summarize(list(events))["coverage"]["strictly_verified_coverage"]


@pytest.mark.parametrize("events, klass, ratio", [
    # accepted work with no verification at all: nothing in any counted class
    ([reg(), att(), acc(**BOUND)], "none", 0.0),
    # a machine check that says everything: independent, named, this attempt, this content
    ([reg(), att(), acc(**BOUND), good()], "independent_check", 1.0),
    # no verifier named: nobody says who checked
    ([reg(), att(), acc(**BOUND), ver(**BOUND, independent=True, verifier_kind="machine", tests_executed=5)], "unattributed", 0.0),
    # independence not said: a truthy word is not a declaration, and silence is not one either
    ([reg(), att(), acc(**BOUND), ver(**BOUND, verifier_kind="machine", verifier="ci", tests_executed=5)], "check", 0.0),
    ([reg(), att(), acc(**BOUND), ver(**BOUND, independent="yes", verifier_kind="machine", verifier="ci", tests_executed=5)], "check", 0.0),
    # the author's own model as verifier, bare and written "Local/AUTHOR"
    ([reg(), att(model="m"), acc(**BOUND), ver(**BOUND, independent=True, verifier_kind="machine", verifier_model="m", tests_executed=5)], "self_review", 0.0),
    ([reg(), att(model="Local/AUTHOR"), acc(**BOUND), ver(**BOUND, independent=True, verifier_kind="machine", verifier_model="local/author", tests_executed=5)], "self_review", 0.0),
    # independent False: the checker says it was its own work
    ([reg(), att(), acc(**BOUND), ver(**BOUND, independent=False, verifier_kind="machine", verifier="ci", tests_executed=5)], "self_review", 0.0),
    # other work: another job, another attempt, other content
    ([reg(), att(), acc(**BOUND), ver(job_id="other", independent=True, verifier_kind="machine", verifier="ci", tests_executed=5)], "none", 0.0),
    ([reg(), att(), acc(**BOUND), ver(attempt_id="a2", independent=True, verifier_kind="machine", verifier="ci", tests_executed=5)], "none", 0.0),
    ([reg(), att(), acc(**BOUND), ver(artifact_id="x", artifact_fingerprint="f0", independent=True, verifier_kind="machine", verifier="ci", tests_executed=5)], "none", 0.0),
    # this attempt, this artifact, but which content is not said
    ([reg(), att(), acc(**BOUND), ver(artifact_id="x", attempt_id="a1", job_id="j1", independent=True, verifier_kind="machine", verifier="ci", tests_executed=5)], "unattributed", 0.0),
    # this artifact and this content, but the result says of no attempt and of no job, while the acceptance names both
    ([reg(), att(), acc(**BOUND), ver(artifact_id="x", artifact_fingerprint="f1", independent=True, verifier_kind="machine", verifier="ci", tests_executed=5)], "unattributed", 0.0),
    # a result that names nothing, even a well-formed one, proves nothing beyond an unambiguous task
    ([reg(), att(), acc(**BOUND), ver(independent=True, verifier_kind="machine", verifier="ci", tests_executed=5)], "unattributed", 0.0),
    # the same result twice is one result
    ([reg(), att(), acc(**BOUND), good(), good()], "independent_check", 1.0),
    # the latest result that belongs wins: a failure withdraws a pass, a later pass restores it
    ([reg(), att(), acc(**BOUND), good(), ver("failed", **BOUND, verifier_kind="machine", verifier="ci")], "failed", 0.0),
    ([reg(), att(), acc(**BOUND), ver("failed", **BOUND, verifier_kind="machine", verifier="ci"), good()], "independent_check", 1.0),
    # a pass after a failure by ANOTHER verifier stays failed: one failure about this work withdraws it
    ([reg(), att(), acc(**BOUND), ver("failed", **BOUND, verifier_kind="machine", verifier="other-ci"), good()], "failed", 0.0),
    # a machine failure of this content stands when a later complete HUMAN review of the same content passes
    ([reg(), att(), acc(**BOUND), ver("failed", **BOUND, verifier_kind="machine", verifier="ci-a"),
      ver(**BOUND, independent=True, verifier_kind="human", verifier="ana", tests_executed=5)], "failed", 0.0),
    # a failure that names nothing still counts, and a later good review cannot withdraw it
    ([reg(), att(), acc(**BOUND), ver("failed"), good()], "failed", 0.0),
    # a check that ran no tests, or ended blocked/not_run, is neither a failure nor a pass
    ([reg(), att(), acc(**BOUND), ver(**BOUND, independent=True, verifier_kind="machine", verifier="ci", tests_executed=0)], "inconclusive", 0.0),
    ([reg(), att(), acc(**BOUND), ver("blocked", **BOUND, independent=True, verifier_kind="machine", verifier="ci", tests_executed=5)], "inconclusive", 0.0),
    ([reg(), att(), acc(**BOUND), ver("not_run", **BOUND, independent=True, verifier_kind="machine", verifier="ci", tests_executed=5)], "inconclusive", 0.0),
    # a passing check that skipped a check is only partial proof
    ([reg(), att(), acc(**BOUND), ver(**BOUND, independent=True, verifier_kind="machine", verifier="ci", tests_executed=5, checks_skipped=1)], "partial", 0.0),
    ([reg(), att(), acc(**BOUND), ver("partial", **BOUND, independent=True, verifier_kind="machine", verifier="ci")], "partial", 0.0),
    # a human reviewer, independent and named
    ([reg(), att(), acc(**BOUND), ver(**BOUND, independent=True, verifier_kind="human", verifier="ana", tests_executed=5)], "independent_review", 1.0),
    # a model reviewer while the author's model is unknown: it may be its own work, so it stays unattributed
    ([reg(), att(), acc(**BOUND), ver(**BOUND, independent=True, verifier_kind="model", verifier_model="checker", tests_executed=5)], "unattributed", 0.0),
    # an acceptance whose fingerprint is absent: the result cannot prove which content it covers
    ([reg(), att(), acc(attempt_id="a1", job_id="j1", artifact_id="x"),
      ver(artifact_id="x", attempt_id="a1", job_id="j1", artifact_fingerprint="f1", independent=True, verifier_kind="machine", verifier="ci", tests_executed=5)],
     "unattributed", 0.0),
    # a blocked check by one verifier next to another verifier's good review: blocked is not a failure, so the review stands
    ([reg(), att(), acc(**BOUND), ver("blocked", **BOUND, verifier_kind="machine", verifier="ci-blocked"), good()], "independent_check", 1.0),
])
def test_strictly_verified_coverage_counts_only_what_names_who_checked(events, klass, ratio):
    s = strict(*events)
    assert s["measurable"] is True
    assert s["ratio"] == ratio
    assert s["verified_accepted_weight"] == (3.0 if ratio else 0.0)
    assert s["by_evidence"][klass] == 3.0          # the whole accepted weight sits in that one class


def test_one_evidence_ref_cannot_verify_two_artifacts():
    # each acceptance names its own content; the first review is complete proof for x, the second reuses its evidence_ref on y
    s = c.summarize([reg(), att(),
                     acc(attempt_id="a1", artifact_id="x", artifact_fingerprint="f1", accepted_fraction=.5),
                     acc(attempt_id="a1", artifact_id="y", artifact_fingerprint="f2", accepted_fraction=.5),
                     ver(artifact_id="x", artifact_fingerprint="f1", attempt_id="a1", evidence_ref="run1",
                         independent=True, verifier_kind="machine", verifier="ci", tests_executed=5),
                     ver(artifact_id="y", artifact_fingerprint="f2", attempt_id="a1", evidence_ref="run1",
                         independent=True, verifier_kind="machine", verifier="ci", tests_executed=5)])
    strict = s["coverage"]["strictly_verified_coverage"]
    assert strict["ratio"] == 0.5 and strict["by_evidence"]["independent_check"] == 1.5
    assert "verification_replayed" in [w["code"] for w in s["ledger_warnings"]]


@pytest.mark.parametrize("extra, expected", [
    ({}, 3.0),                                     # nobody says who accepted
    ({"accepted_by": "lead"}, 0.0),
    ({"accepted_by_model": "reviewer-model"}, 0.0),
])
def test_accepter_unknown_weight_is_the_part_nobody_says_who_accepted(extra, expected):
    s = strict(reg(), att(), acc(**BOUND, **extra))
    assert s["accepter_unknown_weight"] == expected
    assert s["total_accepted_weight"] == 3.0


@pytest.mark.parametrize("kind", ["machine", "human"])
def test_verifier_field_naming_the_author_model_in_another_spelling_is_self_review(kind):
    s = strict(reg(), att(model="m"), acc(**BOUND),
               ver(**BOUND, independent=True, verifier_kind=kind, verifier="local/M", tests_executed=5))
    assert s["ratio"] == 0.0
    assert s["by_evidence"]["self_review"] == 3.0


def test_acceptance_and_verification_naming_an_unrecorded_attempt_are_unattributed():
    s = strict(reg(), att(),
               acc(attempt_id="zz", job_id="jj", artifact_id="x", artifact_fingerprint="f1"),
               ver(attempt_id="zz", job_id="jj", artifact_id="x", artifact_fingerprint="f1",
                   independent=True, verifier_kind="machine", verifier="ci", tests_executed=5))
    assert s["ratio"] == 0.0
    assert s["by_evidence"]["unattributed"] == 3.0


def test_job_only_attempt_with_acceptance_and_verification_naming_the_same_job_earns_full_credit():
    s = strict(reg(), att(a=None),
               acc(job_id="j1", artifact_id="x", artifact_fingerprint="f1"),
               ver(job_id="j1", artifact_id="x", artifact_fingerprint="f1",
                   independent=True, verifier_kind="machine", verifier="ci", tests_executed=5))
    assert s["ratio"] == 1.0
    assert s["by_evidence"]["independent_check"] == 3.0


def test_accepted_by_model_in_another_spelling_still_counts_as_accepter_unknown():
    s = strict(reg(), att(model="Local/Author"), acc(**BOUND, accepted_by_model="author"), good())
    assert s["ratio"] == 1.0
    assert s["by_evidence"]["independent_check"] == 3.0
    assert s["accepter_unknown_weight"] == 3.0


def test_an_old_ledger_without_the_new_fields_stays_measurable_but_earns_no_strict_credit():
    events = [
        {"event_type": "task_registered", "task_id": "t", "estimated_effort_weight": 3},
        {"event_type": "attempt_recorded", "task_id": "t", "local": True, "process_status": "succeeded"},
        {"event_type": "acceptance_recorded", "task_id": "t", "final_acceptance": "accepted", "accepted_fraction": 1.0},
        {"event_type": "verification_observed", "task_id": "t", "verification": "passed"},
    ]
    s = c.summarize(events)
    assert s["coverage"]["independently_verified_coverage"]["ratio"] == 1.0
    strict = s["coverage"]["strictly_verified_coverage"]
    assert strict["measurable"] is True and strict["ratio"] == 0.0
    assert strict["by_evidence"]["unattributed"] == 3.0 and sum(strict["by_evidence"].values()) == 3.0


def test_strict_coverage_is_not_measurable_without_weight():
    s = strict(reg(w=None), att(), acc(**BOUND))
    assert (s["measurable"], s["ratio"], s["verified_accepted_weight"], s["by_evidence"], s["accepter_unknown_weight"]) == (False, None, None, None, None)


def test_strict_coverage_is_not_measurable_without_any_acceptance():
    s = strict(reg(), att())
    assert (s["measurable"], s["ratio"], s["by_evidence"], s["total_accepted_weight"]) == (False, None, None, 0.0)


def test_verified_local_weight_counts_only_the_locally_attributed_work():
    s = strict(reg(t="t1"), att(t="t1"), acc(t="t1", **BOUND), good(t="t1"),
               reg(t="t2"), att(t="t2", local=False), acc(t="t2", **BOUND), good(t="t2"))
    assert s["measurable"] is True
    assert s["total_accepted_weight"] == 6.0 and s["verified_accepted_weight"] == 6.0 and s["ratio"] == 1.0
    assert s["verified_local_weight"] == 3.0        # the frontier task's proof earns no LOCAL strict credit


@pytest.mark.parametrize("proof", [[], [good()]])
def test_by_evidence_always_has_all_nine_classes_and_sums_to_the_accepted_weight(proof):
    s = strict(reg(), att(), acc(**BOUND), *proof)
    by_evidence = s["by_evidence"]
    assert tuple(by_evidence) == tuple(c.EVIDENCE) and len(by_evidence) == 9
    assert round(sum(by_evidence.values()), 6) == s["total_accepted_weight"] == 3.0


def test_a_replayed_evidence_ref_leaves_the_second_part_without_any_class():
    # two accepted parts of one attempt; the second review reuses the ref of the first and names everything
    s = strict(reg(), att(),
               acc(attempt_id="a1", job_id="j1", artifact_id="x", artifact_fingerprint="f1", accepted_fraction=0.5),
               acc(attempt_id="a1", job_id="j1", artifact_id="y", artifact_fingerprint="f2", accepted_fraction=0.5),
               ver(artifact_id="x", artifact_fingerprint="f1", attempt_id="a1", job_id="j1", evidence_ref="run1",
                   independent=True, verifier_kind="machine", verifier="ci", tests_executed=5),
               ver(artifact_id="y", artifact_fingerprint="f2", attempt_id="a1", job_id="j1", evidence_ref="run1",
                   independent=True, verifier_kind="machine", verifier="ci", tests_executed=5))
    assert s["total_accepted_weight"] == 3.0 and s["ratio"] == 0.5
    assert s["by_evidence"]["independent_check"] == 1.5   # the first part is complete proof
    assert s["by_evidence"]["none"] == 1.5                # the replayed ref earns the second part no class at all
    assert s["by_evidence"]["unattributed"] == 0.0


def test_a_pass_that_names_nothing_earns_no_class_in_a_task_with_two_accepted_parts():
    # the unambiguous-history rule needs one attempt AND one acceptance; two accepted parts leave it unambiguous nowhere
    s = strict(reg(), att(),
               acc(attempt_id="a1", job_id="j1", artifact_id="x", artifact_fingerprint="f1", accepted_fraction=0.5),
               acc(attempt_id="a1", job_id="j1", artifact_id="y", artifact_fingerprint="f2", accepted_fraction=0.5),
               ver(independent=True, verifier_kind="machine", verifier="ci", tests_executed=5))
    assert s["measurable"] is True
    assert s["total_accepted_weight"] == 3.0 and s["ratio"] == 0.0
    assert s["by_evidence"]["none"] == 3.0 and s["by_evidence"]["unattributed"] == 0.0


def test_a_verifier_kind_the_program_refuses_to_write_is_unattributed():
    # an old or foreign ledger file may carry it: summarize must read it and count nothing strict
    s = strict(reg(), att(), acc(**BOUND),
               ver(**BOUND, independent=True, verifier_kind="robot", verifier="ci", tests_executed=5))
    assert s["measurable"] is True
    assert s["ratio"] == 0.0 and s["verified_accepted_weight"] == 0.0
    assert s["by_evidence"]["unattributed"] == 3.0 and round(sum(s["by_evidence"].values()), 6) == 3.0


# --------------------------------------------------------------------------- malformed counts and withdrawn credit


@pytest.mark.parametrize("field", ["tests_executed", "checks_skipped"])
@pytest.mark.parametrize("bad", ["0", "2", -1, True, []])
def test_malformed_count_on_a_passing_result_is_inconclusive(field, bad):
    # an old or foreign file may carry a count the write-time check would have refused: it counts as nothing proved
    event = good()
    event[field] = bad
    s = strict(reg(), att(), acc(**BOUND), event)
    assert s["measurable"] is True
    assert s["ratio"] == 0.0 and s["verified_accepted_weight"] == 0.0
    assert s["by_evidence"]["inconclusive"] == 3.0


@pytest.mark.parametrize("field", ["tests_executed", "checks_skipped"])
def test_null_count_still_earns_full_credit(field):
    event = good()
    event[field] = None
    s = strict(reg(), att(), acc(**BOUND), event)
    assert s["ratio"] == 1.0
    assert s["by_evidence"]["independent_check"] == 3.0


def test_a_later_blocked_result_of_another_verifier_withdraws_strict_credit():
    s = strict(reg(), att(), acc(**BOUND), good(),
               ver("blocked", **BOUND, verifier_kind="machine", verifier="other-ci"))
    assert s["measurable"] is True
    assert s["ratio"] == 0.0 and s["verified_accepted_weight"] == 0.0
    assert s["by_evidence"]["inconclusive"] == 3.0


def test_the_same_results_in_the_other_order_keep_full_credit():
    s = strict(reg(), att(), acc(**BOUND),
               ver("blocked", **BOUND, verifier_kind="machine", verifier="other-ci"), good())
    assert s["ratio"] == 1.0
    assert s["by_evidence"]["independent_check"] == 3.0


def test_lead_takeover_earns_no_strict_local_weight_although_its_evidence_is_an_independent_check():
    # a purely local taken-over task credits nothing at all, so strict coverage is not measurable there;
    # a declared mixed share keeps part of the weight accepted, and that part must earn no LOCAL strict credit
    s = strict(reg(), att(), acc(**BOUND, attribution_kind="mixed", local_share=0.5), good(),
               {"event_type": "lead_takeover", "task_id": "t", "takeover_reason": "stale migration"})
    assert s["measurable"] is True
    assert s["by_evidence"]["independent_check"] == 1.5      # the evidence is an independent check
    assert s["total_accepted_weight"] == 1.5
    assert s["verified_local_weight"] == 0.0                 # ... and the lead did that work


# --------------------------------------------------------------------------- Revision 2.8A.1: persistent failures, identity, and Phase C

A_VER = dict(verifier_kind="machine", verifier="verifier-A", independent=True)
B_VER = dict(verifier_kind="machine", verifier="verifier-B", independent=True)


@pytest.mark.parametrize("intervening", [
    ver("passed", **BOUND, **A_VER, tests_executed=0),
    ver("partial", **BOUND, **A_VER),
    ver("passed", **BOUND, **A_VER, tests_executed=5, checks_skipped=1),
    ver("blocked", **BOUND, **A_VER),
    ver("not_run", **BOUND, **A_VER),
    ver("passed", attempt_id="a1", job_id="j1", artifact_id="x", **A_VER, tests_executed=5),
    ver("passed", **BOUND, verifier_kind="machine", verifier="verifier-A", independent=False, tests_executed=5),
    ver("passed", **BOUND, verifier_kind="machine", verifier="verifier-A", tests_executed=5),
    ver("passed", **BOUND, **A_VER, tests_executed="5"),
    ver("passed", **BOUND, **A_VER, tests_executed=5, verification_category="unit_testing", checks_skipped=1),
])
def test_defect1_unresolved_failure_is_not_erased_by_insufficient_evidence_even_if_another_verifier_passes(intervening):
    s = strict(reg(), att(), acc(**BOUND, accepted_by="lead"),
               ver("failed", **BOUND, **A_VER),
               intervening,
               ver("passed", **BOUND, **B_VER, tests_executed=5))
    assert s["measurable"] is True
    assert s["ratio"] == 0.0
    assert s["verified_accepted_weight"] == 0.0
    assert s["by_evidence"]["failed"] == 3.0


def test_defect1_tests_failed_requires_positive_tests_executed_to_clear():
    s_no_count = strict(reg(), att(), acc(**BOUND, accepted_by="lead"),
                        ver("tests_failed", **BOUND, **A_VER),
                        ver("passed", **BOUND, **A_VER, tests_executed=None),
                        ver("passed", **BOUND, **B_VER, tests_executed=5))
    assert s_no_count["ratio"] == 0.0 and s_no_count["by_evidence"]["failed"] == 3.0

    s_recovered = strict(reg(), att(), acc(**BOUND, accepted_by="lead"),
                         ver("tests_failed", **BOUND, **A_VER),
                         ver("passed", **BOUND, **A_VER, tests_executed=5),
                         ver("passed", **BOUND, **B_VER, tests_executed=5))
    assert s_recovered["ratio"] == 1.0 and s_recovered["by_evidence"]["independent_check"] == 3.0


def test_defect1_valid_recovery_by_same_verifier_restores_strict_credit():
    s = strict(reg(), att(), acc(**BOUND, accepted_by="lead"),
               ver("failed", **BOUND, **A_VER),
               ver("passed", **BOUND, **A_VER, tests_executed=5))
    assert s["ratio"] == 1.0 and s["by_evidence"]["independent_check"] == 3.0


def test_defect2_contradictory_execution_identifiers_earn_no_strict_credit():
    # Acceptance names attempt_id only; verification adds conflicting job_id
    s1 = strict(reg(), att("a", "j"),
                acc(attempt_id="a", artifact_id="x", artifact_fingerprint="f1", accepted_by="lead"),
                ver("passed", attempt_id="a", job_id="other_j", artifact_id="x", artifact_fingerprint="f1", **A_VER, tests_executed=5))
    assert s1["ratio"] == 0.0 and s1["verified_accepted_weight"] == 0.0
    assert s1["by_evidence"]["none"] == 3.0

    # Reciprocal: acceptance names job_id only; verification adds conflicting attempt_id
    s2 = strict(reg(), att("a", "j"),
                acc(job_id="j", artifact_id="x", artifact_fingerprint="f1", accepted_by="lead"),
                ver("passed", attempt_id="other_a", job_id="j", artifact_id="x", artifact_fingerprint="f1", **A_VER, tests_executed=5))
    assert s2["ratio"] == 0.0 and s2["verified_accepted_weight"] == 0.0
    assert s2["by_evidence"]["none"] == 3.0

    # Legacy _verified does not recover omitted job_id, so a contradictory failure withdraws legacy credit
    # and strict never exceeds legacy (fail-closed invariant).
    s3 = strict(reg(), att("a", "j"),
                acc(attempt_id="a", artifact_id="x", artifact_fingerprint="f1", accepted_by="lead"),
                ver("passed", attempt_id="a", job_id="j", artifact_id="x", artifact_fingerprint="f1", **A_VER, tests_executed=5),
                ver("failed", attempt_id="a", job_id="other_j", artifact_id="x", artifact_fingerprint="f1", **B_VER))
    assert s3["ratio"] == 0.0 and s3["by_evidence"]["inconclusive"] == 3.0


def test_defect2_legitimate_partial_bindings_recover_unambiguous_attempt_identity():
    s1 = strict(reg(), att("a", "j"),
                acc(attempt_id="a", artifact_id="x", artifact_fingerprint="f1", accepted_by="lead"),
                ver("passed", job_id="j", artifact_id="x", artifact_fingerprint="f1", **A_VER, tests_executed=5))
    assert s1["ratio"] == 1.0 and s1["by_evidence"]["independent_check"] == 3.0

    s2 = strict(reg(), att("a", "j"),
                acc(job_id="j", artifact_id="x", artifact_fingerprint="f1", accepted_by="lead"),
                ver("passed", attempt_id="a", artifact_id="x", artifact_fingerprint="f1", **A_VER, tests_executed=5))
    assert s2["ratio"] == 1.0 and s2["by_evidence"]["independent_check"] == 3.0


def test_defect2_ambiguous_multi_attempt_binding_earns_no_strict_credit():
    s = strict(reg(), att("a", "j1"), att("a", "j2"),
               acc(attempt_id="a", artifact_id="x", artifact_fingerprint="f1", accepted_by="lead"),
               ver("passed", attempt_id="a", job_id="j1", artifact_id="x", artifact_fingerprint="f1", **A_VER, tests_executed=5))
    assert s["ratio"] == 0.0 and s["by_evidence"]["unattributed"] == 3.0


def test_phase_c_cross_task_evidence_ref_reuse_denied_strict_credit():
    b2 = dict(attempt_id="a2", job_id="j2", artifact_id="y", artifact_fingerprint="f2")
    s = c.summarize([
        reg("t1", 3), att("a1", "j1", "t1"), acc("t1", **BOUND, accepted_by="lead"),
        ver("passed", "t1", **BOUND, evidence_ref="shared-ref", **A_VER, tests_executed=5),
        reg("t2", 3), att("a2", "j2", "t2"), acc("t2", **b2, accepted_by="lead"),
        ver("passed", "t2", **b2, evidence_ref="shared-ref", **A_VER, tests_executed=5),
    ])
    sv = s["coverage"]["strictly_verified_coverage"]
    assert sv["ratio"] == 0.5
    assert sv["by_evidence"]["independent_check"] == 3.0
    assert sv["by_evidence"]["none"] == 3.0
    assert any(f["code"] == "cross_task_evidence_replayed" for f in sv["integrity_findings"])


@pytest.mark.parametrize("fp2", ["f1", "f2"])
def test_phase_c_duplicate_acceptance_id_with_conflicting_artifact_denied_strict_credit(fp2):
    s = strict(reg(), att(),
               acc(acceptance_id="aid1", attempt_id="a1", job_id="j1", artifact_id="x", artifact_fingerprint="f1", accepted_by="lead"),
               acc(acceptance_id="aid1", attempt_id="a1", job_id="j1", artifact_id="y", artifact_fingerprint=fp2, accepted_by="lead"),
               ver("passed", attempt_id="a1", job_id="j1", artifact_id="x", artifact_fingerprint="f1", **A_VER, tests_executed=5),
               ver("passed", attempt_id="a1", job_id="j1", artifact_id="y", artifact_fingerprint=fp2, **B_VER, tests_executed=5))
    assert s["ratio"] == 0.0
    assert s["independently_accepted_weight"] == 0.0
    assert s["strictly_verified_and_independently_accepted_ratio"] == 0.0
    assert any(f["code"] == "duplicate_acceptance_id_conflict" for f in s["integrity_findings"])


@pytest.mark.parametrize("status", ["failed", "timed_out", "cancelled", "blocked", "unknown"])
def test_phase_c_non_succeeded_attempt_cannot_earn_strict_credit(status):
    s = strict(reg(), att(process_status=status), acc(**BOUND, accepted_by="lead"), good())
    assert s["ratio"] == 0.0
    assert s["verified_local_weight"] == 0.0
    assert s["non_succeeded_attempt_accepted_weight"] == 3.0
    assert s["strictly_verified_and_independently_accepted_ratio"] == 0.0
    assert any(f["code"] == "non_succeeded_attempt_accepted" for f in s["integrity_findings"])


@pytest.mark.parametrize("extra", [
    {"verification_category": "unit_testing", "tests_executed": None},
    {"verification_category": "integration_testing"},
    {"check_kind": "test_suite"},
    {"tests_required": True, "tests_executed": None},
])
def test_phase_c_test_verification_without_executed_tests_is_inconclusive(extra):
    event = good()
    event.pop("tests_executed", None)
    event.update(extra)
    s = strict(reg(), att(), acc(**BOUND, accepted_by="lead"), event)
    assert s["ratio"] == 0.0
    assert s["by_evidence"]["inconclusive"] == 3.0


def test_phase_c_distinguishes_checks_with_and_without_test_counts_and_independent_acceptance():
    s = strict(
        reg("t1", 2), att("a1", "j1", "t1", model="local/author"),
        acc("t1", attempt_id="a1", job_id="j1", artifact_id="x", artifact_fingerprint="f1", accepted_by="lead"),
        ver("passed", "t1", attempt_id="a1", job_id="j1", artifact_id="x", artifact_fingerprint="f1", **A_VER, tests_executed=4),
        reg("t2", 2), att("a2", "j2", "t2", model="local/author"),
        acc("t2", attempt_id="a2", job_id="j2", artifact_id="y", artifact_fingerprint="f2", accepted_by="lead"),
        ver("passed", "t2", attempt_id="a2", job_id="j2", artifact_id="y", artifact_fingerprint="f2", **A_VER, verification_category="static_inspection"),
        reg("t3", 2), att("a3", "j3", "t3", model="local/author"),
        acc("t3", attempt_id="a3", job_id="j3", artifact_id="z", artifact_fingerprint="f3", accepted_by_model="author"),
        ver("passed", "t3", attempt_id="a3", job_id="j3", artifact_id="z", artifact_fingerprint="f3", **A_VER, tests_executed=2),
    )
    assert s["total_accepted_weight"] == 6.0
    assert s["verified_accepted_weight"] == 6.0
    assert s["verified_with_executed_tests_weight"] == 4.0
    assert s["verified_without_test_count_weight"] == 2.0
    assert s["independently_accepted_weight"] == 4.0
    assert s["self_accepted_weight"] == 2.0
    assert s["accepter_unknown_weight"] == 2.0
    assert s["strictly_verified_and_independently_accepted_weight"] == 4.0


def test_phase_c_ambiguous_empty_binding_replay_records_finding():
    s = strict(reg(), att(), acc(**BOUND, accepted_by="lead"),
               ver("passed", **BOUND, evidence_ref="e1", **A_VER, tests_executed=5),
               ver("passed", evidence_ref="e1", **A_VER, tests_executed=5))
    assert any(f["code"] == "ambiguous_evidence_replay" for f in s["integrity_findings"])


def test_phase_c_render_reports_include_strict_acceptance_and_test_count_split():
    summary = c.summarize([reg(), att(), acc(**BOUND, accepted_by="lead"), good()])
    md = c.render_markdown(summary)
    cli_txt = c.render_cli(summary)
    assert "strictly verified & independently accepted" in md
    assert "with executed tests" in md and "without test count" in md
    assert "independently accepted" in cli_txt and "with executed tests" in cli_txt


# --------------------------------------------------------------------------- Revision 2.8A.2: Defects A & B


@pytest.mark.parametrize("fail_seq,pass_extra,want_ratio,want_class", [
    ([("tests_failed", {"tests_executed": 1})], {}, 0.0, "failed"),
    ([("tests_failed", {"tests_executed": 1}), ("failed", {})], {}, 0.0, "failed"),
    ([("failed", {}), ("tests_failed", {"tests_executed": 1})], {}, 0.0, "failed"),
    ([("failed", {"verification_category": "tests", "tests_executed": 2})], {}, 0.0, "failed"),
    ([("failed", {"verification_category": "unit_testing"}), ("failed", {})], {}, 0.0, "failed"),
    ([("failed", {"check_kind": "test_suite"}), ("failed", {})], {}, 0.0, "failed"),
    ([("failed", {"verification_category": "static_inspection", "check_kind": "tests"})], {}, 0.0, "failed"),
    ([("failed", {"tests_required": True}), ("failed", {})], {}, 0.0, "failed"),
    ([("tests_failed", {"tests_executed": 1}), ("failed", {})], {"tests_executed": 0}, 0.0, "failed"),
    ([("tests_failed", {"tests_executed": 1}), ("failed", {})], {"tests_executed": 4}, 1.0, "independent_check"),
    ([("failed", {"verification_category": "tests", "tests_executed": 2}), ("failed", {})], {"tests_executed": 3}, 1.0, "independent_check"),
    ([("failed", {"tests_required": True})], {"tests_executed": 1}, 1.0, "independent_check"),
    ([("failed", {"verification_category": "static_inspection"})], {"verification_category": "static_inspection"}, 1.0, "independent_check"),
])
def test_defect_a_monotonic_failure_obligation(fail_seq, pass_extra, want_ratio, want_class):
    evs = [reg(), att(), acc(**BOUND, accepted_by="lead")]
    for verdict, extra in fail_seq:
        evs.append(ver(verdict, **BOUND, **A_VER, **extra))
    evs.append(ver("passed", **BOUND, **A_VER, **pass_extra))
    s = strict(*evs)
    assert s["ratio"] == want_ratio
    assert s["by_evidence"][want_class] == 3.0


def test_defect_a_different_verifier_and_different_artifact_do_not_weaken_or_clear():
    s = strict(
        reg(), att(), acc(**BOUND, accepted_by="lead"),
        ver("tests_failed", **BOUND, **A_VER, tests_executed=1),
        ver("failed", **BOUND, **A_VER),
        ver("passed", **BOUND, **B_VER, tests_executed=10),
        ver("passed", attempt_id="a1", job_id="j1", artifact_id="x", artifact_fingerprint="other_fp", **A_VER, tests_executed=10),
    )
    assert s["ratio"] == 0.0
    assert s["by_evidence"]["failed"] == 3.0


def test_defect_b_missing_or_contradictory_execution_binding_denies_independent_acceptance():
    for bad_acc in (
        acc(attempt_id="missing_a", job_id="missing_j", artifact_id="x", artifact_fingerprint="f1", accepted_by="lead"),
        acc(attempt_id="a1", job_id="wrong_j", artifact_id="x", artifact_fingerprint="f1", accepted_by="lead"),
        # Even when explicit author is supplied, unresolved execution binding must still deny independent acceptance.
        acc(attempt_id="missing_a", job_id="missing_j", artifact_id="x", artifact_fingerprint="f1",
            author="local/author", model="local/author", accepted_by="lead"),
    ):
        s = strict(reg(), att(), bad_acc)
        assert s["ratio"] == 0.0
        assert s["independently_accepted_weight"] == 0.0
        assert s["unresolved_execution_binding_weight"] == 3.0
        assert any(f["code"] == "unresolved_execution_binding" for f in s["integrity_findings"])


def test_defect_b_unknown_author_and_unknown_accepter_and_self_acceptance():
    # Unknown author on worker attempt
    s_no_author = strict(reg(), att(model=None), acc(**BOUND, accepted_by="lead"))
    assert s_no_author["independently_accepted_weight"] == 0.0
    assert s_no_author["unknown_author_weight"] == 3.0
    assert any(f["code"] == "unknown_author_for_acceptance" for f in s_no_author["integrity_findings"])

    # Unknown accepter with known author
    s_no_acc = strict(reg(), att(), acc(**BOUND))
    assert s_no_acc["independently_accepted_weight"] == 0.0
    assert s_no_acc["unknown_accepter_weight"] == 3.0
    assert s_no_acc["accepter_unknown_weight"] == 3.0

    # Same-model acceptance under alternate spelling
    s_self = strict(reg(), att(model="pi-local/qwen4"), acc(**BOUND, accepted_by="Qwen4"))
    assert s_self["independently_accepted_weight"] == 0.0
    assert s_self["self_accepted_weight"] == 3.0
    assert s_self["accepter_unknown_weight"] == 3.0


def test_defect_b_failed_execution_valid_recovery_and_non_worker_acceptance():
    # Failed execution
    s_fail = strict(reg(), att(process_status="failed", model="local/author"), acc(**BOUND, accepted_by="lead"))
    assert s_fail["independently_accepted_weight"] == 0.0
    assert s_fail["non_succeeded_attempt_accepted_weight"] == 3.0

    # Valid independent acceptance (with and without verification)
    s_ok = strict(reg(), att(model="local/author"), acc(**BOUND, accepted_by="lead"))
    assert s_ok["independently_accepted_weight"] == 3.0
    assert s_ok["ratio"] == 0.0

    # Valid partial identity recovery (job_id omitted)
    s_part = strict(reg(), att(model="local/author"), acc(attempt_id="a1", artifact_id="x", artifact_fingerprint="f1", accepted_by="lead"))
    assert s_part["independently_accepted_weight"] == 3.0

    # Legitimate non-worker human acceptance
    s_human = strict(
        reg(),
        acc(artifact_id="doc.md", artifact_fingerprint="fp-doc", attribution_kind="frontier",
            provider="human", model="alice", author="alice", accepted_by="bob"),
    )
    assert s_human["independently_accepted_weight"] == 3.0
    assert s_human["unknown_author_weight"] == 0.0
    assert s_human["unresolved_execution_binding_weight"] == 0.0

    # Non-worker without author denied
    s_human_no_author = strict(
        reg(),
        acc(artifact_id="doc.md", artifact_fingerprint="fp-doc", attribution_kind="frontier", accepted_by="bob"),
    )
    assert s_human_no_author["independently_accepted_weight"] == 0.0
    assert s_human_no_author["unknown_author_weight"] == 3.0

    # Non-worker self-acceptance denied
    s_human_self = strict(
        reg(),
        acc(artifact_id="doc.md", artifact_fingerprint="fp-doc", attribution_kind="frontier",
            author="alice", accepted_by="Alice"),
    )
    assert s_human_self["independently_accepted_weight"] == 0.0
    assert s_human_self["self_accepted_weight"] == 3.0


def test_defect_b_fingerprint_recovered_failed_attempt_denies_independent_acceptance():
    s = strict(
        reg(),
        att(process_status="failed", model="local/author", generated_artifacts=["x"], artifact_fingerprints={"x": "f1"}),
        acc(artifact_id="x", artifact_fingerprint="f1", accepted_by="lead"),
    )
    assert s["ratio"] == 0.0
    assert s["independently_accepted_weight"] == 0.0
    assert s["non_succeeded_attempt_accepted_weight"] == 3.0
    assert any(f["code"] == "non_succeeded_attempt_accepted" for f in s["integrity_findings"])


# --------------------------------------------------------------------------- v0.5.0-alpha.3: Independent audit fixes


def test_alpha3_finding_a_human_author_cannot_verify_own_work():
    s_self = strict(
        reg(),
        att(model="local/maker", author="alex", generated_artifacts=["out.py"], artifact_fingerprints={"out.py": "fp1"}),
        acc(attempt_id="a1", job_id="j1", artifact_id="out.py", artifact_fingerprint="fp1", accepted_by="lead"),
        ver("passed", attempt_id="a1", job_id="j1", artifact_id="out.py", artifact_fingerprint="fp1",
            verifier_kind="human", verifier="Alex", independent=True),
    )
    assert s_self["ratio"] == 0.0
    assert s_self["by_evidence"]["self_review"] == 3.0
    assert s_self["strictly_verified_and_independently_accepted_weight"] == 0.0

    # authored_by on attempt and acceptance must also be checked
    s_authored_by = strict(
        reg(),
        att(model="local/maker", authored_by="casey"),
        acc(**BOUND, accepted_by="lead"),
        ver("passed", **BOUND, verifier_kind="human", verifier="casey", independent=True),
    )
    assert s_authored_by["ratio"] == 0.0
    assert s_authored_by["by_evidence"]["self_review"] == 3.0

    # Distinct human reviewer still earns independent_review
    s_other = strict(
        reg(),
        att(model="local/maker", author="sam"),
        acc(**BOUND, accepted_by="lead"),
        ver("passed", **BOUND, verifier_kind="human", verifier="alex", independent=True),
    )
    assert s_other["ratio"] == 1.0
    assert s_other["by_evidence"]["independent_review"] == 3.0
    assert s_other["strictly_verified_and_independently_accepted_weight"] == 3.0


def test_alpha3_finding_b_acceptance_model_cannot_conceal_worker_self_review():
    s = strict(
        reg(),
        att(model="local/maker", generated_artifacts=["out.py"], artifact_fingerprints={"out.py": "fp1"}),
        acc(attempt_id="a1", job_id="j1", artifact_id="out.py", artifact_fingerprint="fp1",
            model="other", accepted_by="lead"),
        ver("passed", attempt_id="a1", job_id="j1", artifact_id="out.py", artifact_fingerprint="fp1",
            verifier_kind="model", verifier="maker", verifier_model="local/maker", independent=True),
    )
    assert s["ratio"] == 0.0
    assert s["by_evidence"]["self_review"] == 3.0
    assert s["strictly_verified_and_independently_accepted_weight"] == 0.0

    # Acceptance self-acceptance check must also see recorded attempt model despite acceptance model override
    s_acc = strict(
        reg(),
        att(model="local/maker"),
        acc(**BOUND, model="other", accepted_by="Maker"),
    )
    assert s_acc["independently_accepted_weight"] == 0.0
    assert s_acc["self_accepted_weight"] == 3.0


def test_alpha3_finding_c_contradictory_recorded_artifact_fingerprint_denied():
    s = strict(
        reg(),
        att(model="local/maker", generated_artifacts=["out.py"], artifact_fingerprints={"out.py": "fp1"}),
        acc(attempt_id="a1", job_id="j1", artifact_id="out.py", artifact_fingerprint="fp2", accepted_by="lead"),
        ver("passed", attempt_id="a1", job_id="j1", artifact_id="out.py", artifact_fingerprint="fp2", **A_VER, tests_executed=3),
    )
    assert s["ratio"] == 0.0
    assert s["independently_accepted_weight"] == 0.0
    assert s["strictly_verified_and_independently_accepted_weight"] == 0.0
    assert any(f["code"] == "artifact_fingerprint_contradiction" for f in s["integrity_findings"])

    # Historical attempt without artifact_fingerprints remains conservatively accepted
    s_legacy = strict(
        reg(),
        att(model="local/maker"),
        acc(attempt_id="a1", job_id="j1", artifact_id="out.py", artifact_fingerprint="fp2", accepted_by="lead"),
        ver("passed", attempt_id="a1", job_id="j1", artifact_id="out.py", artifact_fingerprint="fp2", **A_VER, tests_executed=3),
    )
    assert s_legacy["ratio"] == 1.0
    assert s_legacy["independently_accepted_weight"] == 3.0


def test_alpha3_b3_all_ten_execution_binding_controls():
    no_ids = lambda **kw: acc(artifact_id="out.py", artifact_fingerprint="fp1", accepted_by="lead", **kw)
    mk_att = lambda aid, jid, status="succeeded", fp="fp1", art="out.py": att(
        aid, jid, model="local/maker", process_status=status,
        generated_artifacts=[art], artifact_fingerprints={art: fp},
    )

    # 1. One succeeded matching attempt (unique fingerprint recovery)
    s1 = strict(reg(), mk_att("a1", "j1", "succeeded"), no_ids(author="local/maker"))
    assert s1["independently_accepted_weight"] == 3.0

    # 2. One failed matching attempt
    s2 = strict(reg(), mk_att("a1", "j1", "failed"), no_ids(author="local/maker"))
    assert s2["independently_accepted_weight"] == 0.0
    assert s2["non_succeeded_attempt_accepted_weight"] == 3.0

    # 3. Two failed matching attempts (Finding D)
    s3 = strict(reg(), mk_att("a1", "j1", "failed"), mk_att("a2", "j2", "failed"), no_ids(author="local/maker"))
    assert s3["independently_accepted_weight"] == 0.0
    assert s3["unresolved_execution_binding_weight"] == 3.0
    assert any(f["code"] == "ambiguous_execution_binding" for f in s3["integrity_findings"])

    # 4. One succeeded and one failed matching attempt
    s4 = strict(reg(), mk_att("a1", "j1", "succeeded"), mk_att("a2", "j2", "failed"), no_ids(author="local/maker"))
    assert s4["independently_accepted_weight"] == 0.0
    assert s4["unresolved_execution_binding_weight"] == 3.0

    # 5. Two succeeded matching attempts
    s5 = strict(reg(), mk_att("a1", "j1", "succeeded"), mk_att("a2", "j2", "succeeded"), no_ids(author="local/maker"))
    assert s5["independently_accepted_weight"] == 0.0
    assert s5["unresolved_execution_binding_weight"] == 3.0

    # 6. Missing execution identifiers (artifact name matches worker, fingerprint differs)
    s6 = strict(reg(), mk_att("a1", "j1", "succeeded", fp="fp1"),
                acc(artifact_id="out.py", artifact_fingerprint="fp2", attribution_kind="frontier",
                    provider="human", author="alex", accepted_by="lead"))
    assert s6["independently_accepted_weight"] == 0.0
    assert s6["unresolved_execution_binding_weight"] == 3.0

    # 7. Contradictory execution identifiers
    s7 = strict(reg(), mk_att("a1", "j1", "succeeded"),
                acc(attempt_id="a1", job_id="j2", artifact_id="out.py", artifact_fingerprint="fp1", accepted_by="lead"))
    assert s7["independently_accepted_weight"] == 0.0
    assert s7["unresolved_execution_binding_weight"] == 3.0

    # 8. Genuine independent non-worker work on a task that also has a worker attempt
    s8 = strict(reg(), mk_att("a1", "j1", "succeeded"),
                acc(artifact_id="notes.md", artifact_fingerprint="fp-notes",
                    attribution_kind="frontier", provider="human", author="alex", accepted_by="lead"))
    assert s8["independently_accepted_weight"] == 3.0
    assert s8["ratio"] == 0.0

    # 9. Genuine human-authored task with no worker attempts
    s9 = strict(reg(),
                acc(artifact_id="spec.md", artifact_fingerprint="fp-spec",
                    attribution_kind="frontier", author="alex", accepted_by="lead"))
    assert s9["independently_accepted_weight"] == 3.0
    assert s9["ratio"] == 0.0

    # 10. Explicitly superseded artifact bound unambiguously to new attempt & fingerprint
    s10 = strict(
        reg(),
        mk_att("a1", "j1", "succeeded", fp="fp1"),
        acc(acceptance_id="acc1", attempt_id="a1", job_id="j1", artifact_id="out.py", artifact_fingerprint="fp1", accepted_by="lead"),
        ver("passed", attempt_id="a1", job_id="j1", artifact_id="out.py", artifact_fingerprint="fp1", **A_VER, tests_executed=3),
        {"event_type": "artifact_superseded", "task_id": "t", "superseded_acceptance_id": "acc1"},
        mk_att("a2", "j2", "succeeded", fp="fp2"),
        acc(acceptance_id="acc2", attempt_id="a2", job_id="j2", artifact_id="out.py", artifact_fingerprint="fp2", accepted_by="lead"),
        ver("passed", attempt_id="a2", job_id="j2", artifact_id="out.py", artifact_fingerprint="fp2", **A_VER, tests_executed=4),
    )
    assert s10["ratio"] == 1.0
    assert s10["independently_accepted_weight"] == 3.0
    assert s10["strictly_verified_and_independently_accepted_weight"] == 3.0


def test_alpha3_b4_locality_conflict_and_acceptance_before_attempt():
    # Locality conflict between attempt (local=True) and acceptance (local=False)
    s_loc = strict(
        reg(),
        att(model="local/maker", local=True, generated_artifacts=["out.py"], artifact_fingerprints={"out.py": "fp1"}),
        acc(attempt_id="a1", job_id="j1", artifact_id="out.py", artifact_fingerprint="fp1",
            local=False, accepted_by="lead"),
        ver("passed", attempt_id="a1", job_id="j1", artifact_id="out.py", artifact_fingerprint="fp1", **A_VER, tests_executed=3),
    )
    assert s_loc["ratio"] == 0.0
    assert s_loc["independently_accepted_weight"] == 0.0
    assert s_loc["strictly_verified_and_independently_accepted_weight"] == 0.0
    assert any(f["code"] == "locality_conflict" for f in s_loc["integrity_findings"])

    # Acceptance recorded BEFORE the attempt it names (must NOT be upgraded by future attempt)
    s_order = strict(
        reg(),
        acc(attempt_id="a1", job_id="j1", artifact_id="out.py", artifact_fingerprint="fp1", accepted_by="lead"),
        att(model="local/maker", local=True, generated_artifacts=["out.py"], artifact_fingerprints={"out.py": "fp1"}),
        ver("passed", attempt_id="a1", job_id="j1", artifact_id="out.py", artifact_fingerprint="fp1", **A_VER, tests_executed=3),
    )
    assert s_order["ratio"] == 0.0
    assert s_order["independently_accepted_weight"] == 0.0
    assert s_order["strictly_verified_and_independently_accepted_weight"] == 0.0
    assert any(f["code"] == "unresolved_execution_binding" for f in s_order["integrity_findings"])


# --------------------------------------------------------------------------- Legacy singular artifact_fingerprint compatibility


def test_singular_artifact_fingerprint_preserves_legacy_alpha2_and_strict_checks(tmp_path):
    # Exact compatibility case: singular artifact_fingerprint only, self-review.
    events = [
        {"event_type": "task_registered", "task_id": "t", "eligibility": "eligible", "estimated_effort_weight": 1},
        {"event_type": "attempt_recorded", "task_id": "t", "attempt_id": "a", "job_id": "j",
         "model": "maker", "local": True, "process_status": "succeeded", "artifact_fingerprint": "fp1"},
        {"event_type": "acceptance_recorded", "task_id": "t", "artifact_id": "x",
         "artifact_fingerprint": "fp1", "accepted_by": "lead", "accepted_fraction": 1.0, "final_acceptance": "accepted"},
        {"event_type": "verification_observed", "task_id": "t", "artifact_id": "x",
         "artifact_fingerprint": "fp1", "verifier_kind": "model", "verifier_model": "maker",
         "independent": True, "verification": "passed", "attempt_id": "a", "job_id": "j"},
    ]
    for ev in events:
        c.append_event(tmp_path, "compat-self", ev)
    summary = c.summarize(c.load_events(tmp_path, "compat-self"))
    assert summary["coverage"]["independently_verified_coverage"]["ratio"] == 1.0
    assert summary["coverage"]["strictly_verified_coverage"]["ratio"] == 0.0
    assert summary["coverage"]["strictly_verified_coverage"]["by_evidence"]["self_review"] == 1.0

    # Singular fingerprint only, independent reviewer.
    indep_events = [*events[:3], {**events[3], "verifier_model": "other"}]
    s_indep = c.summarize(indep_events)
    assert s_indep["coverage"]["independently_verified_coverage"]["ratio"] == 1.0
    assert s_indep["coverage"]["strictly_verified_coverage"]["ratio"] == 1.0

    # Both singular and plural consistent -> valid strict credit.
    ci_check = {k: v for k, v in events[3].items() if k != "verifier_model"}
    both_ok = [
        events[0],
        {**events[1], "artifact_fingerprints": {"x": "fp1"}},
        events[2],
        {**ci_check, "verifier_kind": "machine", "verifier": "ci", "tests_executed": 3},
    ]
    assert c.summarize(both_ok)["coverage"]["strictly_verified_coverage"]["ratio"] == 1.0

    # Both singular and plural contradictory -> strict denied, integrity finding recorded.
    both_bad = [
        events[0],
        {**events[1], "artifact_fingerprints": {"x": "fp2"}},
        {**events[2], "attempt_id": "a", "job_id": "j", "artifact_fingerprint": "fp2"},
        {**ci_check, "artifact_fingerprint": "fp2", "verifier_kind": "machine", "verifier": "ci", "tests_executed": 3},
    ]
    sb = c.summarize(both_bad)["coverage"]["strictly_verified_coverage"]
    assert sb["ratio"] == 0.0
    assert sb["independently_accepted_weight"] == 0.0
    assert any(f["code"] == "artifact_fingerprint_contradiction" for f in sb["integrity_findings"])

    # Multiple attempts with different localities + singular fingerprint: legacy stays unambiguous-history (unknown).
    multi_loc = [
        events[0],
        {"event_type": "attempt_recorded", "task_id": "t", "attempt_id": "a1", "job_id": "j1",
         "model": "maker-local", "local": True, "process_status": "succeeded", "artifact_fingerprint": "fp1"},
        {"event_type": "attempt_recorded", "task_id": "t", "attempt_id": "a2", "job_id": "j2",
         "model": "maker-cloud", "local": False, "process_status": "succeeded", "artifact_fingerprint": "fp2"},
        events[2],
        {**ci_check, "attempt_id": "a1", "job_id": "j1", "verifier_kind": "machine", "verifier": "ci", "tests_executed": 2},
    ]
    sm = c.summarize(multi_loc)
    assert sm["contribution"]["unknown_attribution_weight"] == 1.0
    assert [w["code"] for w in sm["ledger_warnings"]] == ["attribution_unknown"]
    assert sm["coverage"]["strictly_verified_coverage"]["ratio"] == 1.0

    # Ambiguous singular fingerprint across two attempts -> strict & independent acceptance denied.
    amb = [
        events[0],
        {"event_type": "attempt_recorded", "task_id": "t", "attempt_id": "a1", "job_id": "j1",
         "model": "maker", "local": True, "process_status": "succeeded", "artifact_fingerprint": "fp1"},
        {"event_type": "attempt_recorded", "task_id": "t", "attempt_id": "a2", "job_id": "j2",
         "model": "maker", "local": True, "process_status": "succeeded", "artifact_fingerprint": "fp1"},
        events[2],
    ]
    sa = c.summarize(amb)["coverage"]["strictly_verified_coverage"]
    assert sa["ratio"] == 0.0
    assert sa["independently_accepted_weight"] == 0.0
    assert any(f["code"] == "ambiguous_execution_binding" for f in sa["integrity_findings"])
