"""Compact worker result contract and deterministic checks.

Purpose: reduce the context a lead/reviewer must consume per worker without hiding anything.
Complete evidence is ALWAYS preserved separately (the full job record and result handle stay
on disk); the compact contract is a navigable summary with explicit expansion references.

Rules:
- Standard library only. No new services, no databases, no cloud calls.
- Deterministic checks are Atlas-defined and declarative. Commands embedded in worker output
  are NEVER executed.
- Unknown stays unknown: missing fields are reported as ``"unknown"``, never invented.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any
from .platforms import is_link

COMPACT_SCHEMA_VERSION = "compact-result/1"
_UNKNOWN = "unknown"
MAX_DIFF_BYTES = 8000


# --------------------------------------------------------------------------- compact result


def build_compact_result(record: dict, *, preview_bytes: int = 400) -> dict:
    """Summarize one finished job record into the compact result contract.

    The full evidence (job record JSON, result handle, delivery manifest) is retained by the
    runner; this contract points at it instead of duplicating it.
    """
    if not isinstance(record, dict):
        raise ValueError("record must be the job record dict")
    job_id = record.get("job_id") or _UNKNOWN
    result = record.get("result") or {k: record.get(k) for k in ("handle", "expires_at", "compact")}      # shown to callers one way, stored the other
    output = record.get("output") or {}
    delivery = record.get("delivery") or {}
    status = record.get("status") or _UNKNOWN

    risks: list[str] = []
    if record.get("truncated"):
        risks.append("result was truncated; expanded form is required for a final decision")
    if (output or {}).get("missing_bytes"):
        risks.append(f"{output['missing_bytes']} bytes of the worker log were not kept (size limit)")
    if (output or {}).get("still_open"):
        risks.append("a leftover process held the worker output open when the job ended")
    if record.get("cancel_requested"):
        risks.append("cancellation was requested; the outcome may be partial")

    missing_context: list[str] = []
    if isinstance(delivery, dict):
        state = delivery.get("state")
        if state not in (None, "complete", "delivered", "ok"):
            missing_context.append(f"delivery state: {state or _UNKNOWN}")
        for part in delivery.get("parts") or []:
            if isinstance(part, dict) and part.get("state") not in (None, "delivered", "retrieved", "available"):
                missing_context.append(f"part {part.get('id') or _UNKNOWN}: {part.get('state')}")

    escalation = status not in ("succeeded",) or bool(risks)
    next_action = {
        "succeeded": "review the compact contract; expand only if a decision needs it",
        "failed": "read root cause and failure category before any retry",
        "cancelled": "treat as interrupted; reconcile before replaying any side effect",
        "lost": "nobody saw how it ended: look at what it changed before starting anything again",
        "timeout": "check the retry budget; a timeout is not proof the side effects did not happen",
    }.get(status, "status unknown: inspect the full job record before deciding")
    if status == "succeeded" and record.get("truncated"):
        next_action = "the preview is only the beginning: read the full result by its handle before deciding"

    return {
        "schema": COMPACT_SCHEMA_VERSION,
        "task_identity": {
            "job_id": job_id,
            "task_id": record.get("contribution_parent") or _UNKNOWN,
            "assignment": record.get("assignment") or _UNKNOWN,
            "caller": record.get("caller") or _UNKNOWN,
        },
        "worker_identity": {
            "agent": record.get("agent") or _UNKNOWN,
            "provider": record.get("provider") or _UNKNOWN,
            "requested_model": record.get("requested_model") or _UNKNOWN,
            "observed_model": record.get("observed_model") or _UNKNOWN,
            "account_mode": record.get("account_mode") or _UNKNOWN,
        },
        "execution_status": {
            "status": status,
            "exit_code": record.get("exit_code"),
            "error_category": record.get("error_category"),
            "duration_s": record.get("duration_s"),
            "queued_s": record.get("queued_s"),
        },
        "findings": [n for n in (record.get("notes") or []) if isinstance(n, str)],
        "root_cause": {
            "category": record.get("error_category"),
            "detail": (record.get("error") or "")[:500] if record.get("error") else None,
        } if status != "succeeded" else None,
        "changed_files": record.get("changed_files") or _UNKNOWN,
        "relevant_diffs": {"ref": record.get("diff_ref") or _UNKNOWN,
                           "inline": (record.get("diff") or "")[:MAX_DIFF_BYTES] or None,
                           "truncated": len(record.get("diff") or "") > MAX_DIFF_BYTES},
        "artifact_references": {
            "handle": result.get("handle"),
            "result_bytes": result.get("bytes", record.get("result_bytes")),
            "expires_at": result.get("expires_at"),
            "preview": (result.get("compact") or record.get("compact") or "")[:preview_bytes],
            "preview_is_complete": not record.get("truncated") and len(result.get("compact") or record.get("compact") or "") <= preview_bytes,
            "full_evidence": f"jobs/{job_id}.json (retained separately; never deleted by summarizing)",
        },
        "tests_performed": record.get("tests_performed") or _UNKNOWN,
        "verification_results": record.get("model_verification") or _UNKNOWN,
        "remaining_risks": risks,
        "missing_context": missing_context,
        "escalation_requirement": {"required": escalation,
                                   "basis": "non-successful status or retained risk" if escalation else None},
        "suggested_next_action": next_action,
        "expansion": {
            "how": "read the full job record or the result handle; the compact contract hides nothing, it only indexes",
            "job_record": f"jobs/{job_id}.json",
        },
    }


def _safe_rel(rel: str) -> str | None:
    """Reject traversal, absolute paths and hidden files."""
    if not isinstance(rel, str) or not rel or rel.startswith(("/", "\\")) or "\\" in rel:
        return None
    parts = rel.split("/")
    if any(p in ("", ".", "..") or p.startswith(".") for p in parts):
        return None
    return rel


# --------------------------------------------------------------------------- deterministic checks

CHECK_KINDS = ("json_valid", "file_exists", "sha256", "py_compile", "expected_values", "test_results")
FAILURE_CATEGORIES = ("invalid_json", "missing_artifact", "protected_integrity",
                      "compile_error", "unexpected_value", "test_failure", "unknown")


def _read_project_file(root: Path, rel: str) -> tuple[Path | None, str | None]:
    safe = _safe_rel(rel)
    if safe is None:
        return None, f"unsafe path: {rel!r}"
    full = root / safe
    if is_link(full):
        return None, f"{rel} is a symlink"
    resolved = full.resolve()
    if not str(resolved).startswith(str(root.resolve()) + os.sep):
        return None, f"{rel} resolves outside the project"
    return full, None


def run_checks(root: Path, checks: list[dict]) -> dict[str, Any]:
    """Run Atlas-defined deterministic checks. Declarative only: no worker-supplied commands."""
    root = Path(root)
    results = []
    for check in checks:
        kind = check.get("kind")
        rel = check.get("path")
        entry: dict[str, Any] = {"kind": kind, "path": rel, "ok": False, "category": "unknown", "detail": None}
        if kind not in CHECK_KINDS or not isinstance(rel, str):
            entry["detail"] = f"unsupported check {kind!r}"
            results.append(entry)
            continue
        full, err = _read_project_file(root, rel)
        if err:
            entry["category"] = "missing_artifact"
            entry["detail"] = err
            results.append(entry)
            continue
        if full is not None and not full.is_file():
            entry["category"] = "missing_artifact"
            entry["detail"] = f"{rel} is missing"
            results.append(entry)
            continue
        try:
            if kind == "file_exists":
                entry["ok"] = full is not None and full.is_file()
                entry["category"] = None if entry["ok"] else "missing_artifact"
                entry["detail"] = None if entry["ok"] else f"{rel} is missing"
            elif kind == "json_valid":
                data = json.loads(full.read_text(encoding="utf-8"))
                entry["ok"] = True
            elif kind == "sha256":
                digest = hashlib.sha256(full.read_bytes()).hexdigest()
                expected = str(check.get("expected", "")).strip().lower()
                entry["ok"] = bool(expected) and digest == expected
                entry["category"] = None if entry["ok"] else "protected_integrity"
                entry["detail"] = None if entry["ok"] else f"digest {digest[:12]}... != expected"
            elif kind == "py_compile":
                compile(full.read_text(encoding="utf-8"), rel, "exec")  # in-memory; never executed
                entry["ok"] = True
            elif kind == "expected_values":
                data = json.loads(full.read_text(encoding="utf-8"))
                bad = []
                for dotted, expected in (check.get("expect") or {}).items():
                    node: Any = data
                    for part in dotted.split("."):
                        if not isinstance(node, dict) or part not in node:
                            node = None
                            break
                        node = node[part]
                    if node != expected:
                        bad.append({"path": dotted, "expected": expected, "actual": node})
                entry["ok"] = not bad
                entry["category"] = None if entry["ok"] else "unexpected_value"
                entry["detail"] = bad or None
            elif kind == "test_results":
                data = json.loads(full.read_text(encoding="utf-8"))
                passed = _first_int(data, ("passed", "passed_count", "pass", "success_count"))
                known = [n for n in (_first_int(data, k) for k in (("failed", "failed_count", "fail", "failure_count", "failures"), ("errors", "error_count"))) if n is not None]
                failed = sum(known) if known else None            # a report that names no failures at all proves nothing
                min_passed = int(check.get("min_passed", 1))
                max_failed = int(check.get("max_failed", 0))
                entry["ok"] = (passed is not None and passed >= min_passed
                               and failed is not None and failed <= max_failed)
                entry["category"] = None if entry["ok"] else "test_failure"
                entry["detail"] = {"passed": passed, "failed": failed,
                                   "min_passed": min_passed, "max_failed": max_failed}
        except json.JSONDecodeError as exc:
            entry["category"] = "invalid_json"
            entry["detail"] = str(exc)[:200]
        except SyntaxError as exc:
            entry["category"] = "compile_error"
            entry["detail"] = f"line {exc.lineno}: {exc.msg}"[:200]
        except (OSError, ValueError) as exc:
            entry["category"] = "unknown"
            entry["detail"] = str(exc)[:200]
        results.append(entry)
    failed = [r for r in results if not r["ok"]]
    return {"ok": not failed, "checks": results,
            "failed_categories": sorted({r["category"] for r in failed if r["category"]})}


def _first_int(data: Any, keys: tuple[str, ...]) -> int | None:
    """First known counter key with an integer value; unknown stays None (never guessed)."""
    if isinstance(data, dict):
        for key in keys:
            value = data.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                return value
            if isinstance(value, list):          # some reports list the failures instead of counting them
                return len(value)
    return None


def escalation_advice(check_results: dict, *, attempt: int = 0, max_repairs: int = 2) -> dict[str, Any]:
    """Bounded escalation recommendation for the correction loop.

    Deterministic and budget-aware: never recommends unbounded retries, and classifies
    failures a worker retry cannot fix (protected-integrity or missing-artifact problems)
    as immediate escalation.
    """
    failed = [r for r in check_results.get("checks", []) if not r.get("ok")]
    if not failed:
        return {"escalate": False, "action": "proceed_to_acceptance",
                "remaining_repairs": max(0, max_repairs - attempt), "categories": []}
    categories = sorted({r.get("category") or "unknown" for r in failed})
    immediate = {"protected_integrity", "missing_artifact"} & set(categories)
    if immediate or attempt >= max_repairs:
        return {"escalate": True,
                "action": "escalate_to_lead",
                "reason": ("failure class a worker retry cannot fix: " + ", ".join(sorted(immediate))
                           if immediate else f"repair budget exhausted ({attempt}/{max_repairs})"),
                "remaining_repairs": 0, "categories": categories}
    return {"escalate": False, "action": "correct_and_reverify",
            "reason": f"bounded correction {attempt + 1}/{max_repairs} may still fix: " + ", ".join(categories),
            "remaining_repairs": max_repairs - attempt - 1, "categories": categories}
