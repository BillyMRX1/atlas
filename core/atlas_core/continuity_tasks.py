"""The document `.ai/tasks.json`: its place, its limits, what may stand in it, and the entry of a finished run.

It knows nothing about leases: a finished run changes execution facts only, whoever owns the plan."""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

from . import agents, config, handoff, verification
from .errors import fail as _fail
from .events import now_iso
from .fsutil import atomic_write, file_lock, read_json
from .paths import AtlasPaths
from .redact import contains_secret
from .platforms import is_link

TASKS_FILE = "tasks.json"
MAX_TASKS_BYTES = 200_000
MAX_LIST = 200
TASK_KINDS = ("local", "external_action", "approval", "scheduled")
TASK_STATES = ("pending", "in_progress", "executed", "completed", "verified", "accepted",
               "failed", "blocked", "cancelled", "unknown")
NO_REPLAY_STATES = ("executed", "completed", "verified", "accepted", "unknown")
_TYPE_NAMES = ("str", "int", "float", "number", "bool", "list", "dict")


def settings(paths: AtlasPaths) -> dict:
    raw = config.policy(paths).get("continuity") or {}
    return {
        "mode": raw.get("mode", "off"),
        "lease_seconds": int(raw.get("lease_seconds", 1800)),
        "compact_bytes": int(raw.get("compact_bytes", 6000)),
    }


def tasks_path(paths: AtlasPaths, root: Path) -> Path:
    b = handoff.bundle(root)
    p = b / TASKS_FILE
    if is_link(p):
        _fail(f"{p} is a symlink; refusing", "forbidden")
    return p


def check_no_secret(obj: Any, where: str = "checkpoint") -> None:
    if isinstance(obj, str):
        if contains_secret(obj):
            _fail(f"{where} appears to contain a secret value; store references, never values", "secret_detected")
    elif isinstance(obj, dict):
        for k, v in obj.items():
            check_no_secret(k, f"{where}.key")
            check_no_secret(v, f"{where}.{k}")
    elif isinstance(obj, list):
        for i, item in enumerate(obj):
            check_no_secret(item, f"{where}[{i}]")


def injection_warnings(*texts: Any) -> list[str]:
    hits: list[str] = []

    def scan(obj: Any) -> None:
        if isinstance(obj, str):
            for pat in agents.INJECTION_HINTS:
                if re.search(pat, obj, re.I) and pat not in hits:
                    hits.append(pat)
        elif isinstance(obj, dict):
            for v in obj.values():
                scan(v)
        elif isinstance(obj, list):
            for item in obj:
                scan(item)

    for t in texts:
        scan(t)
    return hits


def default_doc(proj_id: str) -> dict:
    return {
        "schema_version": 1,
        "project": proj_id,
        "version": 0,
        "updated_at": None,
        "updated_by": None,
        "objective": {"original": "", "current": "", "revision": 1},
        "acceptance_criteria": [],
        "decisions": [],
        "failed_approaches": [],
        "budgets": {"max_retries": None, "retries_used": 0, "deadline_iso": None},
        "planner": {"owner_harness": None, "owner_id": None, "lease_id": None, "generation": 0,
                    "status": "paused", "lease_until": None},
        "worker_hint": None,
        "tasks": [],
        "changed_files": [],
        "dependencies_snapshot": {},
        "git_commit": None,
        "pending_approvals": [],
        "next_action": "",
    }


def validate_objective(obj: Any, prev_obj: dict | None) -> dict:
    if not isinstance(obj, dict):
        _fail("objective must be an object with 'original', 'current', and 'revision'", "invalid")
    orig = obj.get("original")
    if not isinstance(orig, str) or not orig.strip():
        _fail("objective.original must be a non-empty string", "invalid")
    orig = orig.strip()
    prev_orig = ((prev_obj or {}).get("original") or "").strip() if isinstance(prev_obj, dict) else ""
    if prev_orig and orig != prev_orig:
        _fail("objective.original is immutable once set; record authorized scope changes in objective.current with revision >= 2", "invalid")
    cur_raw = obj.get("current")
    if cur_raw is None or (isinstance(cur_raw, str) and not cur_raw.strip()):
        cur = orig
    elif isinstance(cur_raw, str):
        cur = cur_raw.strip()
    else:
        _fail("objective.current must be a string", "invalid")
    rev = obj.get("revision", 1)
    if type(rev) is not int or rev < 1:
        _fail("objective.revision must be an integer >= 1", "invalid")
    if cur != orig and rev <= 1:
        _fail(
            "objective.current must match objective.original at revision 1; put individual planner assignments in "
            "tasks[] and next_action, or increment objective.revision >= 2 for an authorized project objective change",
            "invalid",
        )
    return {"original": orig, "current": cur, "revision": rev}


