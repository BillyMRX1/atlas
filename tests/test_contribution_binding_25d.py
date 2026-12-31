"""Verification and attribution belong to the work they name. Every case failed or was unguarded once."""
import multiprocessing

import pytest

from atlas_core import contribution as c


def reg(t="t", w=3, **k): return {"event_type": "task_registered", "task_id": t, "eligibility": "eligible", "estimated_effort_weight": w, **k}
def att(a="a1", j="j1", t="t", local=True, **k): return {"event_type": "attempt_recorded", "task_id": t, "attempt_id": a, "job_id": j, "local": local, "process_status": "succeeded", **k}
def acc(t="t", **k): return {"event_type": "acceptance_recorded", "task_id": t, "final_acceptance": "accepted", "accepted_fraction": 1.0, **k}
def ver(result="passed", t="t", **k): return {"event_type": "verification_observed", "task_id": t, "verification": result, **k}


BOUND = dict(attempt_id="a1", job_id="j1", artifact_id="x", artifact_fingerprint="f1")


def verified(*events):
    return c.summarize([reg(), att(), acc(**BOUND), *events])["coverage"]["independently_verified_coverage"]["ratio"]


@pytest.mark.parametrize("events, ratio", [
    ([], 0.0),
    ([ver("failed", job_id="j1")], 0.0),
    ([ver(**BOUND)], 1.0),
    ([ver(job_id="j1")], 1.0),
    ([ver(job_id="other")], 0.0),
    ([ver(artifact_id="x", artifact_fingerprint="f0")], 0.0),          # the content changed since
    ([ver(artifact_id="x")], 0.0),                                     # which content was checked is not said
    ([ver(job_id="j1", artifact_fingerprint="f0")], 0.0),              # right job, other content
    ([ver(), ], 1.0),                                                  # names nothing; one attempt, one acceptance
    ([ver(), ver("failed")], 0.0),
    ([ver(**BOUND), ver("failed", **BOUND)], 0.0),
    ([ver("failed", **BOUND), ver(**BOUND)], 1.0),
    ([ver(**BOUND), ver("failed", job_id="other")], 1.0),
    ([ver(**BOUND, independent=False)], 0.0),
])
def test_verification_counts_only_for_the_work_it_names(events, ratio):
    assert verified(*events) == ratio


def test_a_result_that_names_nothing_is_no_proof_once_the_task_has_two_attempts():
    s = c.summarize([reg(), att(), att("a2", "j2"), acc(**BOUND), ver()])
    assert s["coverage"]["independently_verified_coverage"]["ratio"] == 0.0


def test_the_author_cannot_verify_or_accept_its_own_work():
    own = [reg(), att(model="m"), acc(**BOUND)]
    assert c.summarize([*own, ver(**BOUND, verifier_model="m")])["coverage"]["independently_verified_coverage"]["ratio"] == 0.0
    assert c.summarize([*own, ver(**BOUND, verifier_model="n")])["coverage"]["independently_verified_coverage"]["ratio"] == 1.0
    s = c.summarize([reg(), att(model="m"), acc(**BOUND, accepted_by_model="m")])
    assert s["contribution"]["accepted_local_weight"] == 0.0 and s["tasks"]["t"]["final_acceptance"] == "pending"
    assert [w["code"] for w in s["ledger_warnings"]] == ["self_accepted"]


def test_evidence_used_for_one_artifact_does_not_verify_another():
    s = c.summarize([reg(), att(), acc(attempt_id="a1", artifact_id="x", accepted_fraction=.5), acc(attempt_id="a1", artifact_id="y", accepted_fraction=.5),
                     ver(artifact_id="x", evidence_ref="run1"), ver(artifact_id="y", evidence_ref="run1")])
    assert s["coverage"]["independently_verified_coverage"]["ratio"] == 0.5
    assert "verification_replayed" in [w["code"] for w in s["ledger_warnings"]]


@pytest.mark.parametrize("binding, code", [
    ({"attempt_id": "ghost"}, "attempt_not_found"),
    ({"job_id": "ghost"}, "attempt_not_found"),
    ({"attempt_id": "ghost", "local": True}, "attempt_not_found"),
    ({"attempt_id": "ghost", "attribution_kind": "local"}, "attempt_not_found"),
    ({"attempt_id": "a1", "job_id": "j2"}, "attempt_conflict"),
    ({"attempt_id": "a1", "job_id": "ghost"}, "attempt_conflict"),
    ({"attempt_id": "a2", "local": True}, "locality_conflict"),
    ({"attempt_id": "a2", "attribution_kind": "local"}, "locality_conflict"),
])
def test_a_wrong_identifier_is_never_replaced_by_another_attempt(binding, code):
    s = c.summarize([reg(), att(), att("a2", "j2", local=False), acc(**binding)])
    assert s["contribution"]["accepted_local_weight"] == 0.0 and s["contribution"]["unknown_attribution_weight"] == 3.0
    assert [w["code"] for w in s["ledger_warnings"]] == [code]


# The next four were found by a second reviewer in the first version of this change.
def test_a_missing_identifier_does_not_hide_a_conflict():
    old = {k: v for k, v in att("-", "j2", local=False).items() if k != "attempt_id"}
    s = c.summarize([reg(), att(), old, acc(attempt_id="a1", job_id="j2")])
    assert s["contribution"]["unknown_attribution_weight"] == 3.0 and s["ledger_warnings"][0]["code"] == "attempt_conflict"
    s = c.summarize([reg(), old, acc(attempt_id="a2", job_id="j2")])            # nothing contradicts it: an older record
    assert s["contribution"]["accepted_frontier_weight"] == 3.0


