"""Configurable worker execution policy (task / session / project scopes).

A project policy is an authorization boundary. Task and session policies choose
*within* it (precedence task > session > project decides the default worker), and
`ceiling_violation` then checks the resolved worker against every project policy that
covers the cwd, including those of enclosing registered projects. Nothing a caller
passes can widen it.

Keeps the calling harness as leader and preserves provider inheritance by default.
Never silently substitutes a different provider/model or consumes another cloud
subscription. Delegated workers (ATLAS_DELEGATION_DEPTH > 0 or agent-scoped MCP)
cannot modify worker policies.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from . import config
from .events import log_event, now_iso
from .fsutil import file_lock, read_json, write_json
from .paths import AtlasPaths, canonical, is_within, resolve_user_path

MODES = ("inherit", "local_only", "fixed_worker", "approved_pool", "direct_only")
FALLBACKS = ("refuse", "ask_leader", "direct_leader")
NATIVE_SUBAGENTS_NOTE = (
    "Enforced for all Atlas-mediated delegated runs (atlas_run_agent / atlas run). "
    "Native harness-internal subagents run inside the host harness outside Atlas's "
    "process boundary and follow SKILL.md guidance on a best-effort basis only."
)


def _fail(message: str, code: str = "invalid", **details: Any):
    from .api import AtlasError
    raise AtlasError(message, code, **details)


def check_not_worker() -> None:
    """Prevent delegated workers from modifying execution or permission policies."""
    raw = os.environ.get("ATLAS_DELEGATION_DEPTH", "0") or "0"
    try:
        depth = int(raw)
    except ValueError:
        depth = 1
    if depth > 0:
        _fail("delegated workers cannot modify worker execution policy", "forbidden")


def _store_path(paths: AtlasPaths) -> Path:
    return paths.state / "worker_policies.json"


def _lock_path(paths: AtlasPaths) -> Path:
    return paths.state / "worker_policies.lock"


def _default_policy() -> dict:
    return {
        "mode": "inherit",
        "provider": None,
        "model": None,
        "allowed_workers": [],
        "on_unavailable": "refuse",
        "scope": "default",
        "source": "default",
        "set_by": None,
        "updated_at": None,
    }


def _normalize_worker_entry(item: Any) -> dict:
    if isinstance(item, str):
        p, _, m = item.partition(":")
        return {"provider": p.strip(), "model": m.strip() or None}
    if isinstance(item, dict) and isinstance(item.get("provider"), str) and item["provider"].strip():
        m = item.get("model")
        return {"provider": item["provider"].strip(), "model": m.strip() if isinstance(m, str) and m.strip() else None}
    _fail("each allowed_workers entry must be 'provider[:model]' or {provider, model?}", "invalid")


def validate_policy(paths: AtlasPaths, raw: dict, *, scope: str = "session") -> tuple[dict, list[str]]:
    """Validate a worker policy against the live config/providers.yaml registry."""
    from . import resolver

    if not isinstance(raw, dict):
        _fail("worker_policy must be an object", "invalid")
    mode = raw.get("mode", "inherit")
    if mode not in MODES:
        _fail(f"worker_policy.mode must be one of {list(MODES)}, got {mode!r}", "invalid")
    on_unavail = raw.get("on_unavailable", "refuse")
    if on_unavail not in FALLBACKS:
        _fail(f"worker_policy.on_unavailable must be one of {list(FALLBACKS)}, got {on_unavail!r}", "invalid")

    provs = config.providers(paths)
    provider = raw.get("provider") or None
    model = raw.get("model") or None
    if provider == "inherit":
        provider = None
    if model == "inherit":
        model = None
    allowed_raw = raw.get("allowed_workers") or []
    if not isinstance(allowed_raw, list):
        _fail("worker_policy.allowed_workers must be a list", "invalid")
    allowed = [_normalize_worker_entry(x) for x in allowed_raw]
    warnings: list[str] = []

    def check_pair(pid: str, mid: str | None, *, require_local: bool = False) -> tuple[str, str | None]:
        if pid not in provs:
            _fail(f"unknown provider '{pid}'; available in config/providers.yaml: {sorted(provs)}", "unknown_provider")
        prov = provs[pid]
        if require_local and prov.get("locality") != "local":
            _fail(f"provider '{pid}' is '{prov.get('locality')}', not local (required by local_only)", "worker_policy_invalid")
        resolved_m = None
        if mid is not None:
            m = resolver.find_model(prov, mid)
            allow = prov.get("model_allowlist")
            if m is None:
                _fail(f"model '{mid}' is not registered for provider '{pid}'; choose from {[x['id'] for x in prov.get('models') or []]}", "unknown_model")
            if allow is not None and m["id"] not in allow:
                _fail(f"model '{m['id']}' is outside allowlist {allow} for '{pid}'", "model_not_allowed")
            if m.get("status") == "unavailable":
                _fail(f"model '{m['id']}' is marked unavailable for '{pid}'", "model_unavailable")
            resolved_m = m["id"]
        elif prov.get("executor") in resolver.MODEL_REQUIRED:
            allow = prov.get("model_allowlist") or []
            _fail(f"provider '{pid}' requires an explicit model (allowlist: {allow}); pass model explicitly", "model_required")
        if not prov.get("delegation_authorized", False):
            warnings.append(f"provider '{pid}' is not delegation_authorized in config/providers.yaml: delegated runs will be refused")
        if prov.get("isolation", "none") not in resolver.SANDBOXED_ISOLATION and not config.policy(paths)["allow_unsandboxed_cloud_runs"]:
            warnings.append(f"provider '{pid}' isolation is '{prov.get('isolation')}' (unsandboxed cloud runs disabled): delegated runs will be refused")
        return pid, resolved_m

    if mode == "fixed_worker":
        if not provider:
            _fail("fixed_worker mode requires an explicit provider", "invalid")
        provider, model = check_pair(provider, model)
        allowed = [{"provider": provider, "model": model}]
    elif mode == "local_only":
        local_provs = [k for k, v in provs.items() if v.get("locality") == "local"]
        if not local_provs:
            _fail("no local providers are configured in config/providers.yaml", "provider_unavailable")
        if provider:
            provider, model = check_pair(provider, model, require_local=True)
        if allowed:
            allowed = [{"provider": p, "model": m} for p, m in (check_pair(e["provider"], e["model"], require_local=True) for e in allowed)]
    elif mode == "approved_pool":
        if not allowed:
            _fail("approved_pool mode requires a non-empty allowed_workers list", "invalid")
        allowed = [{"provider": p, "model": m} for p, m in (check_pair(e["provider"], e["model"]) for e in allowed)]
        if provider:
            provider, model = check_pair(provider, model)
            if not any(e["provider"] == provider and (e["model"] is None or e["model"] == model) for e in allowed):
                _fail(f"default worker '{provider}' is not in allowed_workers", "invalid")
    elif mode in ("inherit", "direct_only"):
        provider, model, allowed = None, None, []

    out = {
        "mode": mode,
        "provider": provider,
        "model": model,
        "allowed_workers": allowed,
        "on_unavailable": on_unavail,
        "scope": scope,
        "source": scope,
        "set_by": raw.get("set_by"),
        "updated_at": raw.get("updated_at"),
    }
    return out, warnings


def project_policies(paths: AtlasPaths, cwd: str | os.PathLike | None) -> list[dict]:
    """Policies of every registered project containing cwd, innermost first. A nested
    entry without its own policy is still bound by the project around it."""
    if not cwd:
        return []
    target = canonical(cwd)
    found = []
    for entry in config.projects(paths):
        root = canonical(resolve_user_path(entry["path"], paths.home))
        wp = entry.get("worker_policy")
        if wp and is_within(target, root):
            pol, _ = validate_policy(paths, wp, scope="project")
            pol["source"] = f"project:{entry['id']}"
            if pol["mode"] != "inherit":
                found.append((len(root.parts), pol))
    return [pol for _, pol in sorted(found, key=lambda x: x[0], reverse=True)]


def ceiling_violation(paths: AtlasPaths, pol: dict, provider: str | None, model: str | None) -> str | None:
    """Why provider/model is outside this policy, else None. Unknown means refused."""
    mode, src = pol["mode"], pol["source"]
    if mode == "inherit":
        return None
    if mode == "direct_only":
        return f"{src} is direct_only: delegated runs are not allowed"
    if provider is None:
        return f"{src} ({mode}) requires a resolved provider"
    if mode == "local_only":
        prov = config.providers(paths).get(provider) or {}
        if prov.get("locality") != "local":
            return f"{src} is local_only: refusing '{provider}'"
        if pol.get("provider") and not pol.get("allowed_workers") and provider != pol["provider"]:
            return f"{src} is limited to '{pol['provider']}': refusing '{provider}'"
    if mode == "fixed_worker" and (provider != pol["provider"] or (pol.get("model") and model != pol["model"])):
        return f"{src} fixes the worker to '{pol['provider']}/{pol.get('model') or 'any'}': refusing '{provider}/{model}'"
    if (mode == "approved_pool" or pol.get("allowed_workers")) and not any(
            e["provider"] == provider and e.get("model") in (None, model) for e in pol["allowed_workers"]):
        return f"{src} allows only {pol['allowed_workers']}: refusing '{provider}/{model}'"
    return None


def get_session_policy(paths: AtlasPaths, caller: str | None = None) -> dict | None:
    data = read_json(_store_path(paths), {}) or {}
    sessions = data.get("sessions") or {}
    key = caller or "default"
    rec = sessions.get(key)
    if not rec:
        return None
    rec = dict(rec)
    rec["scope"] = "session"
    rec["source"] = f"session:{key}"
    return rec


def set_session_policy(paths: AtlasPaths, raw: dict, *, caller: str | None = None, by: str | None = None) -> dict:
    check_not_worker()
    paths.ensure_private_dirs()
    key = caller or "default"
    pol, warnings = validate_policy(paths, raw, scope="session")
    pol["source"] = f"session:{key}"
    pol["set_by"] = by or key
    pol["updated_at"] = now_iso()
    with file_lock(_lock_path(paths)):
        data = read_json(_store_path(paths), {"schema_version": 1, "sessions": {}}) or {"schema_version": 1, "sessions": {}}
        sessions = data.setdefault("sessions", {})
        if pol["mode"] == "inherit":
            sessions.pop(key, None)
        else:
            sessions[key] = pol
        write_json(_store_path(paths), data)
    log_event(paths, "worker_policy.updated", status="ok", caller=key, mode=pol["mode"],
              provider=pol.get("provider"), model=pol.get("model"), on_unavailable=pol["on_unavailable"])
    return {
        "policy": pol,
        "warnings": warnings,
        "native_subagents_note": NATIVE_SUBAGENTS_NOTE,
    }


def clear_session_policy(paths: AtlasPaths, caller: str | None = None) -> dict:
    check_not_worker()
    paths.ensure_private_dirs()
    key = caller or "default"
    with file_lock(_lock_path(paths)):
        data = read_json(_store_path(paths), {"schema_version": 1, "sessions": {}}) or {"schema_version": 1, "sessions": {}}
        (data.get("sessions") or {}).pop(key, None)
        write_json(_store_path(paths), data)
    log_event(paths, "worker_policy.cleared", status="ok", caller=key)
    return {"cleared": key, "policy": _default_policy(), "native_subagents_note": NATIVE_SUBAGENTS_NOTE}


def effective_policy(paths: AtlasPaths, *, caller: str | None = None, cwd: str | os.PathLike | None = None,
                     task_policy: dict | None = None) -> dict:
    """The policy that picks the default worker (task > session > project > default), plus
    `ceilings`: the project policies the resolved worker must also satisfy."""
    ceilings = project_policies(paths, cwd)
    chosen = None
    if task_policy:
        pol, _ = validate_policy(paths, task_policy, scope="task")
        pol["source"] = "task"
        if pol["mode"] != "inherit":     # 'inherit' states no preference; it never cancels another layer
            chosen = pol
    if chosen is None:
        sess = get_session_policy(paths, caller)
        if sess and sess.get("mode") != "inherit":
            chosen = sess
    chosen = dict(chosen or (ceilings[0] if ceilings else _default_policy()))
    # the stricter on_unavailable wins: refuse < ask_leader < direct_leader
    chosen["on_unavailable"] = min([chosen.get("on_unavailable", "refuse"), *(c["on_unavailable"] for c in ceilings)],
                                   key=FALLBACKS.index)
    chosen["ceilings"] = ceilings
    return chosen


def list_all(paths: AtlasPaths, *, caller: str | None = None, cwd: str | os.PathLike | None = None) -> dict:
    data = read_json(_store_path(paths), {}) or {}
    sessions = data.get("sessions") or {}
    proj_policies = {
        e["id"]: {"path": e["path"], "worker_policy": e["worker_policy"]}
        for e in config.projects(paths)
        if e.get("worker_policy")
    }
    return {
        "effective": effective_policy(paths, caller=caller, cwd=cwd),
        "sessions": sessions,
        "projects": proj_policies,
        "native_subagents_note": NATIVE_SUBAGENTS_NOTE,
    }
