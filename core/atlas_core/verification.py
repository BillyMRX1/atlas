"""Unified, deterministic deliverable verification & false-success prevention.

Single source of truth for verifying what a worker *claims* to have delivered
against what is independently observable on disk:

- Artifact identity: SHA-256, minimum size, ``expected_sha256`` / ``pre_run_sha256``
  stale-unchanged detection, and ``started_at``-based freshness (mtime) checks.
- Structured content: JSON/YAML parsing plus required fields, strict types
  (``bool`` never passes as ``int``) and strict values (``True != 1``).
- Test / compilation reports: parsed from project files only, never executed.
- Write-scope enforcement: changed files matched against allowed patterns.
- Category honesty: runtime/integration/performance claims require matching
  evidence; a screenshot cannot self-certify visual quality.
- Task-level verification with ``false_success_detected`` (process exited 0
  while declared checks fail) and a deterministic ``recommended_state``.

Design constraints:
- Python 3.12+ stdlib + PyYAML only. Zero hardcoded personal paths.
- Zero Unity-specific logic; nothing here knows about any game engine.
- NEVER executes shell strings embedded in tasks, artifacts or reports; all
  verification is file/stat/hash/JSON-based and deterministic.
- Paths are confined to the project root: absolute paths, ``..`` traversal,
  backslashes, symlinked files and escapes outside the resolved root are
  rejected (see :func:`safe_project_file`).
- Worker self-reports are kept strictly separate from independent evidence.

Public helpers (:func:`sha256_file`, :func:`safe_project_file`,
:func:`matches_type`, :func:`strict_equal`, :func:`parse_structured`,
:func:`check_fields`, :func:`check_artifact`, :func:`check_tests`,
:func:`check_criteria`) keep the same shapes ``continuity.py`` used internally
so it can delegate to this module without behaviour changes.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml
from . import job_states
from .paths import is_within as _is_within
from .platforms import is_link

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

VERIFICATION_CATEGORIES = (
    "static_inspection",
    "unit_testing",
    "integration_testing",
    "runtime_testing",
    "visual_inspection",
    "performance_measurement",
    "human_acceptance",
)

LIFECYCLE_STATES = (
    "proposed",
    "queued",
    "executing",
    "executed",
    "verification_pending",
    "verified",
    "accepted",
    "partially_accepted",
    "rejected",
    "correction_required",
    "blocked",
    "cancelled",
)

TYPE_NAMES = ("bool", "int", "float", "number", "str", "list", "dict")


# Categories whose claim is meaningless without matching evidence of that kind.
_EVIDENCE_REQUIRED_CATEGORIES = ("runtime_testing", "integration_testing", "performance_measurement")

_CHUNK = 65536


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _parse_started_ts(raw: Any) -> float | None:
    """Parse an ISO-8601 timestamp (``Z`` suffix allowed) into epoch seconds."""
    if not raw or not isinstance(raw, str):
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


# ---------------------------------------------------------------------------
# Filesystem helpers
# ---------------------------------------------------------------------------

def sha256_file(path: Path) -> str | None:
    """Return the hex SHA-256 of ``path``, or ``None`` on any read error."""
    try:
        h = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(_CHUNK), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def safe_project_file(root: Path, rel: str) -> tuple[Path | None, str | None]:
    """Resolve a project-relative file path strictly inside ``root``.

    Rejects: empty paths, leading ``/`` or ``\\``, any ``..`` component, any
    backslash (Windows separators are never trusted), symlink targets (checked
    on the raw entry *before* resolution), paths resolving outside
    ``root.resolve()`` and missing files. Returns ``(resolved_path, None)`` or
    ``(None, reason)``.
    """
    rel = str(rel or "").strip()
    if not rel:
        return None, "invalid or escaping artifact path"
    if rel.startswith("/") or rel.startswith("\\") or "\\" in rel:
        return None, "invalid or escaping artifact path"
    if ".." in Path(rel).parts:
        return None, "invalid or escaping artifact path"
    root_res = root.resolve()
    parts = Path(rel).parts
    cur = root_res
    for part in parts:
        cur = cur / part
        if is_link(cur):
            return None, "artifact is a symlink"
    raw = root_res / rel
    if is_link(raw):
        return None, "artifact is a symlink"
    try:
        resolved = raw.resolve()
    except OSError:
        return None, "unresolvable path"
    if not _is_within(resolved, root_res):
        return None, "path escapes project root"
    if not resolved.is_file():
        return None, "missing"
    return resolved, None


# ---------------------------------------------------------------------------
# Strict type / value comparison
# ---------------------------------------------------------------------------

def matches_type(val: Any, expected: str) -> bool:
    """Strict type check. ``bool`` is never ``int``/``float``/``number``;
    ``number`` accepts ``int`` or ``float`` but not ``bool``."""
    if expected == "bool":
        return type(val) is bool
    if expected == "int":
        return type(val) is int
    if expected == "float":
        return type(val) is float
    if expected == "number":
        return type(val) in (int, float)
    if expected == "str":
        return isinstance(val, str)
    if expected == "list":
        return isinstance(val, list)
    if expected == "dict":
        return isinstance(val, dict)
    return False


def strict_equal(actual: Any, expected: Any) -> bool:
    """Equality that never equates ``True == 1`` or ``False == 0``."""
    if (type(actual) is bool) != (type(expected) is bool):
        return False
    if isinstance(actual, dict) and isinstance(expected, dict):
        return actual.keys() == expected.keys() and all(strict_equal(v, expected[k]) for k, v in actual.items())
    if isinstance(actual, list) and isinstance(expected, list):
        return len(actual) == len(expected) and all(strict_equal(a, b) for a, b in zip(actual, expected))
    return actual == expected


# ---------------------------------------------------------------------------
# Structured content parsing / field checks
# ---------------------------------------------------------------------------

def parse_structured(resolved: Path, fmt: str) -> tuple[Any, str | None]:
    """Parse ``resolved`` as ``"json"`` or ``"yaml"``. Any other format (e.g.
    ``"file"``) yields ``(None, None)``: no parse, no error. On parse failure
    returns ``(None, message)``."""
    if fmt == "json":
        try:
            return json.loads(resolved.read_text(encoding="utf-8")), None
        except (OSError, ValueError) as e:
            return None, f"invalid JSON: {e}"
    if fmt == "yaml":
        try:
            return yaml.safe_load(resolved.read_text(encoding="utf-8")), None
        except (OSError, yaml.YAMLError) as e:
            return None, f"invalid YAML: {e}"
    return None, None


def check_fields(parsed: Any, req_fields: list, exp_types: dict, exp_values: dict) -> list[str]:
    """Check required fields, expected types and expected values of a parsed
    JSON/YAML object. Returns a list of human-readable violations (empty = ok)."""
    errs: list[str] = []
    if not (req_fields or exp_types or exp_values):
        return errs
    if not isinstance(parsed, dict):
        return ["field/type/value checks require a JSON/YAML object"]
    missing = [f for f in req_fields
               if f not in parsed or parsed.get(f) is None or parsed.get(f) == "" or parsed.get(f) == []]
    if missing:
        errs.append(f"missing or empty required fields: {missing}")
    for k, tname in exp_types.items():
        if tname not in TYPE_NAMES:
            errs.append(f"unknown expected type '{tname}' for field '{k}'")
        elif k not in parsed:
            errs.append(f"missing field '{k}' for type check '{tname}'")
        elif not matches_type(parsed[k], tname):
            errs.append(f"field '{k}' has type {type(parsed[k]).__name__}, expected {tname}")
    for k, want in exp_values.items():
        if k not in parsed:
            errs.append(f"missing field '{k}' (expected {want!r})")
        elif not strict_equal(parsed[k], want):
            errs.append(f"field '{k}' value {parsed[k]!r} != expected {want!r}")
    return errs


# ---------------------------------------------------------------------------
# Deliverable checks
# ---------------------------------------------------------------------------

def check_artifact(root: Path, spec: Any, started_ts: float | None = None) -> dict:
    """Deterministically verify one expected artifact: containment, minimum
    size, identity (``expected_sha256``), staleness (``pre_run_sha256``
    unchanged, or mtime before ``started_ts``), format parsing and field
    requirements. Returns a dict with at least ``path`` and ``ok``; failures
    additionally carry ``error`` and (when known) ``sha256`` / ``stale``."""
    if not isinstance(spec, dict):
        return {"path": repr(spec)[:80], "ok": False,
                "error": f"malformed artifact spec (expected object, got {type(spec).__name__})",
                "stale": False}
    rel = str(spec.get("path") or "").strip()
    resolved, err = safe_project_file(root, rel)
    if err or resolved is None:
        return {"path": rel, "ok": False, "error": err or "missing", "stale": False}
    try:
        st = resolved.stat()
    except OSError as e:
        return {"path": rel, "ok": False, "error": f"cannot stat artifact: {e}", "stale": False}
    try:
        min_bytes = max(int(spec.get("min_bytes", 1)), 1)
    except (TypeError, ValueError):
        return {"path": rel, "ok": False, "error": "invalid min_bytes (expected integer >= 1)", "stale": False}
    if st.st_size < min_bytes:
        return {"path": rel, "ok": False, "bytes": st.st_size, "stale": False,
                "error": f"empty or too small ({st.st_size} < {min_bytes} bytes)"}
    digest = sha256_file(resolved)
    exp_sha = spec.get("expected_sha256")
    if exp_sha and digest != exp_sha:
        return {"path": rel, "ok": False, "bytes": st.st_size, "stale": False,
                "error": "identity mismatch: sha256 != expected_sha256", "sha256": digest}
    pre = spec.get("pre_run_sha256")
    if pre and digest == pre:
        return {"path": rel, "ok": False, "bytes": st.st_size,
                "error": "stale: unchanged since pre_run_sha256", "sha256": digest, "stale": True}
    if started_ts is not None and st.st_mtime < started_ts - 0.5:
        return {"path": rel, "ok": False, "bytes": st.st_size,
                "error": "stale: modified before task started_at", "sha256": digest, "stale": True}
    fmt = spec.get("format", "file")
    parsed, perr = parse_structured(resolved, fmt)
    if perr:
        return {"path": rel, "ok": False, "bytes": st.st_size, "stale": False,
                "error": perr, "sha256": digest}
    ferrs = check_fields(
        parsed,
        spec.get("required_fields") or [],
        spec.get("expected_types") or {},
        spec.get("expected_values") or {},
    )
    if ferrs:
        return {"path": rel, "ok": False, "bytes": st.st_size, "stale": False,
                "error": "; ".join(ferrs), "sha256": digest}
    return {"path": rel, "ok": True, "bytes": st.st_size, "sha256": digest, "stale": False}


def _is_stale(resolved: Path, started_ts: float | None) -> bool:
    try:
        return started_ts is not None and resolved.stat().st_mtime < started_ts - 0.5
    except OSError:
        return True


def check_tests(root: Path, spec: dict, started_ts: float | None = None) -> dict:
    """Deterministically verify a JSON test-result report (read from disk,
    never executed). Enforces staleness, ``passed is not False``,
    ``failed <= max_failed``, ``errors == 0`` and ``passed_count >= min_passed``."""
    rel = str((spec or {}).get("path") or "").strip()
    resolved, err = safe_project_file(root, rel)
    if err or resolved is None:
        return {"ok": False, "path": rel, "error": err or "missing", "stale": False}
    if _is_stale(resolved, started_ts):
        return {"ok": False, "path": rel, "error": "stale test report", "stale": True}
    data, perr = parse_structured(resolved, "json")
    if perr or not isinstance(data, dict):
        return {"ok": False, "path": rel, "error": perr or "test report must be a JSON object", "stale": False}
    try:
        failed = int(data.get("failed", 0) or 0)
        errors = int(data.get("errors", 0) or 0)
        passed_n = int(data.get("passed_count",
                                data.get("passed", 0) if type(data.get("passed")) is int else 0) or 0)
        max_failed = int((spec or {}).get("max_failed", 0))
        min_passed = int((spec or {}).get("min_passed", 1))
    except (TypeError, ValueError):
        return {"ok": False, "path": rel, "error": "test report contains non-numeric counters", "stale": False}
    for key in ("failed", "errors", "passed_count"):
        if key in data and (type(data[key]) is not int or data[key] < 0):
            return {"ok": False, "path": rel, "error": f"invalid {key} counter", "stale": False}
    ok = (data.get("passed") is not False) and failed <= max_failed and errors == 0 and passed_n >= min_passed
    return {"ok": ok, "path": rel, "passed_count": passed_n, "failed": failed, "errors": errors, "stale": False,
            **({} if ok else {"error": f"tests failed requirement (passed={passed_n}<{min_passed} "
                                        f"or failed={failed}>{max_failed} or errors={errors})"})}


def check_compilation(root: Path, spec: dict, started_ts: float | None = None) -> dict:
    """Deterministically verify a JSON compilation report (read from disk,
    never executed). Enforces staleness, ``exit_code == 0`` and zero errors;
    ``error_count`` may also appear as ``errors`` (int or list length)."""
    rel = str((spec or {}).get("path") or "").strip()
    resolved, err = safe_project_file(root, rel)
    if err or resolved is None:
        return {"ok": False, "path": rel, "error": err or "missing", "stale": False}
    if _is_stale(resolved, started_ts):
        return {"ok": False, "path": rel, "error": "stale compilation report", "stale": True}
    data, perr = parse_structured(resolved, "json")
    if perr or not isinstance(data, dict):
        return {"ok": False, "path": rel, "error": perr or "compilation report must be a JSON object", "stale": False}
    exit_code = data.get("exit_code")
    if type(exit_code) is not int:
        return {"ok": False, "path": rel, "error": "compilation report missing integer exit_code", "stale": False}
    raw_errors = data.get("error_count", data.get("errors", 0))
    if isinstance(raw_errors, list):
        error_count = len(raw_errors)
    else:
        try:
            error_count = int(raw_errors or 0)
        except (TypeError, ValueError):
            return {"ok": False, "path": rel, "error": "compilation report contains non-numeric error count",
                    "stale": False}
    ok = exit_code == 0 and error_count == 0
    return {"ok": ok, "path": rel, "exit_code": exit_code, "error_count": error_count, "stale": False,
            **({} if ok else {"error": f"compilation failed (exit_code={exit_code}, error_count={error_count})"})}


def _normalize_scope_path(raw: Any) -> tuple[str | None, str | None]:
    """Normalize one changed-file entry to a POSIX relative path.
    Returns ``(normalized, None)`` or ``(None, reason)`` for absolute paths,
    ``..`` traversal or non-string entries."""
    if not isinstance(raw, str) or not raw.strip():
        return None, "invalid entry (expected non-empty string)"
    rel = raw.strip().replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:]
    if rel.startswith("/"):
        return None, "absolute path not allowed"
    if ".." in Path(rel).parts:
        return None, "path traversal not allowed"
    if not rel:
        return None, "invalid entry (expected non-empty string)"
    return rel, None


def _scope_pattern_matches(rel: str, pattern: Any) -> bool:
    """A changed file is authorized when it exactly matches a pattern, matches
    it via ``fnmatch``, or falls under a directory pattern ending with ``/``."""
    if not isinstance(pattern, str) or not pattern.strip():
        return False
    pat = pattern.strip().replace("\\", "/")
    while pat.startswith("./"):
        pat = pat[2:]
    if not pat:
        return False
    if rel == pat or fnmatch.fnmatch(rel, pat):
        return True
    if pat.endswith("/"):
        return rel.startswith(pat) or fnmatch.fnmatch(rel, pat.rstrip("/") + "/*")
    return False


def check_write_scope(changed_files: list[str], allowed_write_scope: list[str]) -> dict:
    """Verify every changed file lies inside ``allowed_write_scope``.
    Absolute paths and ``..`` traversal are always unauthorized. Returns
    ``{"ok", "allowed_write_scope", "checked_count", "unauthorized"}`` where
    ``unauthorized`` lists the offending normalized paths (or their repr)."""
    patterns = list(allowed_write_scope or [])
    unauthorized: list[str] = []
    checked = 0
    for entry in changed_files or []:
        checked += 1
        rel, err = _normalize_scope_path(entry)
        if err:
            unauthorized.append(repr(entry)[:120])
            continue
        if not any(_scope_pattern_matches(rel, p) for p in patterns):
            unauthorized.append(rel)
    return {
        "ok": len(unauthorized) == 0,
        "allowed_write_scope": patterns,
        "checked_count": checked,
        "unauthorized": unauthorized,
    }


def check_category_honesty(claimed_categories: list[str], evidence_categories: list[str], *,
                           has_screenshot_only: bool = False, human_accepted: bool = False) -> dict:
    """Prevent false verification-category claims.

    - Unknown category names are violations.
    - ``runtime_testing`` / ``integration_testing`` / ``performance_measurement``
      claims require matching evidence (static inspection alone never suffices).
    - Any other claim must be backed by evidence of the same category.
    - A ``visual_inspection`` claim cannot pass on screenshot production alone:
      producing a screenshot does not self-certify visual quality; an explicit
      human acceptance is required.
    """
    claimed = [c for c in (claimed_categories or []) if isinstance(c, str)]
    evidence = [c for c in (evidence_categories or []) if isinstance(c, str)]
    violations: list[str] = []
    for cat in claimed:
        if cat not in VERIFICATION_CATEGORIES:
            violations.append(f"invalid verification category '{cat}'")
            continue
        if cat in _EVIDENCE_REQUIRED_CATEGORIES:
            if cat not in evidence:
                violations.append(
                    f"claim '{cat}' has no matching {cat} evidence"
                    + (" (static inspection alone cannot substantiate it)"
                       if evidence and all(e == "static_inspection" for e in evidence) else "")
                )
        elif cat not in evidence:
            violations.append(f"claim '{cat}' is not supported by any evidence category")
    if "visual_inspection" in claimed and has_screenshot_only and not human_accepted:
        violations.append(
            "visual_inspection claim rejected: screenshot-only output cannot self-certify visual "
            "quality; explicit human acceptance is required"
        )
    return {"ok": len(violations) == 0, "violations": violations, "claimed": claimed, "evidence": evidence}


def check_criteria(root: Path, task: dict, proc_ok: bool, started_ts: float | None = None) -> list[dict]:
    """Evaluate ``task['acceptance_checks']`` deterministically. Each criterion
    may require process exit zero and/or an artifact with format, field and
    identity requirements. Returns one ``{"id", "ok"[, "error"]}`` per check."""
    out: list[dict] = []
    for c in task.get("acceptance_checks") or []:
        if not isinstance(c, dict):
            out.append({"id": "criterion", "ok": False, "error": "malformed acceptance check"})
            continue
        cid = str(c.get("id") or "criterion")
        if c.get("require_exit_zero") and not proc_ok:
            out.append({"id": cid, "ok": False, "error": "required process exit 0 / succeeded job not met"})
            continue
        if c.get("artifact_path"):
            a = check_artifact(root, {
                "path": c["artifact_path"],
                "format": c.get("format", "json"),
                "required_fields": c.get("required_fields") or [],
                "expected_types": c.get("expected_types") or {},
                "expected_values": c.get("expected_values") or {},
                "expected_sha256": c.get("expected_sha256"),
                "pre_run_sha256": c.get("pre_run_sha256"),
            }, started_ts)
            out.append({"id": cid, "ok": a["ok"], **({"error": a["error"]} if not a["ok"] else {})})
        else:
            out.append({"id": cid, "ok": bool(proc_ok)})
    return out


# ---------------------------------------------------------------------------
# Task-level verification & lifecycle classification
# ---------------------------------------------------------------------------

def verify_task_obj(root: Path, task: dict, *, parse_ts: Any = None, now_iso: Any = None) -> dict:
    """Verify one task object against independent, on-disk evidence only.

    Combines artifact checks, the optional test/compilation reports, the write
    scope, acceptance criteria and category honesty. Never executes anything
    declared in ``task`` (no shell strings are run); ``process_exit`` /
    ``live_job`` values are consumed as data only.

    ``parse_ts`` and ``now_iso`` accept optional callables for deterministic
    testing (timestamp parsing and clock injection).

    Returns a dict including ``ok``, ``has_artifacts``, ``has_checks``,
    ``process_ok``, ``checks``, ``process_exit``, ``false_success_detected``,
    ``verified_at``, ``recommended_state`` (a member of ``LIFECYCLE_STATES``)
    and, when declared, ``tests``, ``compilation``, ``write_scope``,
    ``category_honesty``, ``criteria`` and ``worker_self_report``. The worker
    self-report is never counted as independent evidence.
    """
    task = task if isinstance(task, dict) else {}
    parse = parse_ts if callable(parse_ts) else _parse_started_ts
    stamp = now_iso if callable(now_iso) else _now_iso
    started_ts = parse(task.get("started_at"))

    checks = [check_artifact(root, a, started_ts) for a in (task.get("expected_artifacts") or [])]
    test_check = check_tests(root, task["required_tests"], started_ts) \
        if isinstance(task.get("required_tests"), dict) else None
    compile_spec = task.get("required_compilation") or task.get("compilation")
    compile_check = check_compilation(root, compile_spec, started_ts) \
        if isinstance(compile_spec, dict) else None

    # Process status is data only: job records and declared exit codes.
    req_exit = task.get("require_process_exit", 0)
    proc_exit = task.get("process_exit")
    live_status = (task.get("live_job") or {}).get("status") if isinstance(task.get("live_job"), dict) else None
    proc_ok = True
    proc_reason = None
    if job_states.failed(live_status):
        proc_ok = False
        proc_reason = f"linked job ended with status '{live_status}'"
    elif proc_exit is not None and (type(proc_exit) is not int or proc_exit != req_exit):
        proc_ok = False
        proc_reason = f"process_exit {proc_exit} != required {req_exit}"

    criteria = check_criteria(root, task, proc_ok, started_ts)

    scope_check = None
    changed_files = task.get("changed_files")
    allowed_scope = task.get("allowed_write_scope")
    if isinstance(changed_files, list) and isinstance(allowed_scope, list):
        scope_check = check_write_scope(changed_files, allowed_scope)

    honesty_check = None
    claimed = task.get("claimed_categories")
    if isinstance(claimed, list) and claimed:
        honesty_check = check_category_honesty(
            claimed,
            task.get("evidence_categories") or [],
            has_screenshot_only=bool(task.get("has_screenshot_only")),
            human_accepted=bool(task.get("human_accepted")),
        )

    has_checks = (
        bool(checks)
        or test_check is not None
        or compile_check is not None
        or bool(criteria)
        or scope_check is not None
        or honesty_check is not None
    )
    checks_ok = (
        all(c["ok"] for c in checks)
        and (test_check is None or test_check["ok"])
        and (compile_check is None or compile_check["ok"])
        and all(c["ok"] for c in criteria)
    )
    scope_ok = scope_check is None or scope_check["ok"]
    honesty_ok = honesty_check is None or honesty_check["ok"]
    # A report alone can establish file shape, never that a test command ran.
    only_reports = (test_check is not None or compile_check is not None) and not (
        checks or any(c.get("artifact_path") for c in task.get("acceptance_checks", []) if isinstance(c, dict)))
    all_ok = has_checks and proc_ok and checks_ok and scope_ok and honesty_ok and not only_reports
    false_success = (proc_exit == 0) and has_checks and not all_ok

    if not has_checks:
        recommended = "verification_pending"
    elif all_ok:
        recommended = "verified"
    elif not scope_ok or not honesty_ok:
        # Unauthorized writes / dishonest category claims need escalation, not retries.
        recommended = "blocked"
    else:
        recommended = "correction_required"

    out: dict[str, Any] = {
        "task_id": task.get("id"),
        "ok": all_ok,
        "has_artifacts": bool(checks),
        "evidence_source": "declared_files_and_status",
        "independent_execution_verified": False,
        "has_checks": has_checks,
        "process_ok": proc_ok,
        "checks": checks,
        "process_exit": proc_exit,
        "false_success_detected": false_success,
        "verified_at": stamp(),
        "recommended_state": recommended,
    }
    if only_reports:
        out["reason"] = "report alone is insufficient for acceptance, require independent verification"
        out["recommended_state"] = "verification_pending"
    if proc_reason:
        out["process_error"] = proc_reason
    if test_check is not None:
        out["tests"] = test_check
    if compile_check is not None:
        out["compilation"] = compile_check
    if scope_check is not None:
        out["write_scope"] = scope_check
    if honesty_check is not None:
        out["category_honesty"] = honesty_check
    if criteria:
        out["criteria"] = criteria
    if "worker_self_report" in task and task["worker_self_report"] is not None:
        # Self-reports are claims, never evidence.
        out["worker_self_report"] = {"report": task["worker_self_report"], "counted_as_evidence": False}
    if not has_checks:
        out["reason"] = ("no expected_artifacts, required_tests, compilation report, or "
                         "acceptance_checks declared; cannot verify completion")
    return out


