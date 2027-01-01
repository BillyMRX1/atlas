"""Bounded deterministic invariant tests for strict contribution accounting.

Validates the 10 properties defined in Revision 2.8A.2 using table-driven
sequences and 500 seeded random event ledgers (no external dependencies).
"""
from __future__ import annotations

import itertools
import random

import pytest

from atlas_core import contribution as c


BOUND = {"attempt_id": "a1", "job_id": "j1", "artifact_id": "x", "artifact_fingerprint": "f1"}
VER_A = {"verifier_kind": "machine", "verifier": "ci-a", "independent": True}
VER_B = {"verifier_kind": "machine", "verifier": "ci-b", "independent": True}


def _reg(tid: str = "t1", w: float = 3.0) -> dict:
    return {"event_type": "task_registered", "task_id": tid, "eligibility": "eligible", "estimated_effort_weight": w}


def _att(tid: str = "t1", aid: str = "a1", jid: str = "j1", status: str = "succeeded",
         model: str | None = "local/author", local: bool = True, **kw) -> dict:
    d = {
        "event_type": "attempt_recorded", "task_id": tid, "attempt_id": aid, "job_id": jid,
        "provider": "pi-local" if local else "anthropic", "local": local, "process_status": status,
        "generated_artifacts": ["x"], "artifact_fingerprints": {"x": "f1"},
    }
    if model is not None:
        d["model"] = model
    d.update(kw)
    return d


def _acc(tid: str = "t1", **kw) -> dict:
    d = {"event_type": "acceptance_recorded", "task_id": tid, "final_acceptance": "accepted", "accepted_fraction": 1.0}
    d.update(kw)
    return d


def _ver(verdict: str, tid: str = "t1", **kw) -> dict:
    d = {"event_type": "verification_observed", "task_id": tid, "verification": verdict}
    d.update(kw)
    return d


def _sv(*events: dict) -> dict:
    return c.summarize(list(events))["coverage"]["strictly_verified_coverage"]


def _assert_ranges_and_bounds(summary: dict) -> None:
    cv = summary["coverage"]
    iv = cv["independently_verified_coverage"]
    sv = cv["strictly_verified_coverage"]
    if sv["measurable"]:
        assert 0.0 <= sv["ratio"] <= 1.0
        total = sv["total_accepted_weight"]
        assert sv["verified_accepted_weight"] <= total + 1e-6
        assert sv["verified_accepted_weight"] <= iv["verified_accepted_weight"] + 1e-6
        assert sv["independently_accepted_weight"] <= total + 1e-6
        assert sv["self_accepted_weight"] <= total + 1e-6
        assert sv["unknown_accepter_weight"] <= total + 1e-6
        assert sv["unknown_author_weight"] <= total + 1e-6
        assert sv["unresolved_execution_binding_weight"] <= total + 1e-6
        assert 0.0 <= sv["strictly_verified_and_independently_accepted_ratio"] <= 1.0
        assert sv["strictly_verified_and_independently_accepted_weight"] <= sv["verified_accepted_weight"] + 1e-6
        assert sv["strictly_verified_and_independently_accepted_weight"] <= sv["independently_accepted_weight"] + 1e-6
        assert abs(sum(sv["by_evidence"].values()) - total) <= 1e-4
        assert abs((sv["verified_with_executed_tests_weight"] + sv["verified_without_test_count_weight"]) - sv["verified_accepted_weight"]) <= 1e-4