def _validate_artifact_spec(tid: str, idx: int, spec: Any) -> dict:
    if not isinstance(spec, dict):
        _fail(
            f"task '{tid}': expected_artifacts[{idx}] must be an object like "
            f"{{\"path\": \"file.json\", \"format\": \"json\"}}, got {type(spec).__name__}",
            "invalid",
        )
    rel = spec.get("path")
    if not isinstance(rel, str) or not rel.strip():
        _fail(f"task '{tid}': expected_artifacts[{idx}].path must be a non-empty string", "invalid")
    fmt = spec.get("format", "file")
    if fmt not in ("file", "json", "yaml"):
        _fail(f"task '{tid}': expected_artifacts[{idx}].format must be 'file', 'json', or 'yaml', got {fmt!r}", "invalid")
    if "min_bytes" in spec and (type(spec["min_bytes"]) is not int or spec["min_bytes"] < 1):
        _fail(f"task '{tid}': expected_artifacts[{idx}].min_bytes must be an integer >= 1", "invalid")
    if "required_fields" in spec and not (isinstance(spec["required_fields"], list) and all(isinstance(x, str) for x in spec["required_fields"])):
        _fail(f"task '{tid}': expected_artifacts[{idx}].required_fields must be a list of strings", "invalid")
    if "expected_types" in spec:
        et = spec["expected_types"]
        if not isinstance(et, dict) or any(not isinstance(k, str) or v not in _TYPE_NAMES for k, v in et.items()):
            _fail(f"task '{tid}': expected_artifacts[{idx}].expected_types must map field names to one of {_TYPE_NAMES}", "invalid")
    if "expected_values" in spec and not isinstance(spec["expected_values"], dict):
        _fail(f"task '{tid}': expected_artifacts[{idx}].expected_values must be an object", "invalid")
    return dict(spec)


def validate_tasks(tasks: list[Any]) -> list[dict]:
    if not isinstance(tasks, list) or len(tasks) > MAX_LIST:
        _fail(f"tasks must be a list of at most {MAX_LIST} items", "invalid")
    seen: set[str] = set()
    out: list[dict] = []
    for raw in tasks:
        if not isinstance(raw, dict):
            _fail("each task must be an object", "invalid")
        tid = str(raw.get("id") or "").strip()
        if not tid or not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$", tid):
            _fail(f"invalid task id: {tid!r}", "invalid")
        if tid in seen:
            _fail(f"duplicate task id: {tid!r}", "invalid")
        seen.add(tid)
        kind = raw.get("kind", "local")
        state = raw.get("state", "pending")
        if kind not in TASK_KINDS:
            _fail(f"task '{tid}': invalid kind {kind!r}; expected {TASK_KINDS}", "invalid")
        if state not in TASK_STATES:
            _fail(f"task '{tid}': invalid state {state!r}; expected {TASK_STATES}", "invalid")
        arts = raw.get("expected_artifacts") or []
        if not isinstance(arts, list):
            _fail(f"task '{tid}': expected_artifacts must be a list of objects", "invalid")
        clean_arts = [_validate_artifact_spec(tid, i, a) for i, a in enumerate(arts)]
        if "required_tests" in raw and raw["required_tests"] is not None:
            rt = raw["required_tests"]
            if not isinstance(rt, dict) or not isinstance(rt.get("path"), str) or not rt["path"].strip():
                _fail(f"task '{tid}': required_tests must be an object with a non-empty 'path' string", "invalid")
        if "acceptance_checks" in raw and raw["acceptance_checks"] is not None:
            ac = raw["acceptance_checks"]
            if not isinstance(ac, list) or any(not isinstance(c, dict) for c in ac):
                _fail(f"task '{tid}': acceptance_checks must be a list of objects", "invalid")
        if "delivery_manifest" in raw and raw["delivery_manifest"] is not None and not isinstance(raw["delivery_manifest"], dict):
            _fail(f"task '{tid}': delivery_manifest must be an object or null", "invalid")
        if "retry_budget" in raw and raw["retry_budget"] is not None and not isinstance(raw["retry_budget"], dict):
            _fail(f"task '{tid}': retry_budget must be an object or null", "invalid")
        if "verification_categories" in raw and raw["verification_categories"] is not None:
            vc = raw["verification_categories"]
            if not isinstance(vc, list) or any(c not in verification.VERIFICATION_CATEGORIES for c in vc):
                _fail(f"task '{tid}': verification_categories must be a list from {verification.VERIFICATION_CATEGORIES}", "invalid")
        for ref_key in ("plan_ref", "contribution_ref"):
            if ref_key in raw and raw[ref_key] is not None and (not isinstance(raw[ref_key], str) or not raw[ref_key].strip()):
                _fail(f"task '{tid}': {ref_key} must be a non-empty string or null", "invalid")
        out.append({**raw, "id": tid, "kind": kind, "state": state, "expected_artifacts": clean_arts})
    return out


