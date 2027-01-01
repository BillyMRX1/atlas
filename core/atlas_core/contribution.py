"""Optional, lightweight, append-only contribution and cost accounting ledger.

Answers one question honestly: "How much useful work did my local AI actually perform?"

Design rules:
- Metadata ONLY. Prompt contents, raw transcripts, and secrets are rejected at write time
  (key screening AND value-level secret-pattern screening).
- Append-only JSONL ledger per project, stored under private Atlas state (dir 0o700, file 0o600,
  O_NOFOLLOW, symlink refusal). Appends take an exclusive ``fcntl.flock`` and write one atomic
  ``os.write`` so concurrent recorders never interleave lines.
- Unobserved data stays unknown: never estimated, never derived from wall time, never fabricated.
  Wall time is reported as observed local execution time, NOT as frontier token savings.
- Standard library only. No daemon, no database, no cloud service. Deleting the ledger leaves
  ordinary Atlas working unchanged.

Measurement semantics:
- EXECUTION statistics describe processes: a job was submitted, started, and its process
  succeeded / failed / was cancelled / timed out / was blocked / was deferred. A successful
  process is NEVER automatically an accepted contribution, and an acceptance is never needed
  for a process to count as a successful execution.
- DELIVERABLE statistics describe outputs: artifacts generated, verified, accepted,
  partially accepted, rejected, pending verification/acceptance, superseded or revoked.
- CONTRIBUTION statistics describe ownership: accepted weight is bound to the accepted
  attempt/artifact at acceptance time. Later attempts (failed, cancelled, or even successful
  but unaccepted) can NEVER re-attribute or erase an existing acceptance. Credit moves only
  through explicit ``acceptance_revoked``, ``artifact_superseded``, ``supersedes`` on a newer
  ``acceptance_recorded``, or ``artifact_changed_after_acceptance`` / fingerprint-mismatch
  invalidation.
- ATTRIBUTION resolution for an ``acceptance_recorded`` without explicit locality:
  1. explicit event fields (``attribution_kind``, ``local_share``, ``local``, ``provider``, ``model``);
  2. the bound ``attempt_id`` / ``job_id`` recorded on the event, looked up in the task's attempts.
     An explicit identifier that matches no recorded attempt, or identifiers that name different
     attempts, make the attribution ``unknown`` with a warning. Nothing is substituted for them,
     and an explicit locality that contradicts the bound attempt is also ``unknown``;
  3. a unique ``artifact_fingerprint`` match against recorded attempts;
  4. otherwise the locality of the task's recorded attempts ONLY IF every recorded attempt
     (so far, in ledger order) agrees on one determinate locality — an unambiguous history,
     never "the most recent attempt";
  5. otherwise ``attribution_kind = "unknown"``. Unknown is reported honestly; it is never
     guessed and never inherited from a later attempt.
- VERIFICATION belongs to the acceptance whose artifact, fingerprint, job or attempt it names.
  The latest matching result counts, so a failure after a pass withdraws it, and a result for other
  content or another job never counts. A result naming nothing counts only while the task has one
  attempt and one acceptance. A model checking or accepting its own work earns no verified credit.
  The older independently_verified_coverage counts a passing result even when it does not say who
  checked, whether that was independent, or what was checked; strictly_verified_coverage keeps only
  evidence that names who checked, that it was independent, which attempt and which content.
- COVERAGE scopes are distinct: registered-workload coverage, declared-complete project
  coverage (only an explicit ``scope_declared`` event can claim it), and independently
  verified coverage. Unknown external work stays unknown unless explicitly declared absent.
- WEIGHTS are frozen at first ``task_registered``. Duplicate registrations, attempts and
  retries can never silently mutate weights, eligibility, or inflate workload. Scope changes
  are explicit ``scope_change`` events. Lead takeovers stay in the eligible denominator but
  earn no local accepted credit.

Backward compatibility: sections A-H and the ``tasks`` map keep their 2.5B.1 keys. ``A_jobs``
now reports EXECUTION (it previously conflated execution with acceptance — defect 4.1);
``load_events`` keeps its strict default and gains ``strict=False`` plus
``load_events_resilient`` for corrupt-line tolerance.
"""
from __future__ import annotations

import math
from collections import Counter
from typing import Any

from . import job_states
from .contribution_ledger import (EVENT_TYPES, ContributionError, append_event, fraction_like, ledger_path, load_events,  # noqa: F401
                                  finite, load_events_resilient, observe, registration)      # the one door to the ledger, for callers

_ACCEPTANCE_VALUES = ("accepted", "partially_accepted", "rejected", "pending")
_ACCEPTANCE_STATUS_VALUES = ("active", "revoked", "superseded", "invalidated_changed")
_ATTRIBUTION_KINDS = ("local", "frontier", "mixed", "unknown")
_ELIGIBILITY_VALUES = ("eligible", "conditional", "lead_only", "unknown")
_PASS_VERIFICATIONS = frozenset(("passed", "pass", "ok", "success"))
_FAILED_VERIFICATIONS = frozenset(("failed", "fail", "tests_failed", "compile_error"))
EVIDENCE = ("independent_review", "independent_check", "check", "partial", "unattributed",
            "self_review", "inconclusive", "failed", "none")
_EVIDENCE_ORDER = ("failed", "independent_review", "independent_check", "check", "partial",
                   "unattributed", "self_review", "inconclusive")
_BINDING_KEYS = ("acceptance_id", "artifact_id", "artifact_fingerprint", "job_id", "attempt_id")
_TEST_VERIFICATION_CATEGORIES = frozenset(("unit_testing", "integration_testing", "runtime_testing", "tests", "test_suite"))
_NO_USAGE_NOTE = "Unobserved usage/cost is reported as null; never estimated from wall time."
_STRICT_REASON = ("Counted is only evidence that names who checked, that it was independent, which "
                  "recorded attempt (unambiguously, with no conflicting identifiers or locality) and "
                  "which content (consistent with the attempt's recorded fingerprint when present), "
                  "checking all recorded author identities, with no unresolved failure, no cross-task "
                  "or within-task replay, no conflicting duplicate acceptance_id, and a succeeded attempt.")


# --------------------------------------------------------------------------- small coercers


def _positive_num(value: Any) -> float | None:
    """Coerce to a strictly positive, finite float; bools/non-numbers/<=0/NaN/Inf stay None."""
    num = finite(value)
    if num is None or not math.isfinite(num) or num <= 0:
        return None
    return num


def _same_model(a: str | None, b: str | None) -> bool:
    """True when both are known and equal after the last '/' in lower case."""
    if a is None or b is None:
        return False
    return a.rsplit("/", 1)[-1].lower() == b.rsplit("/", 1)[-1].lower()


def _int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _count_invalid(event: dict[str, Any], field: str) -> bool:
    """True when the event carries a count that is not a whole number of at least 0; bools are no numbers."""
    if field not in event or event[field] is None:
        return False
    raw = event[field]
    return not (isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0)