def test_invariant_1_failure_cannot_be_cleared_by_weaker_evidence():
    strong_fails = [
        _ver("tests_failed", **BOUND, **VER_A, tests_executed=1),
        _ver("failed", **BOUND, **VER_A, verification_category="tests", tests_executed=2),
        _ver("failed", **BOUND, **VER_A, check_kind="test_suite"),
        _ver("failed", **BOUND, **VER_A, tests_required=True),
    ]
    weak_followups = [
        _ver("failed", **BOUND, **VER_A),
        _ver("partial", **BOUND, **VER_A, tests_executed=3),
        _ver("blocked", **BOUND, **VER_A),
        _ver("passed", **BOUND, **VER_A),
        _ver("passed", **BOUND, **VER_A, tests_executed=0),
        _ver("passed", **BOUND, **VER_A, checks_skipped=1, tests_executed=5),
        _ver("passed", **BOUND, **{**VER_A, "independent": False}, tests_executed=5),
        _ver("passed", attempt_id="a1", job_id="j1", artifact_id="x", **VER_A, tests_executed=5),
        _ver("passed", **BOUND, **VER_B, tests_executed=10),
    ]
    for sf in strong_fails:
        for perm in itertools.permutations([sf, _ver("failed", **BOUND, **VER_A)]):
            for wf in weak_followups:
                s = _sv(_reg(), _att(), _acc(**BOUND, accepted_by="lead"), *perm, wf)
                assert s["ratio"] == 0.0, f"weak {wf} cleared {perm}"


def test_invariant_2_conflicting_identity_cannot_increase_strict_credit():
    s1 = _sv(_reg(), _att(), _acc(attempt_id="a1", artifact_id="x", artifact_fingerprint="f1", accepted_by="lead"),
             _ver("passed", attempt_id="a1", job_id="bad_j", artifact_id="x", artifact_fingerprint="f1", **VER_A, tests_executed=3))
    s2 = _sv(_reg(), _att(), _acc(job_id="j1", artifact_id="x", artifact_fingerprint="f1", accepted_by="lead"),
             _ver("passed", attempt_id="bad_a", job_id="j1", artifact_id="x", artifact_fingerprint="f1", **VER_A, tests_executed=3))
    s3 = _sv(_reg(), _att(), _acc(attempt_id="bad_a", job_id="j1", artifact_id="x", artifact_fingerprint="f1", accepted_by="lead"),
             _ver("passed", **BOUND, **VER_A, tests_executed=3))
    assert s1["ratio"] == 0.0 and s2["ratio"] == 0.0
    assert s3["ratio"] == 0.0 and s3["independently_accepted_weight"] == 0.0


def test_invariant_3_unknown_independence_cannot_become_proven():
    s_ver = _sv(_reg(), _att(), _acc(**BOUND, accepted_by="lead"),
                _ver("passed", **BOUND, verifier_kind="machine", verifier="ci-a", tests_executed=5))
    s_auth = _sv(_reg(), _att(model=None), _acc(**BOUND, accepted_by="lead"),
                 _ver("passed", **BOUND, **VER_A, tests_executed=5))
    s_acc = _sv(_reg(), _att(), _acc(**BOUND),
                _ver("passed", **BOUND, **VER_A, tests_executed=5))
    assert s_ver["ratio"] == 0.0
    assert s_auth["independently_accepted_weight"] == 0.0
    assert s_acc["independently_accepted_weight"] == 0.0


@pytest.mark.parametrize("status", ["failed", "error", "cancelled", "timed_out", "blocked", "deferred", "interrupted", "unknown"])
def test_invariant_4_unsuccessful_attempts_earn_no_strict_credit(status):
    s = _sv(_reg(), _att(status=status), _acc(**BOUND, accepted_by="lead"),
            _ver("passed", **BOUND, **VER_A, tests_executed=5))
    assert s["ratio"] == 0.0
    assert s["independently_accepted_weight"] == 0.0
    assert s["non_succeeded_attempt_accepted_weight"] == 3.0


def test_invariant_5_replaying_identical_evidence_cannot_multiply_credit():
    base = [_reg(), _att(), _acc(acceptance_id="acc1", **BOUND, accepted_by="lead"),
            _ver("passed", **BOUND, **VER_A, tests_executed=5, evidence_ref="ev1")]
    one = c.summarize(base)
    replayed = c.summarize(base + [base[2], base[3], base[3]])
    _assert_ranges_and_bounds(replayed)
    assert replayed["coverage"]["strictly_verified_coverage"]["verified_accepted_weight"] == one["coverage"]["strictly_verified_coverage"]["verified_accepted_weight"]
    assert replayed["coverage"]["strictly_verified_coverage"]["independently_accepted_weight"] == one["coverage"]["strictly_verified_coverage"]["independently_accepted_weight"]


