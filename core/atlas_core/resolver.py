"""Provider/model resolution and live provider facts. No fallback anywhere.

Precedence (first match wins, independently for provider and model):
  1. explicit provider/model override   (refused if the agent forbids it, the
     provider/model is unknown, or the model is outside the provider's
     models/aliases/allowlist)
  2. agent pin                          (execution.provider / execution.model)
  3. the caller's own provider with model 'inherit' (Atlas passes NO model flag,
     so the harness uses whatever it is configured with)
  4. otherwise: error `caller_unknown` — "specify --provider".

Pi as a caller: Pi's own configured default provider is not
an Atlas provider. Caller `pi` maps to provider `pi-local`,
but pi-local runs Pi with an Atlas-owned agent dir that deliberately has NO
default model, so 'inherit' cannot mean anything there: resolution fails with
`model_required` until the model is given explicitly (`--model <id>`) or the
agent pins it. Atlas never silently substitutes another model for "Pi's model".
"""
from __future__ import annotations

import functools
import os
import re
import subprocess
import shutil
import urllib.error
import urllib.request
from typing import Any

from . import config
from .paths import AtlasPaths

# trusted caller ids (installer-written `--caller` / CLI `--caller`) -> provider
CALLER_PROVIDERS = {
    "claude": "claude",
    "claude-code": "claude",
    "codex": "codex",
    "antigravity": "antigravity",
    "agy": "antigravity",
    "pi": "pi-local",
}
# provider ids whose executor cannot honour 'inherit' (Atlas-owned config, no default model)
MODEL_REQUIRED = {"pi"}
EXECUTOR_BINARIES = {"claude": "claude", "codex": "codex", "antigravity": "agy", "pi": "pi"}
SANDBOX_EXEC = "/usr/bin/sandbox-exec"
SANDBOXED_ISOLATION = ("kernel_sandbox", "native_sandbox")
AUTH_LABELS = {"subscription": "subscription (native CLI login)", "local": "local", "unknown": "unknown"}
CAPABILITY_FREE = {"filesystem_read", "filesystem_write"}   # permissions, not model capabilities
HEALTH_TIMEOUT = 2.0


def auth_label(prov: dict) -> str:
    return AUTH_LABELS.get(prov.get("auth", "unknown"), "unknown")


def find_model(prov: dict, name: str) -> dict | None:
    for m in prov.get("models") or []:
        if name == m["id"] or name in (m.get("aliases") or []):
            return m
    return None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


# A model server is on this machine: never ask a proxy for it, never follow it elsewhere.
LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


def probe_endpoint(endpoint: str, path: str = "/health") -> dict:
    """GET <base><path>, by default /health. 2 s timeout. Never sends a key, so the path must answer without one."""
    base = endpoint.rstrip("/")
    if base.endswith("/v1"):
        base = base[:-3]
    url = base + path
    try:
        with LOCAL_OPENER.open(urllib.request.Request(url, method="GET"), timeout=HEALTH_TIMEOUT) as r:
            return {"url": url, "reachable": True, "http_status": r.status}
    except urllib.error.HTTPError as e:
        return {"url": url, "reachable": True, "http_status": e.code}
    except (urllib.error.URLError, OSError, ValueError) as e:
        return {"url": url, "reachable": False, "error": e.__class__.__name__}


def probe_provider(prov: dict) -> dict:
    """Probe a provider's model server at its configured `health_path`; adds "healthy" (it answered 200)."""
    h = probe_endpoint(prov["endpoint"], prov.get("health_path") or "/health")
    return {**h, "healthy": h["reachable"] and h.get("http_status") == 200}


def binary_path(executor: str, path_env: str | None = None) -> str | None:
    b = EXECUTOR_BINARIES.get(executor)
    return shutil.which(b, path=path_env if path_env is not None else os.environ.get("PATH")) if b else None


def provider_live(pid: str, prov: dict) -> dict:
    ex = prov.get("executor", "none")
    live: dict[str, Any] = {"binary": EXECUTOR_BINARIES.get(ex), "binary_present": bool(binary_path(ex))}
    if ex == "pi":
        live["sandbox_exec_present"] = os.access(SANDBOX_EXEC, os.X_OK)
    if prov.get("endpoint"):
        h = probe_provider(prov)
        live["endpoint"] = h["url"]
        live["endpoint_reachable"] = h["healthy"]
        live["endpoint_http_status"] = h.get("http_status")
    ready = live["binary_present"] and live.get("sandbox_exec_present", True) and live.get("endpoint_reachable", True)
    live["state"] = "ready" if ready else ("binary_missing" if not live["binary_present"] else "endpoint_down"
                                           if not live.get("endpoint_reachable", True) else "sandbox_missing")
    return live