def test_a_repeated_decision_with_another_owner_is_a_correction():
    first = acc(acceptance_id="1", artifact_id="x", artifact_fingerprint="f")
    s = c.summarize([reg(), att(), first, first, first | {"attribution_kind": "frontier"}])
    assert (s["contribution"]["accepted_local_weight"], s["contribution"]["accepted_frontier_weight"]) == (0.0, 3.0)


def test_a_result_that_names_nothing_needs_a_recorded_attempt():
    s = c.summarize([reg(), acc(attribution_kind="local"), ver()])
    assert s["coverage"]["independently_verified_coverage"]["ratio"] == 0.0


def test_an_invalid_repeat_does_not_undo_a_decision():
    s = c.summarize([reg(), att(), acc(acceptance_id="1", **BOUND), acc(acceptance_id="1", **BOUND) | {"accepted_fraction": 7}])
    assert s["contribution"]["accepted_local_weight"] == 3.0 and s["ledger_warnings"][0]["code"] == "invalid_fraction"


def test_an_acceptance_without_identifiers_still_uses_an_unambiguous_history():
    assert c.summarize([reg(), att(), acc()])["contribution"]["accepted_local_weight"] == 3.0


def test_registered_coverage_compares_registered_work_with_registered_work():
    s = c.summarize([reg(), att(), acc(**BOUND), {"event_type": "scope_change", "task_id": "u", "effective_weight": 6}, att("b", "jb", t="u"), acc("u", attempt_id="b")])
    cov = s["coverage"]["registered_workload_coverage"]
    assert (cov["ratio"], cov["accepted_registered_weight"], cov["accepted_unregistered_weight"], cov["total_registered_weight"]) == (1.0, 3.0, 6.0, 3.0)
    assert s["D_accepted_eligible_workload"]["measurable"] is False          # an unregistered task has no declared eligibility


def test_a_scope_change_shows_the_weight_it_replaced():
    s = c.summarize([reg(w=10), {"event_type": "scope_change", "task_id": "t", "effective_weight": 1}, att(), acc(**BOUND)])
    cov = s["coverage"]["registered_workload_coverage"]
    assert (cov["total_registered_weight"], cov["original_registered_weight"]) == (1.0, 10.0)


def test_rejected_work_earns_nothing_and_its_rewrite_belongs_to_who_rewrote_it():
    s = c.summarize([reg(), att(), acc(attempt_id="a1", artifact_id="x", artifact_fingerprint="f1", final_acceptance="rejected"),
                     att("a2", "j2", local=False), acc(attempt_id="a2", artifact_id="x", artifact_fingerprint="f2")])
    assert (s["contribution"]["accepted_local_weight"], s["contribution"]["accepted_frontier_weight"]) == (0.0, 3.0)


def test_one_artifact_accepted_under_two_ids_counts_once_and_the_later_decision_wins():
    s = c.summarize([reg(), att(), acc(acceptance_id="1", artifact_id="x", attempt_id="a1"), acc(acceptance_id="2", artifact_id="x", attempt_id="a1", accepted_fraction=.5, final_acceptance="partially_accepted")])
    assert s["contribution"]["accepted_local_weight"] == 1.5 and s["deliverables"]["superseded_deliverables"] == 1


@pytest.mark.parametrize("value", [7, -1, float("nan"), float("inf"), "1", True])
def test_an_invalid_fraction_is_refused_when_written_and_undecided_when_read(tmp_path, value):
    with pytest.raises(c.ContributionError):
        c.append_event(tmp_path, "p", acc(accepted_fraction=value))
    s = c.summarize([reg(), att(), acc(**BOUND) | {"accepted_fraction": value}])
    assert s["contribution"]["accepted_local_weight"] == 0.0 and s["deliverables"]["pending_acceptance"] == 1


def test_a_torn_last_line_costs_only_itself(tmp_path):
    c.append_event(tmp_path, "p", reg())
    f = c.ledger_path(tmp_path, "p")
    f.write_bytes(f.read_bytes() + '{"event_type":"x","note":"日'.encode()[:-1])     # cut inside a character
    c.append_event(tmp_path, "p", att())
    events, warnings = c.load_events_resilient(tmp_path, "p")
    assert [e["event_type"] for e in events] == ["task_registered", "attempt_recorded"] and len(warnings) == 1


def _write(args):
    folder, n = args
    for i in range(40):
        c.append_event(folder, "p", att(f"{n}-{i}", f"{n}-{i}", note="x" * 3000))


def test_processes_writing_at_once_lose_nothing(tmp_path):
    with multiprocessing.get_context("spawn").Pool(4) as pool:
        pool.map(_write, [(tmp_path, n) for n in range(4)])
    assert len(c.load_events(tmp_path, "p")) == 160


@pytest.mark.parametrize("job,local", [
    ({"provider": "my-llama", "local": True}, True), ({"provider": "my-llama", "account_mode": "local"}, True), ({"provider": "pi-local"}, True),
    ({"provider": "codex"}, False), ({"provider": "my-llama"}, None), ({"provider": "codex", "local": False}, False)])
def test_work_of_a_self_defined_local_provider_is_local(tmp_path, job, local):
    c.observe(tmp_path, {"job_id": "j", "status": "succeeded", "contribution_parent": "t", "project": "p", **job})
    assert c.load_events(tmp_path, "p")[-1].get("local") is local


def test_a_provider_is_local_by_its_settings_not_by_its_name(atlas_env, monkeypatch):
    from atlas_core import config, runner
    monkeypatch.setattr(config, "providers", lambda p: {"my-llama": {"locality": "local"}, "codex": {"locality": "cloud"}})
    assert [runner._is_local(atlas_env, x) for x in ("my-llama", "codex", "gone", None)] == [True, False, None, None]
