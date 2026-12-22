"""Audited project registration and permission changes.

config/projects.yaml stays the readable source, but a change to what a project allows goes through
a staged plan the owner approves. The plan also writes (1) an audit record with who asked, the previous
and new permissions and the reason, and (2) the approved permissions. Once a baseline exists, an entry
that was widened by editing the file directly, or whose restriction was deleted, is refused at run time.
"""
from __future__ import annotations

import json
import re
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from . import changes, config, resolver, worker_policy
from .changes import Op
from .events import now_iso
from .fsutil import digest_path, read_json
from .paths import AtlasPaths, canonical, is_within, resolve_user_path

PERMISSION_KEYS = ("path", "access", "worker_policy", "agents")
ACCESS = ("never", "read_only", "write")


def _fail(message: str, code: str = "invalid", **details: Any):
    from .api import AtlasError
    raise AtlasError(message, code, **details)


def approvals_file(paths: AtlasPaths) -> Path:
    return paths.state / "project_approvals.json"


def audit_dir(paths: AtlasPaths) -> Path:
    return paths.state / "project_audit"


def permissions(entry: dict | None) -> dict | None:
    return None if entry is None else {k: entry[k] for k in PERMISSION_KEYS if entry.get(k) is not None}


# ------------------------------------------------------------------ comparing permissions

def _workers(paths: AtlasPaths, entry: dict) -> set[tuple[str, str | None]]:
    """Every registered provider/model the entry's worker policy lets through."""
    raw = entry.get("worker_policy")
    pol = {"mode": "inherit", "source": "project"} if not raw else {**worker_policy.validate_policy(paths, raw, scope="project")[0], "source": "project"}
    out = set()
    for pid, prov in config.providers(paths).items():
        allow = prov.get("model_allowlist")
        models = [m["id"] for m in prov.get("models") or [] if allow is None or m["id"] in allow]
        for mid in models + ([] if prov.get("executor") in resolver.MODEL_REQUIRED else ["inherit"]):
            if worker_policy.ceiling_violation(paths, pol, pid, mid) is None:
                out.add((pid, mid))
    return out


def expansions(paths: AtlasPaths, old: dict | None, new: dict | None) -> list[str]:
    """What `new` permits that `old` did not. An empty list means the change only narrows."""
    if new is None:       # dropping an entry hands its folder to an enclosing project, or to nobody
        return [] if old is None else [f"remove the '{old['access']}' rule for {old['path']}"]
    if old is None:
        base = {"never": []}.get(new["access"], [f"register {new['path']} with {new['access']} access"])
        return base + ([] if new["access"] == "never" or new.get("worker_policy") else ["no worker policy: any authorized provider may be used"])
    out = []
    if canonical(resolve_user_path(old["path"], paths.home)) != canonical(resolve_user_path(new["path"], paths.home)):
        out.append(f"path {old['path']} -> {new['path']}")
    if ACCESS.index(new["access"]) > ACCESS.index(old["access"]):
        out.append(f"access {old['access']} -> {new['access']}")
    if extra := _workers(paths, new) - _workers(paths, old):
        out.append("workers added: " + ", ".join(sorted({p for p, _ in extra})))
    order = worker_policy.FALLBACKS
    o, n = ((e.get("worker_policy") or {}).get("on_unavailable", "refuse") for e in (old, new))
    if order.index(n) > order.index(o):
        out.append(f"on_unavailable {o} -> {n}")
    if old.get("agents") is not None and (new.get("agents") is None or set(new["agents"]) - set(old["agents"])):
        out.append("more agents allowed")
    return out


def unapproved(paths: AtlasPaths, entries: list[dict], target: Path, matched: dict) -> str | None:
    """Why the current file permits more at `target` than the owner approved, else None."""
    rec = read_json(approvals_file(paths))
    if rec is None:
        return None                            # no baseline yet: the file itself is the authority
    approved = rec.get("projects") or {}
    def touches(path: str) -> bool:            # rules around the folder, and rules for something inside it
        root = canonical(resolve_user_path(path, paths.home))
        return is_within(target, root) or is_within(root, target)
    # a rule that was never approved, around or inside the folder, can only narrow it, so only approved ones are compared
    for e in [matched, *(e for e in entries if e["id"] != matched["id"] and e["id"] in approved and touches(e["path"]))]:
        if why := expansions(paths, approved.get(e["id"]), permissions(e)):
            return f"project '{e['id']}' was changed outside the approval process ({'; '.join(why)}); use `{paths.command('projects set')}`"
    here = {e["id"]: e for e in entries}
    for pid, old in approved.items():
        if touches(old["path"]) and (pid not in here or not touches(here[pid]["path"])):
            return f"the approved rule '{pid}' ({old['access']}) for this folder was removed or moved outside the approval process"
    return None