CODEX_OLDEST = (0, 169, 0)      # before this, `codex exec` could trust a project by itself and then start the servers in its .codex folder


def codex_refusal(answer: str) -> str | None:
    """Why the Codex that gives this answer to `--version` may not be a worker. A preview of the oldest version counts as older."""
    m = re.fullmatch(r"codex(?:-cli)? (\d+)\.(\d+)\.(\d+)(-[0-9A-Za-z.-]+)?(?:\+\S+)?", answer.strip())
    if m and ((v := tuple(map(int, m.group(1, 2, 3)))) > CODEX_OLDEST or (v == CODEX_OLDEST and not m[4])):
        return None
    found = f"this is {answer.strip().split()[-1][:40]}" if m else "its version could not be read"
    return (f"Codex workers need Codex {'.'.join(map(str, CODEX_OLDEST))} or later, and {found}. Older versions may start MCP servers from a project's own settings. "
            "Update Codex, or use another provider. Loading agents and using Atlas from Codex still work")


@functools.lru_cache(maxsize=8)
def _codex_answer(program: str, changed: int) -> str:
    """What this program file says its version is; asked again when the file changes."""
    try:
        return subprocess.run([program, "--version"], capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL).stdout
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""


def delegation(paths: AtlasPaths, pid: str, prov: dict, *, sandbox_required: bool = True) -> dict:
    """Whether Atlas would start a delegated run on this provider at all, and every reason why not. These are the
    settings that `runner.start` enforces; whether the program and server answer right now is `provider_live`."""
    why = []
    if not prov.get("delegation_authorized", False):
        why.append({"code": "delegation_unauthorized", "reason": "you have not authorized it (delegation_authorized in config/providers.yaml)"})
    if prov.get("executor", "none") not in EXECUTOR_BINARIES:
        why.append({"code": "provider_unavailable", "reason": "Atlas has no way to start it"})
    iso = prov.get("isolation", "none")
    if sandbox_required and iso not in SANDBOXED_ISOLATION and not config.policy(paths)["allow_unsandboxed_cloud_runs"]:
        why.append({"code": "isolation_unavailable", "reason": f"its isolation is '{iso}' and a sandbox is required; use load mode, or allow_unsandboxed_cloud_runs in config/policy.yaml"})
    if not why and prov.get("executor") == "codex" and (program := binary_path("codex")):
        if old := codex_refusal(_codex_answer(program, os.stat(program).st_mtime_ns)):
            why.append({"code": "isolation_unavailable", "reason": old})
    return {"eligible": not why, "blockers": why}


def list_models(paths: AtlasPaths) -> list[dict]:
    """One row per provider model (+ an 'inherit' row per provider). Registry status
    (verified/available/inferred/unavailable) is kept as-is; live facts are added."""
    out = []
    for pid, prov in config.providers(paths).items():
        live = provider_live(pid, prov)
        common = {
            "provider": pid, "provider_description": prov.get("description", ""),
            "executor": prov.get("executor"), "locality": prov.get("locality"),
            "account_mode": auth_label(prov), "isolation": prov.get("isolation", "none"),
            "delegation_authorized": bool(prov.get("delegation_authorized", False)), "delegation": delegation(paths, pid, prov),
            "endpoint": prov.get("endpoint"), "model_allowlist": prov.get("model_allowlist"),
            "live": live, "global_default_model": None,
        }
        if prov.get("executor") not in MODEL_REQUIRED:
            out.append({**common, "model": "inherit", "aliases": [], "capabilities": [], "status": "unverified",
                        "evidence": "no model flag is passed; the harness uses its own configured model",
                        "allowed": True})
        allow = prov.get("model_allowlist")
        for m in prov.get("models") or []:
            out.append({**common, **({"endpoint": m["on_demand"]["endpoint"], "on_demand": True}
                                     if m.get("on_demand") else {}), "model": m["id"], "aliases": m.get("aliases") or [],
                        "capabilities": m.get("capabilities") or [], "status": m.get("status", "inferred"),
                        "evidence": m.get("evidence", ""),
                        "allowed": allow is None or m["id"] in allow})
    return out


