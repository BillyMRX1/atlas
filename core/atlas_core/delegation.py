"""Deterministic delegation planning and advisory recommendations.

Pure analysis: zero model calls, zero filesystem/network access, zero new permissions.
Recommendations are always advisory (`kind == "advisory_recommendation"`); nothing here
ever enforces a mandatory global target (never a universal 90% rule). Ordinary users who
choose `lead_decides` keep full control — the module merely surfaces observations.
"""
from __future__ import annotations

import re
from typing import Any

EXECUTION_PREFERENCES = ("lead_decides", "local_preferred", "local_only", "explicit_provider")
LOCAL_ELIGIBILITY = ("eligible", "conditional", "lead_only")
RISK_LEVELS = ("low", "medium", "high")
OBSERVABILITY_LIMIT = "Atlas cannot observe lead activity performed outside Atlas."
POLICY_NOTE = "Delegation recommendations are advisory only and never grant new permissions or override worker_policy."
REQUIRED_TASK_FIELDS = (
    "task_id", "objective", "deliverable", "acceptance_criteria",
    "estimated_effort", "local_eligibility", "risk", "execution_preference",
)

_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}$")

# Fields with defaults: (name, kind) where kind in {"str_list", "opt_str", "optional_str",
# "positive_number", "nonneg_int", "assigned_to"}.
_STRING_LIST_DEFAULTS = ("dependencies", "relevant_files", "allowed_write_scope", "required_skills", "verification_method")


class DelegationError(ValueError):
    """Raised for invalid plans or tasks. `code` names the failure class."""

    code: str = "invalid"


def _fail(message: str, code: str = "invalid") -> None:
    err = DelegationError(message)
    err.code = code
    raise err


def _require_str(task: dict, field: str, idx: int) -> str:
    where = f"task[{idx}]"
    value = task.get(field)
    if not isinstance(value, str) or not value.strip():
        _fail(f"{where}: '{field}' must be a non-empty string")
    return value


def _string_list(task: dict, field: str, idx: int) -> list[str]:
    where = f"task[{idx}]"
    value = task.get(field, [])
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        _fail(f"{where}: '{field}' must be a list of non-empty strings")
    return list(value)


def _optional_str(task: dict, field: str, idx: int) -> str | None:
    where = f"task[{idx}]"
    value = task.get(field)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        _fail(f"{where}: '{field}' must be a non-empty string or null")
    return value


def _choice(task: dict, field: str, allowed: tuple[str, ...], idx: int) -> str:
    where = f"task[{idx}]"
    value = task.get(field)
    if value not in allowed:
        _fail(f"{where}: '{field}' must be one of {allowed}")
    return value


def validate_task(task: Any, *, idx: int = 0) -> dict[str, Any]:
    """Validate and normalize one task dict. Required fields per REQUIRED_TASK_FIELDS."""
    if not isinstance(task, dict):
        _fail(f"task[{idx}]: expected a dict, got {type(task).__name__}")
    where = f"task[{idx}]"

    for field in REQUIRED_TASK_FIELDS:
        if field not in task:
            _fail(f"{where}: missing required field '{field}'")

    task_id = _require_str(task, "task_id", idx)
    if not _TASK_ID_RE.fullmatch(task_id):
        _fail(f"{where}: 'task_id' must match ^[A-Za-z0-9][A-Za-z0-9_.:-]{{0,79}}$")

    objective = _require_str(task, "objective", idx)
    deliverable = _require_str(task, "deliverable", idx)

    criteria = task.get("acceptance_criteria")
    if not isinstance(criteria, list) or not criteria:
        _fail(f"{where}: 'acceptance_criteria' must be a non-empty list")
    if not all(isinstance(c, str) and c.strip() for c in criteria):
        _fail(f"{where}: 'acceptance_criteria' entries must be non-empty strings")

    relevant_files = _string_list(task, "relevant_files", idx)
    for name in relevant_files:
        if "\x00" in name:
            _fail(f"{where}: 'relevant_files' entries must not contain NUL characters")

    effort = task.get("estimated_effort")
    if isinstance(effort, bool) or not isinstance(effort, (int, float)) or effort <= 0:
        _fail(f"{where}: 'estimated_effort' must be a positive number (bool not allowed)")

    return {
        "task_id": task_id,
        "objective": objective,
        "deliverable": deliverable,
        "dependencies": _string_list(task, "dependencies", idx),
        "acceptance_criteria": [str(c) for c in criteria],
        "relevant_files": relevant_files,
        "allowed_write_scope": _string_list(task, "allowed_write_scope", idx),
        "suitable_agent": _optional_str(task, "suitable_agent", idx),
        "required_skills": _string_list(task, "required_skills", idx),
        "estimated_effort": effort,
        "local_eligibility": _choice(task, "local_eligibility", LOCAL_ELIGIBILITY, idx),
        "risk": _choice(task, "risk", RISK_LEVELS, idx),
        "execution_preference": _choice(task, "execution_preference", EXECUTION_PREFERENCES, idx),
        "verification_method": _string_list(task, "verification_method", idx),
        "takeover_reason": _optional_str(task, "takeover_reason", idx),
        "assigned_to": _optional_str(task, "assigned_to", idx) or "unassigned",
        "retry_count": _retry_count(task, idx),
    }