def _str(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _str_list(value: Any) -> list[str]:
    if isinstance(value, list):
        return [v for v in value if isinstance(v, str) and v.strip()]
    return []


# --------------------------------------------------------------------------- summarize internals


def _new_task() -> dict[str, Any]:
    return {
        "registered": False,
        "estimated_effort_weight": None,  # frozen at first task_registered
        "effective_weight": None,
        "invalid_weight": False,
        "scope_changes": 0,
        "attempts": 0,
        "local": False,
        "provider": None,
        "model": None,
        "agent": None,
        "execution_s": 0.0,
        "queue_s": 0.0,
        "input_tokens": None,
        "output_tokens": None,
        "cost_usd": None,
        "context_delivery_state": None,
        "generated_artifacts": [],
        "accepted_artifacts": [],
        "eligibility": "unknown",
        "accepted_fraction": None,
        "final_acceptance": "pending",
        "takeover_reason": None,
        "rework_weight": None,
        "lead_edits": 0,
        "revisions": set(),
        # 2.5B.2 execution/acceptance separation:
        "attempt_map": {},       # attempt key -> execution record (insertion ordered)
        "acceptances": {},       # acceptance key -> acceptance record (insertion ordered)
        "seen_attempts": set(),  # dedupe keys for attempt_recorded
        "verification_events": 0,
        "verifications": [],     # every result in ledger order, with what it names
    }


def _requires_executed_tests(v: dict[str, Any]) -> bool:
    """True when a verification event explicitly requires a positive executed test count."""
    if v.get("verdict") == "tests_failed":
        return True
    vcat = (v.get("verification_category") or "").lower()
    ckind = (v.get("check_kind") or "").lower()
    return (
        vcat in _TEST_VERIFICATION_CATEGORIES
        or ckind in _TEST_VERIFICATION_CATEGORIES
        or bool(v.get("tests_required"))
    )


def _new_attempt(event: dict[str, Any], key: str) -> dict[str, Any]:
    fps = event.get("artifact_fingerprints")
    fingerprints = {}
    if isinstance(fps, dict):
        fingerprints = {str(k): str(v) for k, v in fps.items() if isinstance(v, (str, int))}
    artifacts = event.get("generated_artifacts")
    if not isinstance(artifacts, list):
        artifacts = event.get("artifacts")
    return {
        "attempt_id": _str(event.get("attempt_id")),
        "job_id": _str(event.get("job_id")),
        "parent_attempt_id": _str(event.get("parent_attempt_id")),
        "provider": _str(event.get("provider")),
        "model": _str(event.get("model")),
        "author": _str(event.get("author")),
        "authored_by": _str(event.get("authored_by")),
        "local": event.get("local") if isinstance(event.get("local"), bool) else None,
        "process_status": job_states.ledger_status(event.get("process_status") or event.get("status")),
        "execution_s": finite(event.get("execution_s")),
        "queue_s": finite(event.get("queue_s")),
        "failure_category": _str(event.get("failure_category") or event.get("error_category")),
        "artifacts": _str_list(artifacts),
        "_strict_artifact_fingerprint": _str(event.get("artifact_fingerprint")),
        "artifact_fingerprints": fingerprints,
        "revision": _str(event.get("revision")),
        "context_delivery_state": _str(event.get("context_delivery_state")),
        "_key": key,
    }


def _acceptance_key(task_id: str, event: dict[str, Any]) -> str:
    aid = _str(event.get("acceptance_id"))
    if aid:
        return f"aid:{aid}"
    artifact = _str(event.get("artifact_id"))
    if artifact:
        return f"art:{artifact}:{_str(event.get('artifact_fingerprint')) or ''}:{_str(event.get('accepted_revision')) or ''}"
    return f"task:{task_id}:default"


def _resolve_attribution(task: dict[str, Any], event: dict[str, Any]) -> dict[str, Any]:
    """Resolve who owns an acceptance, at acceptance time. Never consults FUTURE attempts."""
    kind = _str(event.get("attribution_kind"))
    if kind not in _ATTRIBUTION_KINDS:
        kind = None
    local = event.get("local") if isinstance(event.get("local"), bool) else None
    share = fraction_like(event.get("local_share"))
    provider = _str(event.get("provider"))
    model = _str(event.get("model"))

    attempt = None
    aid = _str(event.get("attempt_id"))
    jid = _str(event.get("job_id"))
    if aid or jid:
        # An explicit identifier either names a recorded attempt or it is wrong. There is no substitute for a wrong one.
        named = [r for r in task["attempt_map"].values() if (not aid or r["attempt_id"] == aid) and (not jid or r["job_id"] == jid)]
        partly = [r for r in task["attempt_map"].values() if (aid and r["attempt_id"] == aid) or (jid and r["job_id"] == jid)]
        if not named and all((r["attempt_id"], r["job_id"]) in ((aid, None), (None, jid)) for r in partly):
            named = partly                  # an older record may lack one identifier; it must not have another one there
        problem = None
        if not named:
            problem = "attempt_conflict" if partly else "attempt_not_found"
        elif len({r["local"] for r in named}) > 1:
            problem = "attempt_ambiguous"
        elif named[-1]["local"] is not None and kind != "mixed" and (
                (local is not None and local != named[-1]["local"])
                or (kind in ("local", "frontier") and (kind == "local") != named[-1]["local"])):
            problem = "locality_conflict"   # the event claims one side, its own attempt says the other
        if problem:
            return {"attribution_kind": "unknown", "local": None, "local_share": None, "provider": None, "model": None, "problem": problem}
        attempt = named[-1]
    if attempt is None and (provider is None or model is None or local is None):
        fp = _str(event.get("artifact_fingerprint"))
        if fp:
            matches = [
                rec for rec in task["attempt_map"].values()
                if fp == rec.get("artifact_fingerprint") or fp in (rec.get("artifact_fingerprints") or {}).values()
            ]
            localities = {rec["local"] for rec in matches if rec["local"] is not None}
            if len(matches) == 1 or len(localities) == 1:
                attempt = matches[-1] if len(matches) == 1 else None
                if attempt is None and len(localities) == 1:
                    # multiple fingerprint matches but one determinate locality: unambiguous
                    local = next(iter(localities))

    if attempt is not None:
        if local is None:
            local = attempt["local"]
        provider = provider or attempt["provider"]
        model = model or attempt["model"]
    elif local is None and kind is None:
        # Unambiguous-history fallback: only when EVERY recorded attempt so far agrees on one
        # determinate locality. This is not "the most recent attempt": conflicting or absent
        # history yields unknown, and later attempts can never re-resolve this acceptance.
        localities = {rec["local"] for rec in task["attempt_map"].values() if rec["local"] is not None}
        if len(localities) == 1:
            local = next(iter(localities))

    if kind is None:
        if local is True:
            kind = "local"
        elif local is False:
            kind = "frontier"
        else:
            kind = "unknown"
    if kind == "local":
        local, share = True, 1.0
    elif kind == "frontier":
        local, share = False, 0.0
    elif kind == "mixed":
        if share is None:
            local = None  # an undeclared split stays honestly unsplittable
    return {"attribution_kind": kind, "local": local, "local_share": share, "provider": provider, "model": model, "problem": None}


_PROBLEMS = {
    "attempt_not_found": "names an attempt or job that this task has no record of; its owner stays unknown",
    "attempt_conflict": "names an attempt and a job that belong to different attempts; its owner stays unknown",
    "attempt_ambiguous": "names attempts that ran both locally and remotely; its owner stays unknown",
    "locality_conflict": "claims a locality that its own attempt contradicts; its owner stays unknown",
}


def _final_acceptance(event: dict[str, Any], fraction: float | None) -> str:
    fa = _str(event.get("final_acceptance"))
    if fa in _ACCEPTANCE_VALUES:
        return fa
    if fraction is not None:
        if fraction >= 1.0:
            return "accepted"
        if fraction <= 0.0:
            return "rejected"
        return "partially_accepted"
    return "pending"


def _match_attempts(task: dict[str, Any], aid: str | None, jid: str | None,
                    attempts: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """All recorded attempts matching every supplied execution identifier."""
    if not aid and not jid:
        return []
    pool = attempts if attempts is not None else list(task["attempt_map"].values())
    return [
        r for r in pool
        if (not aid or r["attempt_id"] == aid) and (not jid or r["job_id"] == jid)
    ]


def _attempts_for_acceptance(task: dict[str, Any], rec: dict[str, Any]) -> list[dict[str, Any]]:
    """Attempts that already existed when the acceptance was recorded (never future attempts)."""
    keys = rec.get("attempt_keys_at_acceptance")
    if keys is None:
        return list(task["attempt_map"].values())
    return [task["attempt_map"][k] for k in keys if k in task["attempt_map"]]


def _author_identities(attempt: dict[str, Any] | None, rec: dict[str, Any]) -> tuple[str, ...]:
    """Every known author identity from the bound attempt and acceptance record."""
    raw = (
        attempt.get("author") if attempt else None,
        attempt.get("authored_by") if attempt else None,
        attempt.get("model") if attempt else None,
        rec.get("author"),
        rec.get("authored_by"),
        rec.get("model"),
        rec.get("event_model"),
    )
    out: list[str] = []
    for item in raw:
        if item and item not in out:
            out.append(item)
    return tuple(out)


def _artifact_fingerprint_conflict(attempt: dict[str, Any] | None, rec: dict[str, Any]) -> bool:
    """True when an acceptance claims a fingerprint that contradicts the attempt's recorded content."""
    rec_fp = rec.get("artifact_fingerprint")
    if attempt is None or not rec_fp:
        return False
    rec_art = rec.get("artifact_id")
    fps = attempt.get("artifact_fingerprints") or {}
    single_fp = attempt.get("_strict_artifact_fingerprint")
    if rec_art and rec_art in fps and fps[rec_art] != rec_fp:
        return True
    if single_fp and single_fp != rec_fp:
        return True
    if not rec_art and fps and rec_fp not in fps.values():
        return True
    return False


def _attempt_matches_fingerprint(attempt: dict[str, Any], fp: str | None) -> bool:
    if not fp:
        return False
    if attempt.get("_strict_artifact_fingerprint") == fp:
        return True
    return fp in (attempt.get("artifact_fingerprints") or {}).values()


def _resolve_execution_binding(
    task: dict[str, Any],
    rec: dict[str, Any],
) -> tuple[dict[str, Any] | None, dict[str, Any], bool, str | None]:
    """Single owner resolving an acceptance's attempt binding for both strict verification and acceptance.

    Returns ``(attempt_or_none, effective_binding_dict, unresolved_binding, problem_code)``.
    Only attempts recorded at or before the acceptance are consulted so future events cannot
    retroactively resolve an earlier acceptance.
    """
    visible = _attempts_for_acceptance(task, rec)
    problem = rec.get("attribution_problem")
    if problem:
        return None, rec, True, problem
    if rec.get("attempt_id") or rec.get("job_id"):
        matches = _match_attempts(task, rec["attempt_id"], rec["job_id"], visible)
        if len(matches) != 1:
            return None, rec, True, "unresolved_execution_binding"
        attempt = matches[0]
        eff = dict(rec)
        eff["attempt_id"] = rec["attempt_id"] or attempt["attempt_id"]
        eff["job_id"] = rec["job_id"] or attempt["job_id"]
        return attempt, eff, False, None
    if visible:
        fp = rec.get("artifact_fingerprint")
        if fp:
            fp_matches = [a for a in visible if _attempt_matches_fingerprint(a, fp)]
            if len(fp_matches) == 1:
                attempt = fp_matches[0]
                eff = dict(rec)
                eff["attempt_id"] = attempt["attempt_id"]
                eff["job_id"] = attempt["job_id"]
                return attempt, eff, False, None
            if len(fp_matches) > 1:
                return None, rec, True, "ambiguous_execution_binding"
        rec_art = rec.get("artifact_id")
        if rec_art and any(
            rec_art in (a.get("artifacts") or ()) or rec_art in (a.get("artifact_fingerprints") or {})
            for a in visible
        ):
            return None, rec, True, "unresolved_execution_binding"
        declared_author = rec.get("author") or rec.get("authored_by")
        worker_ids = [
            x for a in visible for x in (a.get("author"), a.get("authored_by"), a.get("model")) if x
        ]
        author_matches_worker = declared_author is not None and any(
            _same_model(declared_author, w) for w in worker_ids
        )
        if rec.get("explicit_provider") == "human" and not author_matches_worker:
            return None, rec, False, None
        if (
            rec.get("explicit_attribution")
            and rec.get("attribution_kind") in ("local", "frontier", "mixed")
            and declared_author is not None
            and not author_matches_worker
        ):
            return None, rec, False, None
        return None, rec, True, "unresolved_execution_binding"
    return None, rec, False, None


def _apply_event(
    task: dict[str, Any],
    event: dict[str, Any],
    warnings: list[dict[str, Any]],
    *,
    seen_refs: dict[str, str] | None = None,
    strict_findings: list[dict[str, Any]] | None = None,
) -> None:
    etype = event["event_type"]
    task_id = event["task_id"]
    if etype == "task_registered":
        if not task["registered"]:
            # Freeze the initial estimate once; later registrations cannot silently mutate it.
            raw = event.get("estimated_effort_weight")
            weight = _positive_num(raw)
            if raw is not None and weight is None:
                task["invalid_weight"] = True
            if event.get("eligibility") in _ELIGIBILITY_VALUES:
                task["eligibility"] = event["eligibility"]
            task["registered"] = True
            task["estimated_effort_weight"] = weight
            task["effective_weight"] = weight
        if rev := _str(event.get("revision")):
            task["revisions"].add(rev)
    elif etype == "scope_change":
        raw = event.get("effective_weight")
        if raw is not None:
            weight = _positive_num(raw)
            if weight is None:
                task["invalid_weight"] = True
            else:
                task["effective_weight"] = weight
        task["scope_changes"] += 1
    elif etype == "attempt_recorded":
        aid = _str(event.get("attempt_id"))
        jid = _str(event.get("job_id"))
        if aid or jid:
            # Duplicate deliveries of the SAME event share both identities and are dropped.
            # A differing job_id with a reused attempt_id (synthetic fixtures) is kept: the
            # compound identity is the honest dedupe key, and events lacking both are never dropped.
            dedupe = (aid or "", jid or "")
            if dedupe in task["seen_attempts"]:
                return
            task["seen_attempts"].add(dedupe)
            key = f"{aid or ''}|{jid or ''}|{task['attempts']}"
        else:
            key = f"_seq_{task['attempts']}"
        task["attempt_map"][key] = _new_attempt(event, key)
        task["attempts"] += 1
        attempt = task["attempt_map"][key]
        if attempt["local"] is not None:
            task["local"] = attempt["local"]
        for prop in ("provider", "model", "agent", "context_delivery_state"):
            value = _str(event.get(prop))
            if value is not None:
                task[prop] = value
        if attempt["execution_s"] is not None:
            task["execution_s"] += attempt["execution_s"]
            if attempt["local"] is True:
                task["local_seconds"] = task.get("local_seconds", 0) + attempt["execution_s"]
        if attempt["queue_s"] is not None:
            task["queue_s"] += attempt["queue_s"]
        if (v := _int(event.get("input_tokens"))) is not None:
            task["input_tokens"] = (task["input_tokens"] or 0) + v
        if (v := _int(event.get("output_tokens"))) is not None:
            task["output_tokens"] = (task["output_tokens"] or 0) + v
        if (v := finite(event.get("cost_usd"))) is not None:
            task["cost_usd"] = (task["cost_usd"] or 0.0) + v
        task["generated_artifacts"] = sorted(set(task["generated_artifacts"]) | set(attempt["artifacts"]))
        # Attempts may only ESTABLISH eligibility when nothing declared it yet (registration
        # wins; a declared eligibility is never silently overwritten by an attempt).
        if task["eligibility"] == "unknown":
            if (elig := _str(event.get("eligibility"))) in _ELIGIBILITY_VALUES:
                task["eligibility"] = elig
    elif etype == "acceptance_recorded":
        _apply_acceptance(task, event, warnings, strict_findings=strict_findings)
    elif etype == "acceptance_revoked":
        aid = _str(event.get("acceptance_id"))
        artifact = _str(event.get("artifact_id"))
        for rec in task["acceptances"].values():
            if rec["status"] != "active":
                continue
            if (aid and rec["acceptance_id"] == aid) or (artifact and rec["artifact_id"] == artifact) \
                    or (not aid and not artifact):
                rec["status"] = "revoked"
    elif etype == "artifact_superseded":
        aid = _str(event.get("superseded_acceptance_id")) or _str(event.get("acceptance_id"))
        artifact = _str(event.get("artifact_id"))
        for rec in task["acceptances"].values():
            if rec["status"] != "active":
                continue
            if (aid and rec["acceptance_id"] == aid) or (artifact and rec["artifact_id"] == artifact):
                rec["status"] = "superseded"
    elif etype == "lead_takeover":
        task["takeover_reason"] = _str(event.get("takeover_reason"))
        # Eligible tasks stay in the D denominator: a takeover never removes work from scope.
    elif etype == "correction_recorded":
        if (v := finite(event.get("rework_weight"))) is not None:
            task["rework_weight"] = (task["rework_weight"] or 0.0) + v
        if (v := _int(event.get("lead_edits"))) is not None:
            task["lead_edits"] += v
    elif etype == "verification_observed":
        task["verification_events"] += 1
        verdict = (_str(event.get("verification")) or "").strip().lower()
        ref = _str(event.get("evidence_ref"))
        names = {k: _str(event.get(k)) for k in _BINDING_KEYS}
        replay = bool(ref) and any(v["evidence_ref"] == ref and v["names"] != names for v in task["verifications"])
        if replay:
            warnings.append({"code": "verification_replayed", "task_id": task_id,
                             "message": f"evidence {ref} on task {task_id} was already used for something else; it does not count again"})
            if strict_findings is not None and not any(names.values()):
                strict_findings.append({
                    "code": "ambiguous_evidence_replay", "task_id": task_id,
                    "message": f"replayed evidence_ref {ref} on task {task_id} carries no binding names; withdrawal stays fail-closed",
                })
        cross_task_replay = False
        if ref and seen_refs is not None:
            owner_task = seen_refs.get(ref)
            if owner_task is not None and owner_task != task_id:
                cross_task_replay = True
                if strict_findings is not None:
                    strict_findings.append({
                        "code": "cross_task_evidence_replayed", "task_id": task_id,
                        "message": f"evidence_ref {ref} on task {task_id} was already used on task {owner_task}; strict credit denied",
                    })
            elif owner_task is None:
                seen_refs[ref] = task_id
        task["verifications"].append({
            "passed": verdict in _PASS_VERIFICATIONS and not replay, "names": names, "evidence_ref": ref,
            "verifier_model": _str(event.get("verifier_model")), "independent": event.get("independent"),
            "verdict": verdict or None, "verifier_kind": _str(event.get("verifier_kind")), "verifier": _str(event.get("verifier")),
            "tests_executed": _int(event.get("tests_executed")), "checks_skipped": _int(event.get("checks_skipped")),
            "count_invalid": _count_invalid(event, "tests_executed") or _count_invalid(event, "checks_skipped"),
            "replay": replay,
            "cross_task_replay": cross_task_replay,
            "verification_category": _str(event.get("verification_category")),
            "check_kind": _str(event.get("check_kind")),
            "tests_required": event.get("tests_required") is True,
        })
        # Invalidation of an accepted artifact observed during verification.
        if event.get("artifact_changed") is True or event.get("fingerprint_mismatch") is True:
            aid = _str(event.get("acceptance_id"))
            artifact = _str(event.get("artifact_id"))
            for rec in task["acceptances"].values():
                if rec["status"] != "active":
                    continue
                if (aid and rec["acceptance_id"] == aid) or (artifact and rec["artifact_id"] == artifact):
                    rec["status"] = "invalidated_changed"


def _apply_acceptance(
    task: dict[str, Any],
    event: dict[str, Any],
    warnings: list[dict[str, Any]],
    *,
    strict_findings: list[dict[str, Any]] | None = None,
) -> None:
    task_id = event["task_id"]
    key = _acceptance_key(task_id, event)
    fraction = fraction_like(event.get("accepted_fraction"))
    if fraction is None and event.get("accepted_fraction") is not None:
        warnings.append({"code": "invalid_fraction", "task_id": task_id,
                         "message": f"acceptance {key} on task {task_id} has an accepted_fraction outside 0..1; it stays undecided"})
        final = "pending"
    else:
        final = _final_acceptance(event, fraction)
    if final == "rejected":
        fraction = 0.0                      # a rejection earns nothing, whatever fraction came with it
    attr = _resolve_attribution(task, event)
    by = _str(event.get("accepted_by_model"))
    if by and final != "rejected" and attr["model"] == by:
        warnings.append({"code": "self_accepted", "task_id": task_id,
                         "message": f"acceptance {key} on task {task_id} was made by the model that did the work; it stays undecided"})
        final, fraction = "pending", None

    existing = task["acceptances"].get(key)
    aid_conflict = False
    if existing is not None:
        existing_aid = existing["acceptance_id"]
        existing_art = existing["artifact_id"]
        new_art = _str(event.get("artifact_id"))
        if existing_aid and existing_art and new_art and existing_art != new_art:
            aid_conflict = True
            existing["acceptance_id_conflict"] = True
            if strict_findings is not None:
                strict_findings.append({
                    "code": "duplicate_acceptance_id_conflict", "task_id": task_id,
                    "message": f"acceptance_id {existing_aid} on task {task_id} names conflicting artifacts ({existing_art} vs {new_art}); strict credit denied",
                })
        elif existing.get("acceptance_id_conflict"):
            aid_conflict = True
        same = (
            existing["final_acceptance"] == final
            and existing["accepted_fraction"] == fraction
            and existing["attempt_id"] == _str(event.get("attempt_id"))
            and existing["job_id"] == _str(event.get("job_id"))
            and existing["artifact_fingerprint"] == _str(event.get("artifact_fingerprint"))
            and all(existing[k] == attr[k] for k in ("attribution_kind", "local_share", "provider", "model"))
        )
        # A repeated event does not count twice, and one that decides nothing does not undo a decision.
        if same or (final == "pending" and existing["status"] == "active" and existing["final_acceptance"] != "pending"
                    and event.get("final_acceptance") != "pending"):
            return
        existing["status"] = "superseded"  # a replacement decision for the same identity
        hist = 0
        while f"{key}#superseded#{hist}" in task["acceptances"]:
            hist += 1
        task["acceptances"][f"{key}#superseded#{hist}"] = existing  # keep the history honest

    record = {
        "acceptance_id": _str(event.get("acceptance_id")),
        "attempt_id": _str(event.get("attempt_id")),
        "job_id": _str(event.get("job_id")),
        "artifact_id": _str(event.get("artifact_id")),
        "artifact_fingerprint": _str(event.get("artifact_fingerprint")),
        "accepted_revision": _str(event.get("accepted_revision")),
        "provider": attr["provider"],
        "explicit_provider": _str(event.get("provider")),
        "model": attr["model"],
        "event_model": _str(event.get("model")),
        "author": _str(event.get("author")),
        "authored_by": _str(event.get("authored_by")),
        "local": attr["local"],
        "attribution_kind": attr["attribution_kind"],
        "attribution_problem": attr["problem"],
        "explicit_attribution": (
            _str(event.get("attribution_kind")) is not None
            or isinstance(event.get("local"), bool)
            or _str(event.get("provider")) is not None
        ),
        "attempt_keys_at_acceptance": tuple(task["attempt_map"].keys()),
        "local_share": attr["local_share"],
        "accepted_fraction": fraction,
        "final_acceptance": final,
        "status": "active",
        "verified_by_ref": _str(event.get("verified_by_ref")),
        "accepted_by": _str(event.get("accepted_by")) or _str(event.get("accepted_by_model")),
        "acceptance_id_conflict": aid_conflict,
    }
    task["acceptances"][key] = record

    # Explicit supersession channels.
    superseded_by_ref = _str(event.get("supersedes"))
    if superseded_by_ref:
        for rec in task["acceptances"].values():
            if rec is record or rec["status"] != "active":
                continue
            if rec["acceptance_id"] == superseded_by_ref or rec["artifact_id"] == superseded_by_ref:
                rec["status"] = "superseded"
    artifact = record["artifact_id"]
    if event.get("artifact_changed_after_acceptance") is True:
        for rec in task["acceptances"].values():
            if rec is not record and rec["status"] == "active" \
                    and (artifact is None or rec["artifact_id"] == artifact):
                rec["status"] = "invalidated_changed"
    elif artifact and record["accepted_revision"]:
        # An explicit newer revision of the SAME artifact replaces its older acceptance.
        for rec in task["acceptances"].values():
            if rec is not record and rec["status"] == "active" and rec["artifact_id"] == artifact:
                rec["status"] = "superseded"
    if artifact:
        # So does a new decision about the same attempt's artifact, under whatever id, and a decision about other content of it:
        # the content decided on before is no longer there. Parts of one artifact by different attempts stay side by side.
        for rec in task["acceptances"].values():
            if rec is record or rec["status"] != "active" or rec["artifact_id"] != artifact:
                continue
            old, new = rec["artifact_fingerprint"], record["artifact_fingerprint"]
            if (rec["attempt_id"], rec["job_id"]) == (record["attempt_id"], record["job_id"]) and (rec["attempt_id"] or rec["job_id"]) \
                    or (old and new and old != new):
                rec["status"] = "superseded"

    if record["attribution_kind"] == "unknown":
        warnings.append({
            "code": attr["problem"] or "attribution_unknown", "task_id": task_id,
            "message": f"acceptance {key} on task {task_id} " + _PROBLEMS.get(attr["problem"], "has no resolvable attempt/artifact attribution"),
        })
    task["accepted_artifacts"] = sorted(
        set(task["accepted_artifacts"]) | set(_str_list(event.get("accepted_artifacts")))
        | ({artifact} if artifact else set())
    )


def _task_weight(task: dict[str, Any]) -> float | None:
    """The frozen weight in force for a task: latest explicit scope change, else the frozen estimate."""
    return task["effective_weight"] if task["effective_weight"] is not None else task["estimated_effort_weight"]


def _active_acceptances(task: dict[str, Any]) -> list[dict[str, Any]]:
    return [r for r in task["acceptances"].values() if r["status"] == "active"]


def _decision_acceptances(task: dict[str, Any]) -> list[dict[str, Any]]:
    return [r for r in _active_acceptances(task) if r["final_acceptance"] in ("accepted", "partially_accepted", "rejected")]


def _task_acceptance_view(task: dict[str, Any]) -> dict[str, Any]:
    """Task-level acceptance state derived ONLY from active acceptance records."""
    decisions = _decision_acceptances(task)
    if not decisions:
        return {"final_acceptance": "pending", "accepted_fraction": None, "decisions": []}
    kinds = {r["final_acceptance"] for r in decisions}
    if kinds == {"accepted"}:
        final = "accepted"
    elif kinds == {"rejected"}:
        final = "rejected"
    elif kinds == {"partially_accepted"}:
        final = "partially_accepted"
    else:
        final = "partially_accepted"  # mixed decisions on one task are honestly partial overall
    fracs = [r["accepted_fraction"] for r in decisions if r["accepted_fraction"] is not None]
    total = min(1.0, sum(fracs)) if fracs else None
    return {"final_acceptance": final, "accepted_fraction": total, "decisions": decisions}


def _verified(task: dict[str, Any], rec: dict[str, Any]) -> bool:
    """Whether the latest verification that belongs to this acceptance passed, and was not the author's own."""
    lone = len(task["attempt_map"]) == 1 and len(_decision_acceptances(task)) == 1
    verdict = False
    for v in task["verifications"]:
        names = v["names"]
        if not any(names.values()):
            belongs = lone or not v["passed"]          # a result that names nothing: a pass needs an unambiguous task, a failure counts
        else:
            both = [k for k in _BINDING_KEYS if names[k] and rec[k]]
            belongs = bool(both) and all(names[k] == rec[k] for k in both)
            if belongs and both == ["artifact_id"] and rec["artifact_fingerprint"]:
                belongs = not v["passed"]              # same name, content not stated: not proof about this content
        if belongs:
            own = v["independent"] is False or (v["verifier_model"] is not None and v["verifier_model"] == rec["model"])
            if v["passed"] and own:
                continue                               # neither proof nor a withdrawal
            verdict = v["passed"]
    return verdict


def _evidence_detail(task: dict[str, Any], rec: dict[str, Any]) -> tuple[str, bool, bool, bool]:
    """Classify strict evidence for one acceptance.

    Returns ``(evidence_class, has_executed_test_proof, non_succeeded_attempt, has_aid_conflict)``.
    Unresolved failures from a verifier remain unresolved until that same verifier submits valid,
    attributed, independent passing evidence for the same resolved attempt and artifact content
    (and for test obligations, with ``tests_executed > 0``).
    """
    lone = len(task["attempt_map"]) == 1 and len(_decision_acceptances(task)) == 1
    rec_attempt, eff_rec, _unresolved, binding_problem = _resolve_execution_binding(task, rec)
    fp_conflict = _artifact_fingerprint_conflict(rec_attempt, rec)
    authors = _author_identities(rec_attempt, rec)
    non_succeeded = rec_attempt is not None and rec_attempt["process_status"] != "succeeded"
    aid_conflict = bool(rec.get("acceptance_id_conflict"))

    def _klass(v: dict[str, Any]) -> str:
        independent = v["independent"] is True
        checked = v["verifier_model"]
        own = any(_same_model(checked, a) or _same_model(v["verifier"], a) for a in authors)
        verdict = v["verdict"]
        if verdict in _FAILED_VERIFICATIONS:
            return "failed"
        if v["passed"] and v["count_invalid"]:
            return "inconclusive"          # a count that is not a whole number of at least 0 proves nothing
        if verdict == "partial" or (v["passed"] and (v["checks_skipped"] or 0) > 0):
            return "partial"
        if not v["passed"] or v["tests_executed"] == 0:
            return "inconclusive"
        if _requires_executed_tests(v) and not (
            isinstance(v["tests_executed"], int) and v["tests_executed"] > 0
        ):
            return "inconclusive"          # test verification must show meaningful executed tests
        if v["independent"] is False or own:
            return "self_review"
        named = v["names"]
        ver_matches = _match_attempts(task, named["attempt_id"], named["job_id"])
        same_attempt = (
            rec_attempt is not None
            and len(ver_matches) == 1
            and ver_matches[0]["_key"] == rec_attempt["_key"]
        )
        kind = v["verifier_kind"]
        if not same_attempt \
                or eff_rec["artifact_fingerprint"] is None or eff_rec["artifact_fingerprint"] != named["artifact_fingerprint"] \
                or kind not in ("machine", "model", "human") \
                or (v["verifier"] is None and checked is None) \
                or (kind == "model" and (checked is None or not authors)):
            return "unattributed"
        if independent:
            return "independent_review" if kind in ("model", "human") else "independent_check"
        return "check" if kind == "machine" else "unattributed"

    latest_class: dict[tuple, str] = {}
    latest_exec_tests: dict[tuple, bool] = {}
    unresolved_fail: dict[tuple, str | None] = {}
    for v in task["verifications"]:
        if v["replay"]:
            continue
        if v.get("cross_task_replay") and v["passed"]:
            continue
        names = v["names"]
        if any(names.values()):
            both = [k for k in _BINDING_KEYS if names[k] and eff_rec[k]]
            if not both or not all(names[k] == eff_rec[k] for k in both):
                continue
        elif v["passed"] and not lone:
            continue
        vk = (v["verifier_kind"], v["verifier"], v["verifier_model"])
        k = _klass(v)
        if k == "failed":
            # Preserve the strongest outstanding obligation: a generic failure cannot weaken a test obligation.
            if unresolved_fail.get(vk) != "tests_failed":
                unresolved_fail[vk] = "tests_failed" if _requires_executed_tests(v) else "failed"
            latest_class[vk] = "failed"
            latest_exec_tests[vk] = False
        elif unresolved_fail.get(vk):
            can_clear = k in ("independent_review", "independent_check") and (
                unresolved_fail[vk] != "tests_failed"
                or (isinstance(v["tests_executed"], int) and v["tests_executed"] > 0)
            )
            if can_clear:
                unresolved_fail[vk] = None
                latest_class[vk] = k
                latest_exec_tests[vk] = isinstance(v["tests_executed"], int) and v["tests_executed"] > 0
            # else: partial, inconclusive, unattributed, self_review, check, zero-test, or missing fingerprint
            # must NOT erase an unresolved failure from this verifier.
        else:
            latest_class[vk] = k
            latest_exec_tests[vk] = isinstance(v["tests_executed"], int) and v["tests_executed"] > 0

    if any(unresolved_fail.values()):
        return "failed", False, non_succeeded, aid_conflict
    classes = list(latest_class.values())
    chosen = "none"
    for klass in _EVIDENCE_ORDER:
        if klass in classes:
            chosen = klass
            break
    if aid_conflict or non_succeeded or fp_conflict or binding_problem == "locality_conflict":
        return ("failed" if chosen == "failed" else "inconclusive"), False, non_succeeded, aid_conflict
    has_exec_tests = any(
        latest_exec_tests.get(vk, False)
        for vk, k in latest_class.items()
        if k in ("independent_review", "independent_check")
    )
    return chosen, has_exec_tests, non_succeeded, aid_conflict


def _evidence(task: dict[str, Any], rec: dict[str, Any]) -> str:
    """Class of evidence for one acceptance: who proved it, how, on which attempt and content."""
    return _evidence_detail(task, rec)[0]


def _task_credit(task: dict[str, Any]) -> dict[str, Any]:
    """Split a task's accepted weight across attribution buckets.

    Rules (documented): each active decision earns ``weight * accepted_fraction``; when several
    decisions would exceed the task weight, effective fractions are normalized so the task can
    never earn more than 100% of its weight. ``local`` earns share 1.0, ``frontier`` 0.0;
    ``mixed`` with an explicit declared ``local_share`` splits by that share (a declaration, not
    an invention), ``mixed`` without a share lands wholly in the mixed bucket; ``unknown`` lands
    wholly in the unknown bucket. Lead takeovers earn no local credit (the lead did that work)
    but the task stays in every denominator. ``verified`` is the part of the credited weight whose own
    acceptance has a passing verification (:func:`_verified`). ``evidence`` splits the same credited
    weight by the class of proof of :func:`_evidence`; ``strict_local`` is the counted part of it
    (independent review or check, credited as local) and ``accepter_unknown`` is the part nobody says
    who accepted. Both stay ``None`` with no decisions and without a weight.
    """
    view = _task_acceptance_view(task)
    decisions = view["decisions"]
    out = {"local": None, "frontier": None, "mixed": None, "unknown": None,
           "verified": None, "accepted_fraction": view["accepted_fraction"], "final_acceptance": view["final_acceptance"],
           "evidence": None, "strict_local": None, "accepter_unknown": None,
           "unknown_accepter": None, "unknown_author": None, "unresolved_execution_binding": None,
           "independently_accepted": None, "self_accepted": None,
           "strict_and_indep_accepted": None, "strict_and_indep_accepted_local": None,
           "verified_with_tests": None, "verified_without_test_count": None,
           "non_succeeded_accepted": None, "strict_findings": []}
    if not decisions:
        return out
    weight = _task_weight(task)

    def _eff_fraction(rec: dict[str, Any]) -> float:
        # An explicit fraction wins; otherwise the decision state itself is the fraction
        # ("accepted" = fully accepted, "rejected" = nothing accepted). A "partially_accepted"
        # without an explicit fraction is honestly 0 creditable until a fraction is declared.
        if rec["accepted_fraction"] is not None:
            return rec["accepted_fraction"]
        return 1.0 if rec["final_acceptance"] == "accepted" else 0.0

    fracs = [_eff_fraction(r) for r in decisions]
    total = sum(fracs)
    scale = (1.0 / total) if total > 1.0 else 1.0
    takeover = task.get("takeover_reason") is not None
    buckets = {"local": 0.0, "frontier": 0.0, "mixed": 0.0, "unknown": 0.0, "verified": 0.0}
    evidence = dict.fromkeys(EVIDENCE, 0.0)
    strict_local = 0.0
    accepter_unknown = 0.0
    unknown_accepter = 0.0
    unknown_author = 0.0
    unresolved_binding_w = 0.0
    indep_accepted = 0.0
    self_accepted = 0.0
    strict_and_indep = 0.0
    strict_and_indep_local = 0.0
    with_tests = 0.0
    without_test_count = 0.0
    non_succeeded_acc = 0.0
    strict_findings: list[dict[str, Any]] = []
    for rec, frac0 in zip(decisions, fracs):
        frac = frac0 * scale
        kind = rec["attribution_kind"]
        share = rec["local_share"] or 0.0
        if kind == "mixed" and rec["local_share"] is not None:
            buckets["local"] += frac * share
            buckets["frontier"] += frac * (1.0 - share)
        else:
            buckets[kind] += frac
        credited = frac * (1.0 - share) if takeover and kind in ("local", "mixed") else frac
        if _verified(task, rec):
            buckets["verified"] += credited
        klass, has_exec_tests, non_succeeded, aid_conflict = _evidence_detail(task, rec)
        if non_succeeded:
            non_succeeded_acc += credited
            strict_findings.append({
                "code": "non_succeeded_attempt_accepted",
                "task_id": None,
                "message": f"acceptance {rec.get('acceptance_id') or rec.get('artifact_id') or 'default'} binds a non-succeeded attempt; strict credit denied",
            })
        if klass in ("independent_review", "independent_check") and not _verified(task, rec):
            klass = "inconclusive"          # a later blocked result withdrew the older rule's credit; strict never earns more
            has_exec_tests = False
        evidence[klass] += credited
        is_strict = klass in ("independent_review", "independent_check")
        if is_strict:
            if has_exec_tests:
                with_tests += credited
            else:
                without_test_count += credited
            if not takeover:
                strict_local += credited * (rec["local_share"] or 0.0)
        bound_attempt, _, unresolved_binding, binding_problem = _resolve_execution_binding(task, rec)
        fp_conflict = _artifact_fingerprint_conflict(bound_attempt, rec)
        authors = _author_identities(bound_attempt, rec)
        bound_non_succeeded = non_succeeded or (
            bound_attempt is not None and bound_attempt["process_status"] != "succeeded"
        )
        acc_label = rec.get("acceptance_id") or rec.get("artifact_id") or "default"
        if bound_non_succeeded and not non_succeeded:
            non_succeeded_acc += credited
            strict_findings.append({
                "code": "non_succeeded_attempt_accepted",
                "task_id": None,
                "message": f"acceptance {acc_label} binds a non-succeeded attempt; strict credit denied",
            })
        if fp_conflict:
            strict_findings.append({
                "code": "artifact_fingerprint_contradiction",
                "task_id": None,
                "message": f"acceptance {acc_label} claims a fingerprint that contradicts the recorded attempt content; strict credit denied",
            })
        accepter = rec["accepted_by"]
        is_self_acc = accepter is not None and any(_same_model(accepter, cand) for cand in authors)
        is_unknown_acc = accepter is None or is_self_acc
        if is_self_acc:
            self_accepted += credited
        if accepter is None:
            unknown_accepter += credited
        if unresolved_binding:
            unresolved_binding_w += credited
            finding_code = (
                binding_problem
                if binding_problem in ("locality_conflict", "ambiguous_execution_binding")
                else "unresolved_execution_binding"
            )
            strict_findings.append({
                "code": finding_code,
                "task_id": None,
                "message": f"acceptance {acc_label} has an unresolved or contradictory execution binding ({binding_problem or 'unresolved'}); independent acceptance denied",
            })
        if not authors:
            unknown_author += credited
            if not unresolved_binding:
                strict_findings.append({
                    "code": "unknown_author_for_acceptance",
                    "task_id": None,
                    "message": f"acceptance {acc_label} has no known author identity; independent acceptance denied",
                })
        if is_unknown_acc:
            accepter_unknown += credited
        elif (
            not aid_conflict
            and not bound_non_succeeded
            and not unresolved_binding
            and not fp_conflict
            and authors
        ):
            indep_accepted += credited
            if is_strict:
                strict_and_indep += credited
                if not takeover:
                    strict_and_indep_local += credited * (rec["local_share"] or 0.0)
    if weight is None:
        # Unweighted tasks: bucket shares are reported as fractions of accepted work, not weights.
        return {**out, **{k: (round(v, 6) if decisions else None) for k, v in buckets.items()},
                "unweighted": True}
    local_credit = 0.0 if takeover else buckets["local"] * weight
    return {
        "local": round(local_credit, 6),
        "frontier": round(buckets["frontier"] * weight, 6),
        "mixed": round(buckets["mixed"] * weight, 6),
        "unknown": round(buckets["unknown"] * weight, 6),
        "verified": round(buckets["verified"] * weight, 6),
        "evidence": {k: round(v * weight, 6) for k, v in evidence.items()},
        "strict_local": round(strict_local * weight, 6),
        "accepter_unknown": round(accepter_unknown * weight, 6),
        "unknown_accepter": round(unknown_accepter * weight, 6),
        "unknown_author": round(unknown_author * weight, 6),
        "unresolved_execution_binding": round(unresolved_binding_w * weight, 6),
        "independently_accepted": round(indep_accepted * weight, 6),
        "self_accepted": round(self_accepted * weight, 6),
        "strict_and_indep_accepted": round(strict_and_indep * weight, 6),
        "strict_and_indep_accepted_local": round(strict_and_indep_local * weight, 6),
        "verified_with_tests": round(with_tests * weight, 6),
        "verified_without_test_count": round(without_test_count * weight, 6),
        "non_succeeded_accepted": round(non_succeeded_acc * weight, 6),
        "strict_findings": strict_findings,
        "accepted_fraction": view["accepted_fraction"],
        "final_acceptance": view["final_acceptance"],
        "unweighted": False,
    }


def _standing_passes(task: dict[str, Any]) -> list[dict[str, Any]]:
    """The passing results that no later result about the same thing withdrew."""
    latest = {tuple(v["names"].values()): v for v in task["verifications"]}
    return [v for v in latest.values() if v["passed"]]


Tasks = dict[str, dict[str, Any]]


def _fold(
    events: list[dict[str, Any]],
    warnings: list[dict[str, Any]],
    *,
    strict_findings: list[dict[str, Any]] | None = None,
) -> tuple[Tasks, dict[str, Any] | None]:
    """The state of every task after all events, and the last declaration about the whole project."""
    tasks: Tasks = {}
    scope_declared: dict[str, Any] | None = None
    seen_refs: dict[str, str] = {}
    for event in events:
        if event.get("event_type") == "scope_declared":
            scope_declared = event  # last declaration wins; project-level, never a task
            continue
        tid = _str(event.get("task_id"))
        if tid:
            _apply_event(tasks.setdefault(tid, _new_task()), event, warnings,
                         seen_refs=seen_refs, strict_findings=strict_findings)
    return tasks, scope_declared


def _execution(tasks: Tasks) -> dict[str, Any]:
    """Processes and how they ended; never acceptance. Every attempt is counted under exactly one ending."""
    attempts = [a for t in tasks.values() for a in t["attempt_map"].values()]
    ended = Counter(a["process_status"] for a in attempts)
    where = Counter(a["local"] for a in attempts)
    return {
        "jobs_submitted": len(attempts),
        "attempts_started": len(attempts) - ended["deferred"] - ended["blocked"],
        "local_attempts": where[True],
        "remote_attempts": where[False],
        "unknown_locality_attempts": where[None],
        "processes_succeeded": ended["succeeded"],
        "processes_failed": ended["failed"] + ended["error"],
        "processes_cancelled": ended["cancelled"],
        "processes_timed_out": ended["timed_out"],
        "launches_blocked": ended["blocked"],
        "jobs_deferred": ended["deferred"],
        "processes_interrupted": ended["interrupted"],
        "processes_unknown": ended["unknown"],          # nobody saw how they ended, or an older Atlas used another word
        "total_retries": sum(max(0, t["attempts"] - 1) for t in tasks.values()),
    }


def _ran_well(task: dict[str, Any]) -> bool:
    return any(a["process_status"] == "succeeded" for a in task["attempt_map"].values())


def _deliverables(tasks: Tasks) -> dict[str, Any]:
    """Outputs and what was decided about them."""
    verified = {(tid, v["names"]["artifact_id"] or tid, v["names"]["artifact_fingerprint"] or v["names"]["job_id"] or "")
                for tid, t in tasks.items() for v in _standing_passes(t)}
    standing = Counter(r["final_acceptance"] for t in tasks.values() for r in _active_acceptances(t))
    history = Counter(r["status"] for t in tasks.values() for r in t["acceptances"].values())
    return {
        "unique_tasks": len(tasks),
        "generated_artifacts": len({a for t in tasks.values() for a in t["generated_artifacts"]}),
        "verified_artifacts": len(verified),
        "accepted_deliverables": standing["accepted"],
        "partially_accepted_deliverables": standing["partially_accepted"],
        "rejected_deliverables": standing["rejected"],
        "pending_verification": sum(1 for t in tasks.values() if (t["generated_artifacts"] or _ran_well(t)) and t["verification_events"] == 0),
        "pending_acceptance": sum(1 for t in tasks.values() if _ran_well(t) and not _decision_acceptances(t)),
        "superseded_deliverables": history["superseded"] + history["invalidated_changed"],
        "revoked_deliverables": history["revoked"],
    }


CREDIT = ("local", "frontier", "mixed", "unknown")


def _unweighted(credits: dict[str, dict[str, Any]]) -> bool:
    """Some accepted work has no weight, so every total of weights stays unknown."""
    return any(c.get("unweighted") and any((c[k] or 0.0) > 0 for k in CREDIT) for c in credits.values())


def _ownership(tasks: Tasks, credits: dict[str, dict[str, Any]], events: list[dict[str, Any]]) -> dict[str, Any]:
    """Whose accepted work it is. Unweighted tasks report shares, which must never be mixed into sums of weights."""
    weighed = [credits[tid] for tid, t in tasks.items() if _task_weight(t) is not None and not credits[tid].get("unweighted")]
    total = dict.fromkeys(CREDIT) if _unweighted(credits) else {k: round(sum((c[k] or 0.0 for c in weighed), 0.0), 6) for k in CREDIT}
    seen = Counter(e.get("event_type") for e in events if _str(e.get("task_id")) in tasks)
    rework = [t["rework_weight"] for t in tasks.values() if t["rework_weight"] is not None]
    return {
        "accepted_local_weight": total["local"],
        "accepted_frontier_weight": total["frontier"],
        "mixed_contribution_weight": total["mixed"],
        "unknown_attribution_weight": total["unknown"],
        "lead_corrections": seen["correction_recorded"],
        "rework_weight": round(sum(rework), 6) if rework else None,
        "takeovers": seen["lead_takeover"],
        "takeover_tasks": sum(1 for t in tasks.values() if t["takeover_reason"] is not None),
    }


def _all_weighted(tasks: list[dict[str, Any]]) -> bool:
    return bool(tasks) and all((_task_weight(t) or 0) > 0 and t["registered"] and not t["invalid_weight"] for t in tasks)


def _eligible_workload(tasks: Tasks, credits: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """How much of the work that a local model could do was accepted from one."""
    eligible = [t for t in tasks.values() if t["eligibility"] in ("eligible", "conditional")]
    if all(t["eligibility"] != "unknown" for t in tasks.values()) and _all_weighted(eligible):
        total_eligible_weight = round(sum(_task_weight(t) for t in eligible), 6)
        accepted_eligible_weight = round(
            sum(credits[tid]["local"] or 0.0 for tid, t in tasks.items()
                if t["eligibility"] in ("eligible", "conditional")), 6
        )
        d_ratio = round(accepted_eligible_weight / total_eligible_weight, 4) if total_eligible_weight else None
        return {
            "measurable": True,
            "ratio": d_ratio,
            "accepted_local_eligible_weight": accepted_eligible_weight,
            "total_eligible_weight": total_eligible_weight,
            "reason": "All eligible tasks carry frozen weights > 0 and known eligibility.",
        }
    return {
        "measurable": False,
        "ratio": None,
        "accepted_local_eligible_weight": None,
        "total_eligible_weight": None,
        "reason": "Requires every task to have known eligibility and every eligible task to be registered with a frozen weight > 0.",
    }


def _scope_complete(scope_declared: dict[str, Any] | None) -> bool:
    """Registration is not coverage: only an explicit declaration says that there is no other work."""
    return bool(scope_declared and scope_declared.get("coverage_scope") == "declared_complete" and scope_declared.get("external_unknown_work") is False)


def _whole_project(tasks: Tasks, credits: dict[str, dict[str, Any]], scope_declared: dict[str, Any] | None) -> dict[str, Any]:
    if _scope_complete(scope_declared) and _all_weighted(list(tasks.values())):
        total_project_weight = round(sum(_task_weight(t) for t in tasks.values()), 6)
        accepted_local_weight = round(
            sum(c["local"] or 0.0 for c in credits.values()), 6
        )
        e_ratio = round(accepted_local_weight / total_project_weight, 4) if total_project_weight else None
        return {
            "measurable": True,
            "ratio": e_ratio,
            "accepted_local_weight": accepted_local_weight,
            "total_project_weight": total_project_weight,
            "reason": "An explicit scope_declared confirmed complete coverage with no unknown external work; "
                      "every task is registered and carries a frozen weight > 0.",
        }
    return {
        "measurable": False,
        "ratio": None,
        "accepted_local_weight": None,
        "total_project_weight": None,
        "reason": "Whole-project coverage requires an explicit scope_declared event with "
                  "coverage_scope=declared_complete and external_unknown_work=false, plus every task "
                  "registered with a frozen weight > 0. Registered weights alone cannot account for "
                  "unknown external work.",
    }


def _strict(credits: dict[str, dict[str, Any]], weighted: list[str], accepted_total: float,
            measurable: bool, *, strict_findings: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Build the strictly_verified_coverage section from pre-computed task credits."""
    findings = list(strict_findings or [])
    for tid in weighted:
        for f in credits[tid].get("strict_findings") or []:
            findings.append({**f, "task_id": f.get("task_id") or tid})
    if not (measurable and accepted_total > 0):
        return {
            "measurable": False,
            "ratio": None,
            "verified_accepted_weight": None,
            "verified_local_weight": None,
            "total_accepted_weight": accepted_total,
            "by_evidence": None,
            "accepter_unknown_weight": None,
            "unknown_accepter_weight": None,
            "unknown_author_weight": None,
            "unresolved_execution_binding_weight": None,
            "independently_accepted_weight": None,
            "self_accepted_weight": None,
            "strictly_verified_and_independently_accepted_weight": None,
            "strictly_verified_and_independently_accepted_ratio": None,
            "strictly_verified_and_independently_accepted_local_weight": None,
            "verified_with_executed_tests_weight": None,
            "verified_without_test_count_weight": None,
            "non_succeeded_attempt_accepted_weight": None,
            "integrity_findings": findings,
            "reason": _STRICT_REASON,
        }
    by_evidence = dict.fromkeys(EVIDENCE, 0.0)
    strict_local = 0.0
    accepter_unknown = 0.0
    unknown_accepter = 0.0
    unknown_author = 0.0
    unresolved_binding_w = 0.0
    indep_accepted = 0.0
    self_accepted = 0.0
    strict_and_indep = 0.0
    strict_and_indep_local = 0.0
    with_tests = 0.0
    without_test_count = 0.0
    non_succeeded_acc = 0.0
    for tid in weighted:
        classes = credits[tid].get("evidence")
        if not classes:
            continue
        for klass, amount in classes.items():
            by_evidence[klass] += amount
        strict_local += credits[tid]["strict_local"] or 0.0
        accepter_unknown += credits[tid]["accepter_unknown"] or 0.0
        unknown_accepter += credits[tid]["unknown_accepter"] or 0.0
        unknown_author += credits[tid]["unknown_author"] or 0.0
        unresolved_binding_w += credits[tid]["unresolved_execution_binding"] or 0.0
        indep_accepted += credits[tid]["independently_accepted"] or 0.0
        self_accepted += credits[tid]["self_accepted"] or 0.0
        strict_and_indep += credits[tid]["strict_and_indep_accepted"] or 0.0
        strict_and_indep_local += credits[tid]["strict_and_indep_accepted_local"] or 0.0
        with_tests += credits[tid]["verified_with_tests"] or 0.0
        without_test_count += credits[tid]["verified_without_test_count"] or 0.0
        non_succeeded_acc += credits[tid]["non_succeeded_accepted"] or 0.0
    by_evidence = {k: round(v, 6) for k, v in by_evidence.items()}
    strict_verified = round(sum(by_evidence[k] for k in ("independent_review", "independent_check")), 6)
    strict_and_indep_r = round(strict_and_indep, 6)
    return {
        "measurable": True,
        "ratio": (round(strict_verified / accepted_total, 4) if accepted_total else None),
        "verified_accepted_weight": strict_verified,
        "verified_local_weight": round(strict_local, 6),
        "total_accepted_weight": accepted_total,
        "by_evidence": by_evidence,
        "accepter_unknown_weight": round(accepter_unknown, 6),
        "unknown_accepter_weight": round(unknown_accepter, 6),
        "unknown_author_weight": round(unknown_author, 6),
        "unresolved_execution_binding_weight": round(unresolved_binding_w, 6),
        "independently_accepted_weight": round(indep_accepted, 6),
        "self_accepted_weight": round(self_accepted, 6),
        "strictly_verified_and_independently_accepted_weight": strict_and_indep_r,
        "strictly_verified_and_independently_accepted_ratio": (
            round(strict_and_indep_r / accepted_total, 4) if accepted_total else None
        ),
        "strictly_verified_and_independently_accepted_local_weight": round(strict_and_indep_local, 6),
        "verified_with_executed_tests_weight": round(with_tests, 6),
        "verified_without_test_count_weight": round(without_test_count, 6),
        "non_succeeded_attempt_accepted_weight": round(non_succeeded_acc, 6),
        "integrity_findings": findings,
        "reason": _STRICT_REASON,
    }


def _coverage(tasks: Tasks, credits: dict[str, dict[str, Any]], scope_declared: dict[str, Any] | None,
              accepted_local_weight: float | None, whole_project: dict[str, Any],
              *, strict_findings: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Registered, declared complete, and independently verified: three questions with three answers."""
    registered_tasks = [t for t in tasks.values() if t["registered"]]
    unregistered_tasks = len(tasks) - len(registered_tasks)
    invalid_weight_tasks = sum(1 for t in tasks.values() if t["invalid_weight"])
    registered_weighted = [t for t in registered_tasks if _task_weight(t) is not None and _task_weight(t) > 0]
    total_registered_weight = round(sum(_task_weight(t) for t in registered_weighted), 6) if registered_weighted else None
    original_weights = [t["estimated_effort_weight"] for t in registered_weighted]
    original_registered_weight = round(sum(original_weights), 6) if original_weights and None not in original_weights else None

    def _accepted(tid: str) -> float:
        return sum(credits[tid][k] or 0.0 for k in CREDIT)

    # Weight totals only: unweighted acceptance fractions are never mixed in.
    weighted = [tid for tid, t in tasks.items() if _task_weight(t) is not None]
    accepted_total = round(sum(_accepted(tid) for tid in weighted), 6)
    # Registered coverage compares like with like: only registered tasks count above the line as well as below it.
    accepted_registered = round(sum(_accepted(tid) for tid in weighted if tasks[tid]["registered"]), 6)
    accepted_unregistered = round(accepted_total - accepted_registered, 6)
    # Accepted-but-never-verified weight stays in the denominator.
    verified_accepted_weight: float | None = None
    measurable_verified = False
    if accepted_total > 0 and not _unweighted(credits):
        verified_accepted_weight = round(sum(credits[tid]["verified"] or 0.0 for tid in weighted), 6)
        measurable_verified = True
    strictly_verified_coverage = _strict(credits, weighted, accepted_total,
                                          measurable_verified and verified_accepted_weight is not None and accepted_total > 0,
                                          strict_findings=strict_findings)
    return {
        "registered_workload_coverage": {
            "measurable": bool(registered_weighted) and invalid_weight_tasks == 0,
            "ratio": (round(accepted_registered / total_registered_weight, 4)
                      if registered_weighted and total_registered_weight and invalid_weight_tasks == 0 else None),
            "accepted_local_weight": accepted_local_weight,
            "accepted_registered_weight": accepted_registered,
            "accepted_unregistered_weight": accepted_unregistered,
            "total_registered_weight": total_registered_weight,
            "original_registered_weight": original_registered_weight,   # before any scope change
            "registered_tasks": len(registered_tasks),
            "unregistered_tasks": unregistered_tasks,
            "reason": "Accepted weight of registered tasks over the weight of registered tasks. Accepted work that was "
                      "never registered is reported beside it, and unknown external work is not covered.",
        },
        "declared_complete_project_coverage": whole_project,
        "independently_verified_coverage": {
            "measurable": measurable_verified and verified_accepted_weight is not None and accepted_total > 0,
            "ratio": (round(verified_accepted_weight / accepted_total, 4)
                      if verified_accepted_weight is not None and accepted_total else None),
            "verified_accepted_weight": verified_accepted_weight,
            "total_accepted_weight": accepted_total,
            "reason": "Accepted weight whose own artifact, job or attempt has a passing latest verification, over all accepted weight.",
        },
        "strictly_verified_coverage": strictly_verified_coverage,
        "unknown_external_work": not _scope_complete(scope_declared),
    }


def _usage(tasks: Tasks) -> dict[str, Any]:
    in_tok = sum(t["input_tokens"] for t in tasks.values() if t["input_tokens"] is not None)
    out_tok = sum(t["output_tokens"] for t in tasks.values() if t["output_tokens"] is not None)
    cost_vals = [t["cost_usd"] for t in tasks.values() if t["cost_usd"] is not None]
    tokens_observed = any(t["input_tokens"] is not None or t["output_tokens"] is not None for t in tasks.values())
    return {
        "input_tokens": in_tok if tokens_observed else None,
        "output_tokens": out_tok if tokens_observed else None,
        "cost_usd": round(sum(cost_vals), 6) if cost_vals else None,
        "tokens_observed": tokens_observed,
        "cost_observed": bool(cost_vals),
        "note": _NO_USAGE_NOTE,
    }


def _task_rows(tasks: Tasks) -> dict[str, Any]:
    rows = {}
    for tid, t in sorted(tasks.items()):
        view = _task_acceptance_view(t)
        rows[tid] = {
            "registered": t["registered"],
            "estimated_effort_weight": t["estimated_effort_weight"],
            "effective_weight": t["effective_weight"],
            "scope_changes": t["scope_changes"],
            "attempts": t["attempts"],
            "retries": max(0, t["attempts"] - 1),
            "local": t["local"],
            "provider": t["provider"],
            "model": t["model"],
            "agent": t["agent"],
            "execution_s": round(t["execution_s"], 2),
            "queue_s": round(t["queue_s"], 2),
            "eligibility": t["eligibility"],
            "final_acceptance": view["final_acceptance"],
            "accepted_fraction": view["accepted_fraction"],
            "generated_artifacts": t["generated_artifacts"],
            "accepted_artifacts": t["accepted_artifacts"],
        }
    return rows


def summarize(
    events: list[dict[str, Any]],
    *,
    project: str = "",
    revision: str | None = None,
    warnings: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Aggregate events into strictly separated measurement sections.

    ``execution`` counts processes, ``deliverables`` counts outputs, ``contribution`` counts
    owned/accepted work, ``coverage`` separates registered / declared-complete / independently
    verified scopes. Unknown data stays unknown (None / measurable: False). No section derives
    frontier savings from wall time or fabricates monetary figures. ``warnings`` may carry
    corrupt-entry warnings from :func:`load_events_resilient`; internal findings (such as
    unresolvable attribution) are appended by this function.
    """
    internal_warnings: list[dict[str, Any]] = []
    strict_findings: list[dict[str, Any]] = []
    tasks, scope_declared = _fold(events, internal_warnings, strict_findings=strict_findings)
    credits = {tid: _task_credit(t) for tid, t in tasks.items()}
    ran, made, owned = _execution(tasks), _deliverables(tasks), _ownership(tasks, credits, events)
    whole = _whole_project(tasks, credits, scope_declared)
    local_weight = whole["accepted_local_weight"] if whole["measurable"] else owned["accepted_local_weight"]
    owned["accepted_local_weight"] = local_weight
    lead_edits = sum(t["lead_edits"] for t in tasks.values())
    return {
        "project": project,
        "revision": revision,
        "scope_changes": sum(t["scope_changes"] for t in tasks.values()),
        "A_jobs": {
            "attempted": sum(1 for t in tasks.values() if t["attempts"] >= 1),
            **{k: ran[k] for k in ("attempts_started", "local_attempts", "remote_attempts")},
            "succeeded": ran["processes_succeeded"],
            "failed": ran["processes_failed"],
            "cancelled": ran["processes_cancelled"],
            "timed_out": ran["processes_timed_out"],
            "blocked": ran["launches_blocked"],
            "deferred": ran["jobs_deferred"],
            "unique_deliverables": made["generated_artifacts"],
            "total_retries": ran["total_retries"],
        },
        "B_local_execution_time_s": round(sum(t.get("local_seconds", 0) for t in tasks.values()), 2),
        "C_accepted_local_implementation": {
            "deliverable_count": made["accepted_deliverables"],
            # local credit whose task has no frozen weight leaves the sum unknown; no local credit at all is a known zero
            "accepted_weight": local_weight if any((c["local"] or 0) > 0 for c in credits.values()) else 0.0,
            "partially_accepted_count": sum(1 for t in tasks.values() if any(r["final_acceptance"] == "partially_accepted" for r in _decision_acceptances(t))),
        },
        "D_accepted_eligible_workload": _eligible_workload(tasks, credits),
        "E_whole_project_contribution": whole,
        "execution": ran,
        "deliverables": made,
        "contribution": owned,
        "coverage": _coverage(tasks, credits, scope_declared, local_weight, whole, strict_findings=strict_findings),
        "F_frontier_lead_work": {
            "lead_tasks": sum(1 for t in tasks.values() if t["takeover_reason"] is not None or t["lead_edits"] > 0 or t["rework_weight"] is not None),
            "takeover_count": owned["takeovers"],
            "takeover_tasks": owned["takeover_tasks"],
            "correction_count": owned["lead_corrections"],
            "lead_edits": lead_edits,
        },
        "G_rework_and_corrections": {
            "rejected_count": made["rejected_deliverables"],
            "total_retries": ran["total_retries"],
            "rework_weight": owned["rework_weight"],
            "lead_edits": lead_edits,
        },
        "H_observed_usage_and_cost": _usage(tasks),
        "context_gaps": sum(1 for t in tasks.values() if t["context_delivery_state"] is not None
                            and t["context_delivery_state"].strip().lower() not in ("complete", "full", "ok", "delivered", "retrieved")),
        "ledger_warnings": list(warnings or []) + internal_warnings,
        "tasks": _task_rows(tasks),
    }


# --------------------------------------------------------------------------- render


def _fmt(value: Any, *, unobserved: str = "unmeasurable") -> str:
    if value is None:
        return unobserved
    if isinstance(value, float):
        return f"{value:g}"
    return str(value)


def render_markdown(summary: dict[str, Any]) -> str:
    """Render a summary as a concise, honest Markdown report (execution / deliverables / contribution / coverage)."""
    a = summary.get("A_jobs") or {}
    ex = summary.get("execution") or {}
    dl = summary.get("deliverables") or {}
    co = summary.get("contribution") or {}
    cv = summary.get("coverage") or {}
    c = summary.get("C_accepted_local_implementation") or {}
    d = summary.get("D_accepted_eligible_workload") or {}
    e = summary.get("E_whole_project_contribution") or {}
    f = summary.get("F_frontier_lead_work") or {}
    g = summary.get("G_rework_and_corrections") or {}
    h = summary.get("H_observed_usage_and_cost") or {}
    rw = cv.get("registered_workload_coverage") or {}
    iv = cv.get("independently_verified_coverage") or {}
    sv = cv.get("strictly_verified_coverage") or {}
    ev = sv.get("by_evidence")
    ev_row = ("| evidence by class | yes | "
              + ", ".join(f"{k} {_fmt(v)}" for k, v in ev.items() if (v or 0) > 0) + " |") if ev else None

    lines = [
        f"# Contribution summary{f' — {summary["project"]}' if summary.get('project') else ''}",
        "",
        "## Execution (process outcomes, independent of acceptance)",
        "| Metric | Value |",
        "| --- | --- |",
        f"| jobs submitted / attempts started | {ex.get('jobs_submitted', a.get('attempted', 0))} / {ex.get('attempts_started', a.get('attempts_started', 0))} |",
        f"| local / remote / unknown-locality attempts | "
        f"{ex.get('local_attempts', a.get('local_attempts', 0))} / {ex.get('remote_attempts', 0)} / {ex.get('unknown_locality_attempts', 0)} |",
        f"| processes succeeded / failed / cancelled | "
        f"{ex.get('processes_succeeded', a.get('succeeded', 0))} / {ex.get('processes_failed', a.get('failed', 0))} / {ex.get('processes_cancelled', a.get('cancelled', 0))} |",
        f"| processes timed out / interrupted | {ex.get('processes_timed_out', a.get('timed_out', 0))} / {ex.get('processes_interrupted', 0)} |",
        f"| launches blocked / jobs deferred | {ex.get('launches_blocked', a.get('blocked', 0))} / {ex.get('jobs_deferred', a.get('deferred', 0))} |",
        f"| retries / unique deliverables | {ex.get('total_retries', a.get('total_retries', 0))} / {dl.get('generated_artifacts', a.get('unique_deliverables', 0))} | ",
        f"| observed local wall time | {_fmt(summary.get('B_local_execution_time_s'), unobserved='unobserved')} s |",
        "",
        "## Deliverables (outputs and their states)",
        "| Metric | Value |",
        "| --- | --- |",
        f"| tasks / generated artifacts / verified artifacts | "
        f"{dl.get('unique_tasks', 0)} / {dl.get('generated_artifacts', 0)} / {dl.get('verified_artifacts', 0)} |",
        f"| accepted / partially accepted / rejected | "
        f"{dl.get('accepted_deliverables', c.get('deliverable_count', 0))} / "
        f"{dl.get('partially_accepted_deliverables', c.get('partially_accepted_count', 0))} / "
        f"{dl.get('rejected_deliverables', g.get('rejected_count', 0))} |",
        f"| pending acceptance / pending verification | {dl.get('pending_acceptance', 0)} / {dl.get('pending_verification', 0)} |",
        f"| superseded / revoked | {dl.get('superseded_deliverables', 0)} / {dl.get('revoked_deliverables', 0)} |",
        "",
        "## Contribution (owned accepted work)",
        "| Metric | Value |",
        "| --- | --- |",
        f"| accepted local weight | {_fmt(co.get('accepted_local_weight'), unobserved='unweighted')} |",
        f"| accepted frontier weight | {_fmt(co.get('accepted_frontier_weight'), unobserved='unweighted')} |",
        f"| mixed / unknown attribution weight | {_fmt(co.get('mixed_contribution_weight'), unobserved='unweighted')} / "
        f"{_fmt(co.get('unknown_attribution_weight'), unobserved='unweighted')} |",
        f"| rework weight / lead corrections / lead edits | "
        f"{_fmt(co.get('rework_weight'), unobserved='unobserved')} / {co.get('lead_corrections', f.get('correction_count', 0))} / "
        f"{f.get('lead_edits', 0)} |",
        f"| takeovers (events / tasks) | {co.get('takeovers', f.get('takeover_count', 0))} / {co.get('takeover_tasks', f.get('takeover_tasks', 0))} |",
        "",
        "## Coverage scopes",
        "| Scope | Measurable | Value |",
        "| --- | --- | --- |",
        f"| registered workload | {'yes' if rw.get('measurable') else 'no'} | "
        f"{_fmt(rw.get('ratio')) if rw.get('measurable') else 'unmeasurable — ' + str(rw.get('reason', ''))} |",
        f"| declared-complete project | {'yes' if e.get('measurable') else 'no'} | "
        f"{_fmt(e.get('ratio')) if e.get('measurable') else 'unmeasurable — ' + str(e.get('reason', ''))} |",
        f"| verified, older rule | {'yes' if iv.get('measurable') else 'no'} | "
        f"{_fmt(iv.get('ratio')) if iv.get('measurable') else 'unmeasurable — ' + str(iv.get('reason', ''))} |",
        f"| strictly verified | {'yes' if sv.get('measurable') else 'no'} | "
        f"{_fmt(sv.get('ratio')) if sv.get('measurable') else 'unmeasurable — ' + str(sv.get('reason', ''))} |",
        *([f"| strictly verified & independently accepted | yes | "
           f"{_fmt(sv.get('strictly_verified_and_independently_accepted_ratio'))} "
           f"({_fmt(sv.get('strictly_verified_and_independently_accepted_weight'))} of {_fmt(sv.get('total_accepted_weight'))}; "
           f"with executed tests {_fmt(sv.get('verified_with_executed_tests_weight'))}, "
           f"without test count {_fmt(sv.get('verified_without_test_count_weight'))}) |"] if sv.get("measurable") else []),
        *([ev_row] if ev_row else []),
        f"| accepted eligible workload | {'yes' if d.get('measurable') else 'no'} | "
        f"{_fmt(d.get('ratio')) if d.get('measurable') else 'unmeasurable — ' + str(d.get('reason', ''))} |",
        f"| unknown external work | {'yes' if cv.get('unknown_external_work') else 'no'} | declared absent only via scope_declared |",
        "",
        f"> {_NO_USAGE_NOTE}",
        "",
    ]
    return "\n".join(lines)


def render_cli(summary: dict[str, Any]) -> str:
    """Concise human-readable CLI report answering the operator questions."""
    a = summary.get("A_jobs") or {}
    ex = summary.get("execution") or {}
    dl = summary.get("deliverables") or {}
    co = summary.get("contribution") or {}
    cv = summary.get("coverage") or {}
    d = summary.get("D_accepted_eligible_workload") or {}
    e = summary.get("E_whole_project_contribution") or {}
    iv = cv.get("independently_verified_coverage") or {}
    sv = cv.get("strictly_verified_coverage") or {}
    h = summary.get("H_observed_usage_and_cost") or {}
    lines = [
        "Contribution report",
        f"1. Local AI: {ex.get('local_attempts', 0)} local attempts; accepted local weight "
        f"{_fmt(co.get('accepted_local_weight'), unobserved='unweighted')}"
        + (f" (eligible-workload ratio {_fmt(d.get('ratio'))})" if d.get("measurable") else " (eligible ratio unmeasurable)"),
        f"2. Jobs: {ex.get('processes_succeeded', a.get('succeeded', 0))} succeeded, "
        f"{ex.get('processes_failed', a.get('failed', 0))} failed, "
        f"{ex.get('processes_cancelled', a.get('cancelled', 0))} cancelled, "
        f"{ex.get('processes_timed_out', a.get('timed_out', 0))} timed out, "
        f"{ex.get('launches_blocked', a.get('blocked', 0))} blocked, "
        f"{ex.get('jobs_deferred', a.get('deferred', 0))} deferred"
        + (f", {ex['processes_unknown']} with an unknown ending" if ex.get("processes_unknown") else ""),
        f"3. Deliverables: {dl.get('accepted_deliverables', 0)} accepted, "
        f"{dl.get('partially_accepted_deliverables', 0)} partially accepted, "
        f"{dl.get('rejected_deliverables', 0)} rejected, "
        f"{dl.get('pending_acceptance', 0)} pending acceptance, "
        f"{dl.get('pending_verification', 0)} pending verification",
        f"4. Rework: rework weight {_fmt(co.get('rework_weight'), unobserved='unobserved')}, "
        f"{co.get('lead_corrections', 0)} corrections, {ex.get('total_retries', a.get('total_retries', 0))} retries",
        f"5. Unknown attribution weight: {_fmt(co.get('unknown_attribution_weight'), unobserved='unweighted')}; "
        f"frontier accepted weight {_fmt(co.get('accepted_frontier_weight'), unobserved='unweighted')}",
        f"6. Lead work: {co.get('takeover_tasks', 0)} taken-over tasks, {co.get('takeovers', 0)} takeover events",
        f"7. Whole-project coverage: "
        + (f"{_fmt(e.get('ratio'))}" if e.get("measurable") else "unmeasurable (no explicit complete-coverage declaration)"),
        f"8. Verified accepted weight, older rule: "
        f"{_fmt(iv.get('verified_accepted_weight'), unobserved='unobserved')} of "
        f"{_fmt(iv.get('total_accepted_weight'), unobserved='unobserved')}",
        f"9. Observed usage: tokens {_fmt(h.get('input_tokens'), unobserved='unobserved')} in / "
        f"{_fmt(h.get('output_tokens'), unobserved='unobserved')} out; cost {_fmt(h.get('cost_usd'), unobserved='unobserved')} "
        f"(unobserved stays null; never estimated)",
        f"10. Strictly verified accepted weight: "
        f"{_fmt(sv.get('verified_accepted_weight'), unobserved='unobserved')} of "
        f"{_fmt(sv.get('total_accepted_weight'), unobserved='unobserved')}"
        + (" (" + ", ".join(f"{k} {_fmt(v)}" for k, v in sv["by_evidence"].items() if (v or 0) > 0) + ")"
           if sv.get("by_evidence") else "")
        + (f"; independently accepted {_fmt(sv.get('independently_accepted_weight'))}, "
           f"with executed tests {_fmt(sv.get('verified_with_executed_tests_weight'))}, "
           f"without test count {_fmt(sv.get('verified_without_test_count_weight'))}"
           if sv.get("measurable") else ""),
    ]
    if summary.get("ledger_warnings"):
        lines.append(f"Warnings: {len(summary['ledger_warnings'])} (see ledger_warnings in JSON output)")
    return "\n".join(lines)