# ------------------------------------------------------------------ resolve

def _err(errors: list, code: str, message: str) -> None:
    errors.append({"code": code, "message": message})


def _chk(checks: list, cid: str, status: str, message: str) -> None:
    checks.append({"id": cid, "status": status, "message": message})


def detect_caller(caller: str | None) -> tuple[str | None, str]:
    if caller:
        return caller, "caller label from launcher or CLI (routing hint; grants no authority)"
    if os.environ.get("CLAUDECODE"):
        return "claude", "env_hint CLAUDECODE (hint only, not authenticated)"
    return None, "none"


def agent_profile(paths: AtlasPaths, agent: str) -> tuple[dict, dict]:
    """Return (status record, profile). Raises AgentError via agents module."""
    from . import agents as _agents
    st = _agents.get_agent(paths, agent)
    return st, st.get("profile") or {}


def resolve(paths: AtlasPaths, agent: str | None = None, provider: str | None = None, model: str | None = None,
            caller: str | None = None, mode: str = "run", profile: dict | None = None,
            cwd: str | None = None, worker_policy: dict | None = None) -> dict:
    from . import worker_policy as _wp

    provs = config.providers(paths)
    checks: list[dict] = []
    errors: list[dict] = []
    status_rec = None
    if profile is None and agent:
        status_rec, profile = agent_profile(paths, agent)
        if not status_rec.get("invokable"):
            _chk(checks, "agent.invokable", "warn", f"agent '{agent}' is {status_rec.get('status')}: {status_rec.get('reason')}")
    profile = profile or {}
    ex = profile.get("execution") or {}
    pin_p = ex.get("provider", "inherit")
    pin_m = ex.get("model", "inherit")
    allowed = list(ex.get("allowed_providers") or [])
    caller_id, caller_source = detect_caller(caller)
    wp = _wp.effective_policy(paths, caller=caller_id, cwd=cwd, task_policy=worker_policy)
    wp_mode = wp["mode"]
    out: dict[str, Any] = {"agent": agent, "mode": mode, "caller": caller_id, "caller_source": caller_source,
                           "provider": None, "provider_source": None, "model": None, "model_source": None,
                           "requested_model": None, "checks": checks, "errors": errors, "ok": False,
                           "isolation": None, "delegation_authorized": False, "account_mode": None,
                           "global_default_model": None, "worker_policy": wp,
                           "fallback_action": wp.get("on_unavailable", "refuse")}
    if provider == "inherit":
        provider = None
    if model == "inherit":
        model = None
    explicit_provider = provider
    explicit_model = model

    # ---- apply configurable worker policy (run mode only; load runs in leader session)
    policy_provider, policy_model, policy_src = None, None, None
    if mode == "run" and wp_mode != "inherit":
        policy_src = f"worker_policy:{wp['source']}"
        if wp_mode == "direct_only":
            _err(errors, "worker_policy_denied",
                 f"worker policy is direct_only ({wp['source']}): execute directly in the leader session or use load mode")
        elif wp_mode == "fixed_worker":
            if explicit_provider and explicit_provider != wp["provider"]:
                _err(errors, "worker_policy_denied",
                     f"worker policy ({wp['source']}) fixes provider to '{wp['provider']}', refusing '{explicit_provider}'")
            if explicit_model and wp.get("model") and explicit_model != wp["model"]:
                # allow aliases that resolve to the same canonical model id
                target_p = provs.get(wp["provider"]) or {}
                m_req = find_model(target_p, explicit_model)
                if not m_req or m_req["id"] != wp["model"]:
                    _err(errors, "worker_policy_denied",
                         f"worker policy ({wp['source']}) fixes model to '{wp['model']}', refusing '{explicit_model}'")
            policy_provider, policy_model = wp["provider"], wp.get("model")
        elif wp_mode == "local_only":
            if explicit_provider:
                if explicit_provider in provs and provs[explicit_provider].get("locality") != "local":
                    _err(errors, "worker_policy_denied",
                         f"worker policy ({wp['source']}) is local_only: refusing non-local provider '{explicit_provider}'")
            elif wp.get("provider"):
                policy_provider, policy_model = wp["provider"], wp.get("model")
            elif wp.get("allowed_workers") and len(wp["allowed_workers"]) == 1:
                policy_provider = wp["allowed_workers"][0]["provider"]
                policy_model = wp["allowed_workers"][0].get("model")
            else:
                local_auth = [k for k, v in provs.items() if v.get("locality") == "local" and v.get("delegation_authorized")]
                if len(local_auth) == 1:
                    policy_provider = local_auth[0]
                    allow_m = provs[policy_provider].get("model_allowlist") or []
                    if len(allow_m) == 1:
                        policy_model = allow_m[0]
                elif not local_auth:
                    _err(errors, "provider_unavailable", "worker policy is local_only but no delegation-authorized local provider is configured")
                else:
                    _err(errors, "worker_policy_denied", f"worker policy is local_only with multiple local providers {sorted(local_auth)}; specify provider/model")
        elif wp_mode == "approved_pool":
            pool = wp.get("allowed_workers") or []
            if not explicit_provider:
                if wp.get("provider"):
                    policy_provider, policy_model = wp["provider"], wp.get("model")
                elif len(pool) == 1:
                    policy_provider, policy_model = pool[0]["provider"], pool[0].get("model")

    # ---- provider: the 'natural' choice is the agent pin, else the caller's own provider
    natural, natural_src = None, None
    if pin_p != "inherit":
        natural, natural_src = pin_p, "agent_pin"
    elif caller_id and CALLER_PROVIDERS.get(caller_id):
        natural, natural_src = CALLER_PROVIDERS[caller_id], f"caller:{caller_id}"
    if explicit_provider:
        if explicit_provider not in provs:
            _err(errors, "unknown_provider", f"unknown provider '{explicit_provider}'; known: {sorted(provs)}")
        elif agent and explicit_provider != natural and not ex.get("allow_provider_override", True):
            _err(errors, "override_forbidden", f"agent '{agent}' forbids provider override "
                                               f"(would use '{natural or 'caller provider'}')")
        out["provider"], out["provider_source"] = explicit_provider, "explicit"
    elif policy_provider:
        if agent and policy_provider != natural and not ex.get("allow_provider_override", True):
            _err(errors, "override_forbidden", f"agent '{agent}' forbids provider override "
                                               f"(worker policy requested '{policy_provider}')")
        out["provider"], out["provider_source"] = policy_provider, policy_src
    elif natural:
        out["provider"], out["provider_source"] = natural, natural_src
    elif caller_id:
        _err(errors, "caller_unknown", f"caller '{caller_id}' has no provider mapping; specify --provider")
    else:
        _err(errors, "caller_unknown", "caller unknown (no --caller, no harness hint); specify --provider")
    pid = out["provider"]
    prov = provs.get(pid) if pid else None
    if pid and prov is None and not errors:
        _err(errors, "unknown_provider", f"provider '{pid}' is not in config/providers.yaml")
    if pid and allowed and pid not in allowed:
        _err(errors, "provider_not_allowed", f"agent '{agent}' allows only providers {allowed}, not '{pid}'")
    # ---- model
    if prov is not None:
        out["isolation"] = prov.get("isolation", "none")
        out["delegation_authorized"] = bool(prov.get("delegation_authorized", False))
        out["account_mode"] = auth_label(prov)
        natural_m = pin_m if (pin_m != "inherit" and (pin_p == pid or pin_p == "inherit")) else None
        if explicit_model:
            if agent and explicit_model != natural_m and not ex.get("allow_model_override", True):
                _err(errors, "override_forbidden", f"agent '{agent}' forbids model override "
                                                   f"(would use '{natural_m or 'inherit'}')")
            req, src = explicit_model, "explicit"
        elif policy_model:
            if agent and policy_model != natural_m and not ex.get("allow_model_override", True):
                _err(errors, "override_forbidden", f"agent '{agent}' forbids model override "
                                                   f"(worker policy requested '{policy_model}')")
            req, src = policy_model, policy_src
        elif natural_m:
            req, src = natural_m, "agent_pin"
        elif prov.get("default_model"):
            req, src = prov["default_model"], "provider_default"
        else:
            req, src = None, "inherit"
        m = None
        if req is not None:
            m = find_model(prov, req)
            allow = prov.get("model_allowlist")
            if m is None:
                _err(errors, "unknown_model", f"model '{req}' is not registered for provider '{pid}'; "
                                              + (f"choose one of {[x['id'] for x in prov['models']]}" if prov.get("models") else
                                                 f"none is. List it under `models:` of '{pid}' in config/providers.yaml, or leave the model out to use the tool's own"))
            elif allow is not None and m["id"] not in allow:
                _err(errors, "model_not_allowed", f"model '{m['id']}' is outside the allowlist {allow} for '{pid}'")
            elif m.get("status") == "unavailable":
                _err(errors, "model_unavailable", f"model '{m['id']}' is marked unavailable for '{pid}'")
            else:
                out["model"] = m["id"]
                out["model_status"] = m.get("status", "inferred")
                if mode == "run" and m.get("on_demand") and not explicit_model:
                    _err(errors, "model_required", f"on-demand model '{m['id']}' must be selected explicitly")

        else:
            if prov.get("executor") in MODEL_REQUIRED:
                note = (" Pi's own default provider is not an Atlas provider; Atlas does not "
                        "substitute a model for it." if (caller_id == "pi" and src == "inherit") else "")
                _err(errors, "model_required",
                     f"provider '{pid}' needs an explicit model (allowlist {prov.get('model_allowlist')}); "
                     f"pass --model.{note}")
            else:
                out["model"] = "inherit"
                out["model_status"] = "unverified"
        out["model_source"] = src
        out["requested_model"] = req or "inherit"
        # ---- post-resolution worker policy compliance checks (run mode)
        if mode == "run" and wp_mode != "inherit" and not errors:
            if wp_mode == "local_only" and prov.get("locality") != "local":
                _err(errors, "worker_policy_denied",
                     f"worker policy ({wp['source']}) is local_only: refusing '{pid}' (locality={prov.get('locality')})")
            elif wp_mode == "approved_pool":
                pool = wp.get("allowed_workers") or []
                matched = any(
                    e["provider"] == pid and (e.get("model") is None or e["model"] == out["model"])
                    for e in pool
                )
                if not matched:
                    _err(errors, "worker_policy_denied",
                         f"worker '{pid}/{out['model']}' is not in approved_pool ({wp['source']}): {pool}")
            if not errors:
                _chk(checks, "worker_policy", "pass", f"mode={wp_mode} ({wp['source']}), on_unavailable={wp['on_unavailable']}")
        # ---- project policies are hard limits, whatever layer chose the worker
        if mode == "run":
            for c in wp.get("ceilings") or []:
                why = _wp.ceiling_violation(paths, c, pid, out["model"])
                if why and not any(e["code"] == "worker_policy_denied" for e in errors):
                    _err(errors, "worker_policy_denied", f"project worker policy is a hard limit; {why}")
        # ---- capabilities (fail only when known-missing)
        reqs = sorted(set(profile.get("requirements") or []) - CAPABILITY_FREE)
        if "local_only" in reqs and prov.get("locality") != "local":
            _err(errors, "capability_mismatch", f"agent requires local_only but provider '{pid}' is {prov.get('locality')}")
        if m is not None and reqs:
            lacking = [r for r in reqs if r not in (m.get("capabilities") or []) and r != "local_only"]
            if lacking:
                _err(errors, "capability_mismatch", f"model '{m['id']}' lacks required capabilities {lacking}")
            else:
                _chk(checks, "capabilities", "pass", f"model '{m['id']}' declares {reqs}")
        elif reqs:
            _chk(checks, "capabilities", "unverified",
                 f"inherited model is not known to Atlas; requirements {reqs} not verifiable before the run")
        # ---- informational: what start() will enforce
        if mode == "run":
            can = out["delegation"] = delegation(paths, pid, prov, sandbox_required=ex.get("sandbox_required", True))
            for b in can["blockers"]:
                if b["code"] != "isolation_unavailable" or prov.get("isolation") in SANDBOXED_ISOLATION:
                    _chk(checks, "delegation", "warn", f"provider '{pid}': {b['reason']}: runs will be refused")
            if ex.get("sandbox_required", True) and out["isolation"] not in SANDBOXED_ISOLATION \
                    and not config.policy(paths)["allow_unsandboxed_cloud_runs"]:
                _chk(checks, "isolation", "warn", f"provider '{pid}' isolation is '{out['isolation']}' and "
                                                  "sandbox_required=true: runs will be refused (use load mode)")
        else:
            _chk(checks, "mode", "pass", "load mode: the current session's own model is used; no second model call")
    out["ok"] = not errors
    if mode == "run":       # `ok` says that a provider and model were found; this says whether a run would be accepted
        can = out.setdefault("delegation", {"eligible": False, "blockers": []})
        can["blockers"] += [{"code": e["code"], "reason": e["message"]} for e in errors]
        can["eligible"] = not can["blockers"]
    return out