# ------------------------------------------------------------------ editing the file, keeping comments

def _last_line(node: yaml.Node) -> int:
    if isinstance(node, yaml.ScalarNode):
        return node.end_mark.line if node.end_mark.column or node.end_mark.line == node.start_mark.line else node.end_mark.line - 1
    kids = [n for pair in node.value for n in pair] if isinstance(node, yaml.MappingNode) else list(node.value)
    return max([_last_line(k) for k in kids] + ([node.end_mark.line] if node.flow_style else []) or [node.start_mark.line])


def render(text: str, pid: str, entry: dict | None) -> str:
    """Replace, append or remove one project entry; every other line stays as it was."""
    lines = text.splitlines()
    root = yaml.compose(text)
    seq = next(v for k, v in root.value if k.value == "projects")
    if seq.value and seq.flow_style:
        _fail("projects.yaml lists its projects in [ ] on one line; write one `- id:` block per project first", "edit_failed")
    pad = " " * (seq.start_mark.column if seq.value else 2)          # keep the indentation the file already uses
    block = [] if entry is None else [pad + ln for ln in yaml.safe_dump([entry], sort_keys=False, allow_unicode=True).splitlines()]
    for item in seq.value:
        if any(k.value == "id" and v.value == pid for k, v in item.value):
            lines[item.start_mark.line:_last_line(item) + 1] = block
            break
    else:
        if not seq.value:
            i = seq.start_mark.line
            lines[i] = re.sub(r"projects:.*", "projects:", lines[i])
            lines[i + 1:i + 1] = block
        else:
            i = _last_line(seq.value[-1]) + 1
            lines[i:i] = block
    if entry is None and len(seq.value) == 1:
        lines = [re.sub(r"^projects:\s*$", "projects: []", ln) for ln in lines]
    return "\n".join(lines) + "\n"


# ------------------------------------------------------------------ operations

def _entry(paths: AtlasPaths, pid: str) -> dict | None:
    return next((p for p in config.projects(paths) if p["id"] == pid), None)


def _stage(paths: AtlasPaths, pid: str, new: dict | None, *, reason: str, requested_by: str) -> dict:
    worker_policy.check_not_worker()
    if not isinstance(reason, str) or len(reason.strip()) < 5:
        _fail("give a reason of at least 5 characters for every project permission change", "reason_required")
    f = paths.config / "projects.yaml"
    old = _entry(paths, pid)
    if old == new:
        _fail("nothing would change", "no_change")
    base = digest_path(f)
    text = f.read_text() if f.exists() else "schema_version: 1\nprojects: []\n"
    out = render(text, pid, new)
    want = [e for e in config.projects(paths) if e["id"] != pid] + ([new] if new else [])
    got = yaml.safe_load(out)
    if sorted(got["projects"] or [], key=lambda e: e["id"]) != sorted(want, key=lambda e: e["id"]):
        _fail("could not edit projects.yaml without affecting other entries; nothing was staged", "edit_failed")
    if errs := config.schema_errors(paths, "projects", got):
        _fail("invalid project entry: " + "; ".join(errs[:3]))
    if new:
        root = canonical(resolve_user_path(new["path"], paths.home))
        if config.is_protected(paths, root) and new["access"] != "never":
            _fail(f"{root} is a protected path", "forbidden")
        if not root.is_dir():
            _fail(f"{root} is not a folder")
        if new.get("worker_policy"):
            worker_policy.validate_policy(paths, new["worker_policy"], scope="project")
    grows = expansions(paths, permissions(old), permissions(new))
    if new and grows:                          # an inner rule replaces the outer access: say so before it is approved
        for e in config.projects(paths):
            outer = canonical(resolve_user_path(e["path"], paths.home))
            if e["id"] == pid:
                continue
            if is_within(root, outer) and is_within(outer, root):
                _fail(f"{root} is already registered as '{e['id']}'")
            if is_within(root, outer) and ACCESS.index(new["access"]) > ACCESS.index(e["access"]):
                grows.append(f"{new['access']} access inside '{e['id']}', which is {e['access']}")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    audit = {"schema_version": 1, "project": pid, "requested_by": requested_by, "requested_at": now_iso(), "reason": reason.strip(),
             "previous": permissions(old), "new": permissions(new), "expands": grows}
    ap = approvals_file(paths)
    known = (read_json(ap) or {}).get("projects")
    if known is None and not config.projects(paths) and not ap.exists():
        known = {}                             # the first project ever: from here on, only approved access counts
    ops = [Op("write", str(f), base=base, data=out.encode(), note="project registration"),
           Op("write", str(audit_dir(paths) / f"{stamp}-{pid}-{secrets.token_hex(3)}.json"), base=None, mode=0o600,
              data=(json.dumps(audit, indent=2, sort_keys=True) + "\n").encode(), note="audit record")]
    if known is not None:
        known = {k: v for k, v in known.items() if k != pid} | ({pid: permissions(new)} if new else {})
        ops.append(Op("write", str(ap), base=digest_path(ap), mode=0o600, note="approved permissions",
                      data=(json.dumps({"schema_version": 1, "projects": known}, indent=2, sort_keys=True) + "\n").encode()))
    return changes.stage(paths, "project.permissions", f"{'Remove' if new is None else 'Change' if old else 'Register'} project '{pid}'", ops,
                         approval_reasons=[f"EXPANDS '{pid}': {g}" for g in grows] or [f"narrows project '{pid}'"],
                         meta={"project": pid, "reason": reason.strip(), "requested_by": requested_by}, risk="high" if grows else "low")


