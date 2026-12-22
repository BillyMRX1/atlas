"""Pure planning decisions for scheduled runs: missed dues, overlap, retry, step order."""
from __future__ import annotations

from dataclasses import dataclass

from .triggers import Due

ON_TIME = 120
MAX_RETRY_DELAY = 21600  # 6 hours; a retry is never scheduled later than this
_GOOD = {"succeeded", "completed_unverified"}

NEVER_RETRY = frozenset({"auth", "model_unavailable", "model_mismatch", "configuration_changed",
                         "workspace_unauthorized", "agent_scope_denied", "not_invokable",
                         "worker_policy_denied", "delegation_unauthorized", "isolation_unavailable",
                         "depth_exceeded", "approval_required", "invalid", "check_failed_setup", "cancelled", "input_refused"})

NOT_STARTED = {"concurrency_limit": "waiting_resources", "resource_held": "waiting_resources",
               "resource_busy": "waiting_resources", "project_busy": "waiting_resources",
               "provider_unavailable": "waiting_resources", "coordination_unavailable": "waiting_resources"}


@dataclass(frozen=True)
class Planned:
    """One queued due time, or a single Planned standing for all skipped ones together."""
    due: Due
    state: str
    reason: str | None


@dataclass(frozen=True)
class Next:
    """What to do after a failure or a wait: 'retry', 'wait' or 'stop'."""
    action: str
    state: str | None = None
    not_before: int | None = None
    reason: str = ""


def plan_due(dues: list[Due], now: int, missed: dict | None) -> list[Planned]:
    """Split due times into on-time (queued) and missed ones handled by policy."""
    cfg = missed or {}
    policy = cfg.get("policy", "coalesce")
    window = cfg.get("catchup_window_seconds", 43200)
    max_runs = cfg.get("max_catchup_runs", 3)
    ordered = sorted(dues, key=lambda d: d.at)
    ages = [now - int(d.at.timestamp()) for d in ordered]
    ontime = [i for i, age in enumerate(ages) if age <= ON_TIME]
    late = [i for i, age in enumerate(ages) if age > ON_TIME]
    queued: dict[int, str | None] = {}         # missed ones that still run
    skipped: list[int] = []
    if policy == "skip":
        skipped = late
    elif policy == "coalesce":
        if late and not ontime and ages[late[-1]] <= window:
            queued[late[-1]] = f"catching up after {len(late)} missed run(s)"
        skipped = [i for i in late if i not in queued]
    elif policy == "run_all":
        in_window = [i for i in late if ages[i] <= window][-max_runs:]
        queued = {i: "late run" for i in in_window}
        skipped = [i for i in late if i not in queued]
    else:
        raise ValueError(f"unknown missed policy {policy!r}")
    queued |= {i: None for i in ontime}
    out = [Planned(ordered[i], "queued", queued[i]) for i in sorted(queued)]
    if skipped:
        out.append(Planned(ordered[skipped[-1]], "skipped", f"{len(skipped)} missed run(s) skipped"))
    out.sort(key=lambda p: p.due.at)
    return out


def overlap(policy: str, *, active: int, pending: int) -> tuple[str, str | None]:
    """Decide what to do with a due time while earlier executions of the same schedule exist."""
    if policy == "allow":
        return "queue", None
    if policy == "skip":
        if active + pending > 0:
            return "skip", "the previous run has not finished"
        return "queue", None
    if policy == "queue_one":
        if pending > 0:
            return "skip", "one run is already waiting"
        return "queue", None
    if policy == "cancel_previous":
        if active + pending > 0:
            return "cancel_and_queue", None
        return "queue", None
    raise ValueError(f"unknown overlap policy {policy!r}")


def after_failure(category: str, *, attempt: int, retry: dict | None, now: int,
                  read_only_local: bool = False) -> Next:
    """What to do after attempt `attempt` of a step failed with category `category`."""
    cfg = retry or {}
    if category in NOT_STARTED:
        return Next("wait", NOT_STARTED[category], now + 30, "no work was done, so it waits")
    if category in NEVER_RETRY:
        return Next("stop", None, None, f"{category} problems are never retried")
    max_attempts = cfg.get("max_attempts", 1)
    base = cfg.get("backoff_seconds", 60)
    factor = cfg.get("backoff_factor", 2)
    repeatable = cfg.get("idempotent") is True or read_only_local
    if attempt < max_attempts and repeatable:
        delay = min(round(base * factor ** (attempt - 1)), MAX_RETRY_DELAY)
        return Next("retry", "queued", now + delay,
                    f"attempt {attempt} of {max_attempts} failed ({category}); next try in {delay} s")
    if not repeatable:
        reason = "the work is not declared repeatable, so it is not tried again"
    else:
        reason = f"all {attempt} attempts failed"
    return Next("stop", None, None, reason)


def merged_retry(definition: dict, step: dict) -> dict:
    """The step's retry keys over the definition's."""
    return {**definition.get("retry", {}), **step.get("retry", {})}


def final_state(outcomes: list[str]) -> str:
    """The run's final state from its steps' outcomes; empty or all-skipped is failed."""
    if not outcomes:
        return "failed"
    for name in ("cancelled", "timed_out", "interrupted"):
        if name in outcomes:
            return name
    if "failed" in outcomes:
        return "failed"
    if "completed_unverified" in outcomes:
        return "completed_unverified"
    if all(o == "skipped" for o in outcomes):
        return "failed"
    return "succeeded"


def step_order(work: list[dict], outcomes: dict[str, str]) -> tuple[dict | None, list[str]]:
    """The first runnable step and the ids to mark skipped, in work order. Finished steps are in `outcomes`."""
    known = dict(outcomes)
    skipped: list[str] = []
    for i, step in enumerate(work):
        if step["id"] in known:
            continue
        needs = step.get("needs") or ([work[i - 1]["id"]] if i else [])
        if any(known.get(n, "missing") not in _GOOD for n in needs):      # steps only need earlier ones, so each is decided
            known[step["id"]] = "skipped"
            skipped.append(step["id"])
            continue
        return step, skipped
    return None, skipped


def give_up(now: int, wait_deadline: int | None) -> bool:
    """True when a wait deadline is set and has passed."""
    return wait_deadline is not None and now >= wait_deadline