def test_invariant_6_removing_required_evidence_cannot_improve_strict_credit():
    full = [_reg(), _att(), _acc(**BOUND, accepted_by="lead"),
            _ver("passed", **BOUND, **VER_A, tests_executed=5)]
    base_sv = _sv(*full)
    assert base_sv["ratio"] == 1.0
    for drop_keys in (("attempt_id", "job_id"), ("artifact_fingerprint",), ("verifier",), ("independent",), ("tests_executed",)):
        ev = dict(full[3])
        for k in drop_keys:
            ev.pop(k)
        s = _sv(*full[:3], ev)
        assert s["ratio"] <= base_sv["ratio"]
        if drop_keys != ("tests_executed",):
            assert s["ratio"] == 0.0


def test_invariant_7_superseded_evidence_cannot_authorize_different_artifact():
    s = _sv(
        _reg(),
        _att(generated_artifacts=["x", "y"], artifact_fingerprints={"x": "f1", "y": "f2"}),
        _acc(acceptance_id="a-old", **BOUND, accepted_by="lead"),
        _ver("passed", **BOUND, **VER_A, tests_executed=5),
        {"event_type": "artifact_superseded", "task_id": "t1", "superseded_acceptance_id": "a-old"},
        _acc(acceptance_id="a-new", attempt_id="a1", job_id="j1", artifact_id="y", artifact_fingerprint="f2", accepted_by="lead"),
    )
    assert s["ratio"] == 0.0
    assert s["by_evidence"]["none"] == 3.0


def test_invariant_8_valid_successful_recovery_remains_possible():
    s = _sv(
        _reg(), _att(), _acc(**BOUND, accepted_by="lead"),
        _ver("tests_failed", **BOUND, **VER_A, tests_executed=2),
        _ver("failed", **BOUND, **VER_A),
        _ver("passed", **BOUND, **VER_A),
        _ver("passed", **BOUND, **VER_A, tests_executed=7),
    )
    assert s["ratio"] == 1.0
    assert s["strictly_verified_and_independently_accepted_ratio"] == 1.0
    assert s["verified_with_executed_tests_weight"] == 3.0


def test_invariant_9_and_10_bounded_seeded_ledgers():
    rng = random.Random(20270102)
    statuses = ["succeeded", "succeeded", "failed", "cancelled", "timed_out"]
    models = ["local/qwen4", "local/qwen4", None]
    accepters = ["lead-reviewer", "Qwen4", None]
    verdicts = ["passed", "failed", "tests_failed", "partial", "blocked"]
    vcats = [None, "tests", "unit_testing", "static_inspection"]
    ckinds = [None, "test_suite", "lint"]
    for i in range(500):
        evs = [_reg(f"t{i}", float(rng.choice([1, 2, 3, 5])))]
        st = rng.choice(statuses)
        mod = rng.choice(models)
        evs.append(_att(f"t{i}", "a1", "j1", status=st, model=mod))
        if rng.random() < 0.3:
            evs.append(_att(f"t{i}", "a2", "j2", status=rng.choice(statuses), model=rng.choice(models)))
        aid = rng.choice(["a1", "a2", "missing", None])
        jid = rng.choice(["j1", "j2", "wrong", None])
        acc_ev = _acc(f"t{i}", acceptance_id=f"acc{i}", artifact_id="x", artifact_fingerprint="f1")
        if aid is not None:
            acc_ev["attempt_id"] = aid
        if jid is not None:
            acc_ev["job_id"] = jid
        ac = rng.choice(accepters)
        if ac is not None:
            acc_ev["accepted_by"] = ac
        evs.append(acc_ev)
        n_vers = rng.randint(0, 6)
        for _ in range(n_vers):
            v = _ver(rng.choice(verdicts), f"t{i}",
                     attempt_id=rng.choice(["a1", "a2", "wrong"]),
                     job_id=rng.choice(["j1", "j2", "wrong"]),
                     artifact_id="x",
                     artifact_fingerprint=rng.choice(["f1", "f2", None]),
                     verifier_kind=rng.choice(["machine", "model"]),
                     verifier=rng.choice(["ci-a", "ci-b", None]),
                     verifier_model=rng.choice(["reviewer", "qwen4", None]),
                     independent=rng.choice([True, False, None]))
            if v["artifact_fingerprint"] is None:
                del v["artifact_fingerprint"]
            if v["verifier"] is None:
                del v["verifier"]
            if v["verifier_model"] is None:
                del v["verifier_model"]
            if v["independent"] is None:
                del v["independent"]
            te = rng.choice([None, 0, 1, 5])
            if te is not None:
                v["tests_executed"] = te
            vc = rng.choice(vcats)
            if vc is not None:
                v["verification_category"] = vc
            ck = rng.choice(ckinds)
            if ck is not None:
                v["check_kind"] = ck
            if rng.random() < 0.2:
                v["tests_required"] = True
            if rng.random() < 0.2:
                v["checks_skipped"] = 1
            evs.append(v)
        # Replay one event occasionally
        if rng.random() < 0.35 and len(evs) > 3:
            evs.append(dict(rng.choice(evs[2:])))

        summary = c.summarize(evs)
        _assert_ranges_and_bounds(summary)
        sv = summary["coverage"]["strictly_verified_coverage"]
        if sv["measurable"]:
            if st != "succeeded" and aid == "a1" and jid == "j1":
                assert sv["non_succeeded_attempt_accepted_weight"] > 0 or sv["ratio"] == 0.0
            if aid == "missing" or jid == "wrong":
                assert sv["independently_accepted_weight"] == 0.0
                assert sv["ratio"] == 0.0
            if ac is None or (mod is not None and ac.lower() == mod.rsplit("/", 1)[-1].lower()):
                assert sv["independently_accepted_weight"] == 0.0