def stage_set(paths: AtlasPaths, pid: str, *, path: str | None = None, access: str | None = None, worker: dict | None = None,
              agents: list[str] | None = None, reason: str, requested_by: str) -> dict:
    """Register a project or change the named permissions of one; everything not named stays."""
    if access is not None and access not in ACCESS:
        _fail(f"access must be one of {ACCESS}")
    if path is not None and not config.project_path_ok(path):
        _fail(f"the project path must be absolute or begin with ~/, not {path!r}")
    new = dict(_entry(paths, pid) or {"id": pid})
    for k, v in (("path", path), ("access", access), ("worker_policy", worker), ("agents", agents)):
        if v is not None:
            new[k] = v
    if "path" not in new or "access" not in new:
        _fail("a new project needs both a path and an access level")
    return _stage(paths, pid, new, reason=reason, requested_by=requested_by)


def stage_remove(paths: AtlasPaths, pid: str, *, reason: str, requested_by: str) -> dict:
    if _entry(paths, pid) is None:
        _fail(f"no project '{pid}'", "not_found")
    return _stage(paths, pid, None, reason=reason, requested_by=requested_by)


def stage_baseline(paths: AtlasPaths) -> dict:
    """Record the current file as approved. From then on, direct edits that widen access are refused."""
    worker_policy.check_not_worker()
    cur = {e["id"]: permissions(e) for e in config.projects(paths)}
    f = approvals_file(paths)
    return changes.stage(paths, "project.baseline", "Approve the current project permissions as the baseline",
                         [Op("write", str(f), base=digest_path(f), mode=0o600,
                             data=(json.dumps({"schema_version": 1, "projects": cur}, indent=2, sort_keys=True) + "\n").encode())],
                         approval_reasons=[f"approve '{k}': {v['access']}, workers "
                                           + ((v.get("worker_policy") or {}).get("mode") or "ANY authorized provider") for k, v in cur.items()]
                         or ["approve an empty project list"], risk="high")


def history(paths: AtlasPaths, pid: str | None = None) -> list[dict]:
    """Audit records joined with the decision on the plan that carried them."""
    plans = {}
    for d in paths.changes.iterdir() if paths.changes.is_dir() else []:
        plan = read_json(d / "plan.json") or {}
        if plan.get("kind") == "project.permissions":
            for op in plan["ops"]:
                if Path(op["path"]).parent == audit_dir(paths):
                    payload = read_json(d / op["payload"]) or {}
                    plans[op["path"]] = {**payload, "change_id": plan["id"], "decision": plan["status"],
                                         "approved_via": plan.get("applied_via"), "approved_at": plan.get("applied_at")}
    for f in audit_dir(paths).glob("*.json"):        # applied records outlive their plans
        plans.setdefault(str(f), {**(read_json(f) or {}), "decision": "applied"})
    rows = [r for r in plans.values() if pid is None or r.get("project") == pid]
    return sorted(rows, key=lambda r: r.get("requested_at") or "", reverse=True)


def list_projects(paths: AtlasPaths) -> dict:
    entries = config.projects(paths)
    rec = read_json(approvals_file(paths))
    rows = []
    for e in entries:
        state = "no baseline"
        if rec is not None:
            state = "unapproved change: refused" if unapproved(paths, entries, canonical(resolve_user_path(e["path"], paths.home)), e) else "approved"
        wp = e.get("worker_policy") or {}
        rows.append({**e, "workers": wp.get("mode", "any authorized provider") + (f" {wp['provider']}/{wp.get('model')}" if wp.get("provider") else ""),
                     "approval": state})
    return {"baseline": rec is not None, "projects": rows}