def _retry_count(task: dict, idx: int) -> int:
    value = task.get("retry_count", 0)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        _fail(f"task[{idx}]: 'retry_count' must be a non-negative integer")
    return value


def _check_cycles(tasks: dict[str, dict]) -> None:
    """Depth-first cycle detection over the dependency graph."""
    WHITE, GREY, BLACK = 0, 1, 2
    color = {tid: WHITE for tid in tasks}

    def visit(tid: str, path: list[str]) -> None:
        color[tid] = GREY
        for dep in tasks[tid]["dependencies"]:
            if color[dep] == GREY:
                cycle = " -> ".join([*path[path.index(dep):], dep]) if dep in path else dep
                _fail(f"dependency cycle detected: {cycle}", "cycle")
            if color[dep] == WHITE:
                visit(dep, [*path, dep])
        color[tid] = BLACK

    for tid in tasks:
        if color[tid] == WHITE:
            visit(tid, [tid])


def validate_plan(plan: Any) -> dict[str, Any]:
    """Validate a plan dict; returns a normalized plan with effort aggregates and weights."""
    if not isinstance(plan, dict):
        _fail(f"plan: expected a dict, got {type(plan).__name__}")

    raw_tasks = plan.get("tasks")
    if not isinstance(raw_tasks, list) or not raw_tasks:
        _fail("plan: 'tasks' must be a non-empty list")

    tasks: dict[str, dict] = {}
    for idx, raw in enumerate(raw_tasks):
        task = validate_task(raw, idx=idx)
        if task["task_id"] in tasks:
            _fail(f"plan: duplicate task_id '{task['task_id']}'")
        tasks[task["task_id"]] = task

    for tid, task in tasks.items():
        for dep in task["dependencies"]:
            if dep not in tasks:
                _fail(f"plan: task '{tid}' references unknown dependency '{dep}'")

    _check_cycles(tasks)

    project = plan.get("project")
    if project is not None and (not isinstance(project, str) or not project.strip()):
        _fail("plan: 'project' must be a non-empty string or null")
    revision = plan.get("revision")
    if revision is not None and (not isinstance(revision, str) or not revision.strip()):
        _fail("plan: 'revision' must be a non-empty string or null")

    policy_mode = plan.get("policy_mode", "lead_decides")
    if policy_mode not in EXECUTION_PREFERENCES:
        _fail(f"plan: 'policy_mode' must be one of {EXECUTION_PREFERENCES}")

    eligible = conditional = lead_only = 0.0
    for task in tasks.values():
        effort = float(task["estimated_effort"])
        bucket = {"eligible": "eligible", "conditional": "conditional", "lead_only": "lead_only"}[task["local_eligibility"]]
        if bucket == "eligible":
            eligible += effort
        elif bucket == "conditional":
            conditional += effort
        else:
            lead_only += effort

    return {
        "tasks": [tasks[tid] for tid in tasks],
        "project": project,
        "revision": revision,
        "policy_mode": policy_mode,
        "frozen_total_effort": sum(float(t["estimated_effort"]) for t in tasks.values()),
        "eligible_effort": eligible,
        "conditional_effort": conditional,
        "lead_only_effort": lead_only,
        "weights_by_task": {tid: task["estimated_effort"] for tid, task in tasks.items()},
    }


def _rec(kind: str, code: str, task_id: str | None, severity: str, message: str) -> dict[str, Any]:
    return {"kind": kind, "code": code, "task_id": task_id, "severity": severity, "message": message}


