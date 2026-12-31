"""The commands Atlas ships itself: read-only checks that write one report file, <out>/report.json."""
from __future__ import annotations

import statistics
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from .. import agents, config, coordination, redact, resolver
from ..fsutil import write_json
from ..paths import AtlasPaths, resolve_user_path
from ..coordination import local_resource
from ..runner import list_jobs
from .quota import OpenUsage
from ..platforms import is_link


def _save(out: Path, name: str, data: dict) -> None:
    """Write the command's report, private to the owner."""
    write_json(out / "report.json", {"command": name, **data}, 0o600)


def local_model_health(paths: AtlasPaths, out: Path) -> dict:
    """Probe the endpoint of every delegation-authorized local provider."""
    targets = [(pid, prov) for pid, prov in config.providers(paths).items()
               if prov.get("locality") == "local" and prov.get("delegation_authorized") and prov.get("endpoint")]
    results = []
    locks = []
    try:
        for resource in dict.fromkeys(local_resource(p["endpoint"]) for _, p in targets):
            if resource:
                lock = coordination.acquire(resource, label="local model health", owner=str(paths.root))
                if lock is None:
                    return {"outcome": "failed", "category": "resource_busy", "error": "local model is in use"}
                locks.append(lock)
        results = [{"provider": pid, "reachable": (h := resolver.probe_provider(prov))["reachable"],
                    "http_status": h.get("http_status")} for pid, prov in targets]
    except coordination.Held as e:
        return {"outcome": "failed", "category": "resource_held", "error": str(e)}
    finally:
        for lock in locks:
            coordination.release(lock)
    bad = [r for r in results if not r["reachable"] or r["http_status"] != 200]
    verification = {"check": "health check of local provider endpoints", "probed": len(results), "unhealthy": len(bad)}
    if not results:
        return {"outcome": "failed", "error": "no local model is configured", "category": "unhealthy",
                "verification": verification, "providers": []}
    if bad:
        return {"outcome": "failed", "category": "unhealthy",
                "error": f"{len(bad)} of {len(results)} local provider endpoint(s) did not answer 200",
                "verification": verification, "providers": results}
    return {"outcome": "succeeded", "error": None, "category": None,
            "verification": verification, "providers": results}


def quota_report(paths: AtlasPaths, out: Path) -> dict:
    """Quota readings from OpenUsage, without account references."""
    now = int(time.time())
    readings, problem = OpenUsage().read(now)
    rows = [{"provider": r.provider, "pool": r.pool, "remaining": r.remaining,
             "resets_at": r.resets_at, "status": r.status} for r in readings]
    fresh = sum(1 for r in rows if r["status"] == "fresh")
    data = {"read_at": now, "problem": problem, "readings": rows}
    verification = {"check": "OpenUsage helper output", "fresh": fresh, "other": len(rows) - fresh}
    if problem or not rows:
        return {"outcome": "failed", "category": "quota_unavailable", "error": problem or "no quota reading",
                "verification": verification, **data}
    return {"outcome": "succeeded", "error": None, "category": None, "verification": verification, **data}


def atlas_audit(paths: AtlasPaths, out: Path) -> dict:
    """Collect consistency findings; any finding fails the audit."""
    findings: list[str] = []
    for a in agents.list_agents(paths):
        if a["status"] in ("modified", "unregistered"):
            findings.append(f"agent '{a['slug']}' is {a['status']}: {a['reason']}")
    for name, load in (("providers", config.providers), ("projects", config.projects), ("policy", config.policy)):
        try:
            data = load(paths)
        except config.ConfigError as e:
            findings.append(f"config/{name}.yaml does not load: {redact.redact(str(e))[:200]}")
            continue
        if name == "policy":
            findings += [f"policy setting '{k}' is looser than allowed and ignored" for k in data["ignored"]]
        elif name == "projects":
            for proj in data:
                if not resolve_user_path(proj["path"], paths.home).is_dir():
                    findings.append(f"project '{proj.get('id')}' path {proj['path']} does not exist or is not a folder")
    for base in (paths.config, paths.scheduler):
        if base.is_dir():
            for f in sorted(base.rglob("*")):
                if f.is_file() and not is_link(f) and f.stat().st_mode & 0o077:
                    findings.append(f"{f.relative_to(paths.root)} can be read by other users")
    verification = {"check": "agents, projects, config files, policy, file modes", "findings": len(findings)}
    if findings:
        return {"outcome": "failed", "category": "findings", "error": f"{len(findings)} finding(s): {findings[0]}",
                "verification": verification, "findings": findings}
    return {"outcome": "succeeded", "error": None, "category": None,
            "verification": verification, "findings": []}


def agent_performance(paths: AtlasPaths, out: Path) -> dict:
    """Outcome statistics per agent/provider/model for jobs created in the last 7 days."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=7)
    groups: dict[tuple, dict] = {}
    for j in list_jobs(paths, 2000):
        try:
            created = datetime.fromisoformat(j.get("created_at") or "")
        except ValueError:
            continue
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        if created < cutoff:
            continue
        key = (j.get("agent") or "(none)", j.get("provider"), j.get("observed_model") or j.get("requested_model"))
        g = groups.setdefault(key, {"runs": 0, "succeeded": 0, "failed": 0, "other": 0, "durations": []})
        g["runs"] += 1
        g["succeeded" if j.get("status") == "succeeded" else "failed" if j.get("status") == "failed" else "other"] += 1
        if isinstance(j.get("duration_s"), (int, float)) and not isinstance(j.get("duration_s"), bool):
            g["durations"].append(j["duration_s"])
    rows = []
    for (agent, provider, model), g in groups.items():
        rows.append({"agent": agent, "provider": provider, "model": model, "runs": g["runs"],
                     "succeeded": g["succeeded"], "failed": g["failed"], "other": g["other"],
                     "success_rate": round(g["succeeded"] / g["runs"], 3),
                     "median_duration_s": statistics.median(g["durations"]) if g["durations"] else None})
    rows.sort(key=lambda r: (-r["runs"], r["agent"], r["provider"] or "", r["model"] or ""))
    return {"outcome": "succeeded", "error": None, "category": None, "window_days": 7, "groups": rows,
            "verification": {"check": "job records created within the last 7 days",
                             "jobs": sum(r["runs"] for r in rows), "groups": len(rows)}}


COMMANDS: dict[str, Callable[[AtlasPaths, Path], dict]] = {
    "local-model-health": local_model_health,
    "quota-report": quota_report,
    "atlas-audit": atlas_audit,
    "agent-performance": agent_performance,
}


def run(paths: AtlasPaths, name: str, out: Path) -> dict:
    """Run the built-in command registered for `name` and save its report."""
    fn = COMMANDS.get(name)
    if fn is None:
        return {"outcome": "failed", "category": "invalid", "error": f"unknown built-in command '{name}'"}
    try:
        result = fn(paths, out)
    except config.ConfigError as e:
        result = {"outcome": "failed", "category": "configuration", "error": redact.redact(str(e))[:300]}
    _save(out, name, result)
    return result
