"""Route validation and route selection for executions: pure functions over provider facts."""
from __future__ import annotations

from dataclasses import dataclass, field

from ..resolver import find_model

_WAIT_RESOURCES = ("busy", "down")
_WAIT_QUOTA = ("quota_low", "quota_unknown")


def _allowed(prov: dict, model_id: str) -> bool:
    """True when the provider has no allowlist or the canonical model id is in it."""
    allow = prov.get("model_allowlist")
    return allow is None or model_id in allow


def _status_ok(model: dict) -> bool:
    """True when a registry model entry is not marked unavailable."""
    return model.get("status") != "unavailable"


def valid_combinations(providers: dict) -> list[dict]:
    """List one harness/provider row with its allowed, non-unavailable model ids, sorted by provider."""
    out = []
    for pid in sorted(providers):
        prov = providers[pid]
        models = [m["id"] for m in prov.get("models") or []
                  if _allowed(prov, m["id"]) and _status_ok(m)]
        out.append({"harness": prov.get("harness"), "provider": pid, "models": models})
    return out


def route_errors(route: dict, providers: dict) -> list[str]:
    """Plain-sentence errors for one route against the provider facts (empty when valid)."""
    errors: list[str] = []
    pid = route.get("provider")
    prov = providers.get(pid) if isinstance(pid, str) else None
    pairs = ", ".join(f"{q.get('harness')}/{p}" for p, q in sorted(providers.items()))
    if prov is None:
        errors.append(f"provider '{pid}' is not known; valid: {pairs}")
    elif route.get("harness") != prov.get("harness"):
        errors.append(f"harness '{route.get('harness')}' does not match provider '{pid}' "
                      f"(harness '{prov.get('harness')}'); valid: {pairs}")
    model = route.get("model")
    if not isinstance(model, str) or not model or model == "inherit":
        errors.append("model must be a non-empty string other than 'inherit'")
    elif prov is not None:
        m = find_model(prov, model)
        if m is None:
            errors.append(f"model '{model}' is not registered for provider '{pid}'")
        elif not _allowed(prov, m["id"]):
            errors.append(f"model '{m['id']}' is outside the allowlist for provider '{pid}'")
        elif not _status_ok(m):
            errors.append(f"model '{m['id']}' is marked unavailable for provider '{pid}'")
    return errors


def execution_errors(execution: dict, providers: dict) -> list[str]:
    """Plain-sentence errors for a whole execution: per-route errors plus mode and duplication rules."""
    errors: list[str] = []
    routes = execution.get("routes") or []
    mode = execution.get("mode")
    if mode == "fixed" and len(routes) != 1:
        errors.append(f"mode 'fixed' requires exactly one route, got {len(routes)}")
    seen: set = set()
    seen_cloud = False
    for i, route in enumerate(routes, 1):
        for err in route_errors(route, providers):
            errors.append(f"route {i}: {err}")
        pid, model = route.get("provider"), route.get("model")
        prov = providers.get(pid) if isinstance(pid, str) else None
        if prov is not None:
            locality = prov.get("locality")
            if mode == "quota_aware" and locality == "cloud" and not route.get("quota"):
                errors.append(f"route {i}: quota_aware mode needs a quota block for cloud route '{pid}'")
            if mode == "local_first":
                if locality == "local" and seen_cloud:
                    errors.append(f"route {i}: local route '{pid}' may not come after a cloud route in local_first mode")
                if locality == "cloud":
                    seen_cloud = True
        if isinstance(pid, str) and isinstance(model, str):
            if (pid, model) in seen:
                errors.append(f"route {i}: duplicate provider/model pair '{pid}/{model}'")
            seen.add((pid, model))
    return errors


@dataclass(frozen=True)
class Choice:
    """What the scheduler should do next for one execution: run a route, wait, or fail."""

    action: str
    route: dict | None
    reason: str
    considered: list = field(default_factory=list)
    retry_at: int | None = None


def _earliest(retries: list) -> int | None:
    """Smallest known reset timestamp in a list that may hold None entries."""
    known = [r for r in retries if r is not None]
    return min(known) if known else None


def _no_run_reason(considered: list) -> str:
    """One sentence naming what stopped every route from running."""
    if not considered:
        return "no routes are listed for this execution"
    parts = "; ".join(f"{c['provider']}/{c['model']}: {c['detail'] or c['result']}" for c in considered)
    return f"no route can run now ({parts})"


def choose(execution: dict, providers: dict, *, availability: dict, quota: dict,
           approved: frozenset = frozenset()) -> Choice:
    """Walk the routes in order and return the first runnable route or why none could run."""
    routes = execution.get("routes") or []
    considered: list = []
    quota_retries: list = []

    def stop(action: str, reason: str, route: dict | None = None) -> Choice:
        return Choice(action, route, reason, list(considered), _earliest(quota_retries)
                      if action == "wait_quota" else None)

    for i, route in enumerate(routes):
        pid = route.get("provider")
        model = route.get("model")
        entry = {"index": i, "provider": pid, "model": model, "result": None, "detail": ""}
        considered.append(entry)
        errors = route_errors(route, providers)
        if errors:
            entry["result"], entry["detail"] = "invalid", "; ".join(errors)
            continue
        prov = providers[pid]
        if not prov.get("delegation_authorized", False):
            entry["result"], entry["detail"] = "not_authorized", f"provider '{pid}' is not delegation_authorized"
            continue
        avail = availability.get(pid)
        state = (avail or {}).get("state", "down")
        detail = (avail or {}).get("detail", "")
        if state == "refused":
            entry["result"], entry["detail"] = "refused", detail or f"provider '{pid}' refused"
            continue
        if state == "down":
            entry["result"], entry["detail"] = "down", detail or f"provider '{pid}' is down"
            continue
        if state == "busy":
            entry["result"], entry["detail"] = "busy", detail or f"provider '{pid}' is busy"
            continue
        block = route.get("quota")
        if block is not None:
            reading = quota.get(i) or {"state": "unknown", "detail": "no quota reading"}
            qstate = reading.get("state", "unknown")
            qdetail = reading.get("detail", "")
            if qstate == "low":
                quota_retries.append(reading.get("resets_at"))
                entry["result"], entry["detail"] = "quota_low", qdetail or f"quota low for '{pid}'"
                continue
            if qstate == "unknown":
                quota_retries.append(reading.get("resets_at"))
                entry["result"], entry["detail"] = "quota_unknown", qdetail or f"quota unknown for '{pid}'"
                on_unknown = block.get("on_unknown", "wait")
                if on_unknown == "next_route":
                    continue
                if on_unknown == "fail":
                    return stop("fail", f"quota is unknown for {pid}/{model} and on_unknown is 'fail'")
                return stop("wait_quota", f"quota is unknown for {pid}/{model}; waiting for a reading")
        if route.get("requires_approval") and i not in approved:
            entry["result"], entry["detail"] = "needs_approval", f"route {i} needs approval"
            return stop("wait_approval", f"route {i} ({pid}/{model}) needs approval", route)
        entry["result"], entry["detail"] = "chosen", f"provider '{pid}' is ready"
        return stop("run", f"run on {pid}/{model}", route)

    results = [c["result"] for c in considered]
    reason = _no_run_reason(considered)
    if execution.get("on_unavailable") == "fail":
        return stop("fail", reason + "; on_unavailable is 'fail'")
    if any(r in _WAIT_RESOURCES for r in results):
        return stop("wait_resources", reason)
    if any(r in _WAIT_QUOTA for r in results):
        return stop("wait_quota", reason)
    return stop("fail", reason + "; nothing can change by waiting")