def task_progress(tasks: list[dict]) -> tuple[list[str], list[str]]:
    completed = [t["id"] for t in tasks if t.get("state") in ("verified", "accepted")]
    remaining = [t["id"] for t in tasks if t.get("kind") != "external_action" and t.get("state") not in ("verified", "accepted", "cancelled")]
    return completed, remaining


def write_doc(path: Path, doc: dict) -> None:
    raw = json.dumps(doc, indent=2, sort_keys=True) + "\n"
    if len(raw.encode()) > MAX_TASKS_BYTES:
        _fail(f"tasks.json exceeds {MAX_TASKS_BYTES} bytes", "invalid")
    path.parent.mkdir(exist_ok=True)
    atomic_write(path, raw, 0o644)


def require_enabled(paths: AtlasPaths) -> dict:
    cfg = settings(paths)
    if cfg["mode"] == "off":
        _fail("continuity is disabled (continuity.mode is 'off' in config/policy.yaml)", "continuity_disabled")
    return cfg


def record_run(paths: AtlasPaths, cwd: str | os.PathLike | None, rec: dict) -> None:
    """Best-effort hook for `continuity.mode == 'auto'`. Updates execution metadata only in an existing
    `.ai/tasks.json`; never alters planner lease, decisions, budgets, or acceptance state."""
    try:
        if not cwd or settings(paths)["mode"] != "auto":
            return
        proj, root = handoff.project_for(paths, cwd, need_write=True)
        tp = tasks_path(paths, root)
        if not tp.is_file():
            return
        with file_lock(handoff.lock_path(paths, root)):
            doc = read_json(tp, {}) or {}
            tasks = list(doc.get("tasks") or [])
            jid, cref = rec.get("job_id"), rec.get("client_ref")
            match = next((t for t in tasks if (jid and t.get("job_id") == jid) or (cref and t.get("client_ref") == cref)), None)
            if match is None:
                match = {"id": jid or cref or f"job-{int(time.time())}", "title": f"Auto-recorded job for {rec.get('agent') or 'worker'}",
                         "kind": "local", "state": "executed", "agent": rec.get("agent"), "expected_artifacts": []}
                tasks.append(match)
            match["job_id"] = jid
            match["process_exit"] = rec.get("exit_code")
            match["ended_at"] = rec.get("ended_at") or now_iso()
            match["delivery_stage"] = (rec.get("delivery") or {}).get("stage")
            if rec.get("status") == "succeeded":
                match["state"] = "executed"
            elif rec.get("status") == "cancelled":
                match["state"] = "cancelled"
            elif rec.get("status") == "lost":
                match["state"] = "unknown"
            else:
                match["state"] = "failed"
            doc["tasks"] = tasks
            doc["version"] = int(doc.get("version", 0)) + 1
            doc["updated_at"] = now_iso()
            doc["updated_by"] = f"auto:{rec.get('caller') or 'runner'}"
            write_doc(tp, doc)
    except Exception:
        return