def test_alpha3_invariants_identity_content_ambiguity_and_order():
    # Self-review cannot be hidden by human verifier_kind or acceptance model override
    s_h = _sv(
        _reg(), _att(author="alex"),
        _acc(**BOUND, accepted_by="lead"),
        _ver("passed", **BOUND, verifier_kind="human", verifier="alex", independent=True),
    )
    assert s_h["ratio"] == 0.0 and s_h["strictly_verified_and_independently_accepted_weight"] == 0.0

    s_m = _sv(
        _reg(), _att(model="local/maker"),
        _acc(**BOUND, model="other", accepted_by="lead"),
        _ver("passed", **BOUND, verifier_kind="model", verifier="maker", verifier_model="local/maker", independent=True),
    )
    assert s_m["ratio"] == 0.0 and s_m["strictly_verified_and_independently_accepted_weight"] == 0.0

    # Contradictory fingerprint denies strict credit and independent acceptance
    s_fp = _sv(
        _reg(), _att(),
        _acc(attempt_id="a1", job_id="j1", artifact_id="x", artifact_fingerprint="fp-wrong", accepted_by="lead"),
        _ver("passed", attempt_id="a1", job_id="j1", artifact_id="x", artifact_fingerprint="fp-wrong", **VER_A, tests_executed=3),
    )
    assert s_fp["ratio"] == 0.0 and s_fp["independently_accepted_weight"] == 0.0

    # Ambiguous multi-attempt fingerprint match cannot earn independent acceptance even with author
    s_amb = _sv(
        _reg(), _att(aid="a1", jid="j1", status="failed"), _att(aid="a2", jid="j2", status="failed"),
        _acc(artifact_id="x", artifact_fingerprint="f1", author="local/author", accepted_by="lead"),
    )
    assert s_amb["ratio"] == 0.0 and s_amb["independently_accepted_weight"] == 0.0

    # Future attempt cannot retroactively resolve an earlier acceptance
    s_ord = _sv(
        _reg(),
        _acc(**BOUND, accepted_by="lead"),
        _att(),
        _ver("passed", **BOUND, **VER_A, tests_executed=3),
    )
    assert s_ord["ratio"] == 0.0 and s_ord["independently_accepted_weight"] == 0.0