def recommend(
    plan: Any,
    *,
    available_agents: list[str] | None = None,
    local_worker_ready: bool = False,
    policy_mode: str | None = None,
    recent_history: list[dict[str, Any]] | None = None,
    drift_threshold: float = 0.5,
) -> dict[str, Any]:
    """Pure deterministic advisory analysis of a plan. Never mutates anything, never enforces."""
    validated = validate_plan(plan)
    tasks: list[dict[str, Any]] = validated["tasks"]
    eff_mode = policy_mode if policy_mode is not None else validated["policy_mode"]
    if eff_mode not in EXECUTION_PREFERENCES:
        _fail(f"recommend: 'policy_mode' must be one of {EXECUTION_PREFERENCES}")

    recs: list[dict[str, Any]] = []

    for task in tasks:
        tid = task["task_id"]
        eligible = task["local_eligibility"] == "eligible"
        agent = task["suitable_agent"]

        # 1. Eligible + unassigned + local ready + agent constraint satisfied -> suggest local.
        if eligible and task["assigned_to"] == "unassigned" and local_worker_ready:
            if agent is None or (available_agents is not None and agent in available_agents):
                recs.append(_rec(
                    "advisory_recommendation", "delegate_to_local", tid, "info",
                    f"Task '{tid}' is eligible and unassigned; consider delegating it to the local worker.",
                ))

        # 2. Eligible but claimed by lead with no recorded reason.
        if eligible and task["assigned_to"] == "lead" and not task.get("takeover_reason"):
            recs.append(_rec(
                "advisory_recommendation", "unexplained_takeover", tid, "warn",
                f"Task '{tid}' is eligible but assigned to lead with no takeover_reason; consider recording a reason.",
            ))

        # 3. Declared suitable agent not present in the provided roster.
        if agent is not None and available_agents is not None and agent not in available_agents:
            recs.append(_rec(
                "advisory_recommendation", "agent_missing", tid, "warn",
                f"Task '{tid}' requires agent '{agent}', which is not in the available agents list.",
            ))

        # 4. Local-preferred/only policy while the local worker is not ready.
        if eff_mode in ("local_preferred", "local_only") and not local_worker_ready and eligible:
            note = " local_only forbids silent paid fallback." if eff_mode == "local_only" else ""
            recs.append(_rec(
                "advisory_recommendation", "local_unavailable", tid, "warn",
                f"Task '{tid}' is eligible but the local worker is not ready while policy is '{eff_mode}'.{note}",
            ))

        # 5. Repeated retries suggest the task is too large.
        if task.get("retry_count", 0) >= 2:
            recs.append(_rec(
                "advisory_recommendation", "poor_decomposition", tid, "warn",
                f"Task '{tid}' has retried {task['retry_count']} times; consider splitting it into smaller bounded deliverables.",
            ))

    # Drift detection: eligible work not actually executed locally under a local-leaning policy.
    history = recent_history or []
    eligible_rows = [h for h in history if isinstance(h, dict) and h.get("local_eligibility") == "eligible"]
    if len(eligible_rows) >= 3 and eff_mode in ("local_preferred", "local_only"):
        executed_locally = sum(1 for h in eligible_rows if h.get("executed_locally") is True)
        fraction = executed_locally / len(eligible_rows)
        if fraction < drift_threshold:
            recs.append(_rec(
                "advisory_recommendation", "local_drift_warning", None, "warn",
                f"Only {fraction:.0%} of eligible tasks were executed locally "
                f"({executed_locally}/{len(eligible_rows)}), below drift threshold {drift_threshold:.0%}.",
            ))

    # summary over validated aggregates
    summary = {
        "task_count": len(tasks),
        "frozen_total_effort": validated["frozen_total_effort"],
        "eligible_effort": validated["eligible_effort"],
        "conditional_effort": validated["conditional_effort"],
        "lead_only_effort": validated["lead_only_effort"],
        "eligible_share": (validated["eligible_effort"] / validated["frozen_total_effort"])
        if validated["frozen_total_effort"] > 0 else 0.0,
        "recommendation_count": len(recs),
        "warn_count": sum(1 for r in recs if r["severity"] == "warn"),
    }

    return {
        "policy_mode": eff_mode,
        "kind": "advisory_plan",
        "enforced": False,
        "observability_limit": OBSERVABILITY_LIMIT,
        "policy_note": POLICY_NOTE,
        "summary": summary,
        "recommendations": recs,
    }
