"""Authorization: effective access is the *intersection* of every layer.

effective = owner policy ceiling ∩ project authorization ∩ agent grants
            ∩ registry default ∩ caller/session ceiling   (never broadened)

Default is deny. 'ask' cannot be satisfied non-interactively, so it denies
with an actionable reason. 'read_only' only permits tools whose registry
effect is 'read'. Text from models, files or tool output is never consulted.
"""
from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass, field
from pathlib import Path

from . import config, projects, worker_policy
from .paths import AtlasPaths, canonical, is_within, program_root, resolve_user_path

@dataclass
class Decision:
    decision: str            # allow | deny | ask
    reason: str
    layers: dict = field(default_factory=dict)

    @property
    def allowed(self) -> bool:
        return self.decision == "allow"

    def as_dict(self) -> dict:
        return {"decision": self.decision, "reason": self.reason, "layers": self.layers}


def _grant_for(tool_id: str, grants: list[dict] | None) -> str:
    """Most specific matching grant wins; no match -> deny."""
    best, best_len = "deny", -1
    for g in grants or []:
        pat = g["tool"]
        if pat == tool_id or (pat.endswith(".*") and fnmatch.fnmatch(tool_id, pat)):
            spec = len(pat) - (1 if pat.endswith("*") else 0)
            if spec > best_len:
                best, best_len = g["access"], spec
    return best


# A tool that runs other tools hides them from authorization. Names that look like one are
# treated as composite unless the owner explicitly declares `composite: false`.
COMPOSITE_NAME = re.compile(r"(?i)(^|[_-])(batch|bulk|multi|macro|sequence|pipeline|script|eval|exec|execute|shell|commands|dispatch)([_-]|$)")


def is_composite(tool: str, meta: dict) -> bool:
    return bool(meta.get("composite", COMPOSITE_NAME.search(tool) is not None))


def tool_effect(paths: AtlasPaths, tool_id: str) -> tuple[str, str]:
    """Return (effect, registry default access). Unknown -> ('destructive','deny')."""
    if "." in tool_id:
        server, tool = tool_id.split(".", 1)
        srv = config.mcp_registry(paths).get(server)
        if srv and srv.get("enabled", True):
            meta = (srv.get("tools") or {}).get(tool)
            if meta:
                if is_composite(tool, meta):
                    return "destructive", "deny"
                effect, access = meta.get("effect", "destructive"), meta.get("default_access", "ask")
                if effect == "execute" and access in ("allow", "read_only"):
                    access = "ask"        # code runs outside the worker sandbox: never automatic
                return effect, access
            return "destructive", "ask"   # unknown tool on known server: treat as most dangerous
        return "destructive", "deny"
    t = config.tools_registry(paths).get(tool_id)
    if t and t.get("enabled", True):
        return t["effect"], "allow" if t["effect"] == "read" else "ask"
    return "destructive", "deny"


def authorize_tool(paths: AtlasPaths, tool_id: str, *, agent_grants: list[dict] | None,
                   session_ceiling: str = "allow", interactive: bool = False) -> Decision:
    effect, reg_default = tool_effect(paths, tool_id)
    grant = _grant_for(tool_id, agent_grants) if agent_grants is not None else reg_default
    levels = {grant, reg_default, session_ceiling}
    layers = {"agent_grant": grant if agent_grants is not None else "(no agent: registry default)",
              "registry_default": reg_default, "session_ceiling": session_ceiling, "effect": effect}
    if "deny" in levels:
        return Decision("deny", f"{tool_id}: denied (no grant, or a layer denies)", layers)
    if "read_only" in levels and effect != "read":
        return Decision("deny", f"{tool_id}: read-only access but tool effect is '{effect}'", layers)
    if "ask" in levels:
        if interactive:
            return Decision("ask", f"{tool_id}: requires owner confirmation", layers)
        return Decision("deny", f"{tool_id}: requires owner approval ('ask'); not available non-interactively", layers)
    return Decision("allow", f"{tool_id}: allowed", layers)


def authorize_workspace(paths: AtlasPaths, cwd: Path, need_write: bool) -> tuple[dict | None, str | None]:
    """Fail closed: the workspace must be inside a registered project root."""
    cwd = canonical(cwd)
    if config.is_protected(paths, cwd):
        return None, f"{cwd} is a protected path"
    best, lists = None, []
    for p in config.projects(paths):
        root = canonical(resolve_user_path(p["path"], paths.home))
        if is_within(cwd, root):
            if best is not None and is_within(root, best[1]) and is_within(best[1], root):
                return None, f"{root} is registered twice ('{best[0]['id']}' and '{p['id']}'); remove one"
            if best is None or len(root.parts) > len(best[1].parts):
                best = (p, root)
            if p.get("agents") is not None:
                lists.append(set(p["agents"]))
    if best is None:
        return None, f"{cwd} is not inside an authorized project (config/projects.yaml)"
    proj = best[0]
    if why := projects.unapproved(paths, config.projects(paths), cwd, proj):
        return None, why
    if proj["access"] == "never":
        return None, f"project '{proj['id']}' is marked never"
    if need_write and proj["access"] != "write":
        return None, f"project '{proj['id']}' is read_only; run with read-only filesystem access"
    out = {**proj, "root": str(best[1])}
    if lists:                       # like worker policies, the agent lists of all enclosing projects apply
        out["agents"] = sorted(set.intersection(*lists))
    return out, None


def nested_refusal(paths: AtlasPaths, cwd: Path, *, agent: str | None, provider: str, model: str | None, need_write: bool,
                   sandboxed: bool = False) -> str | None:
    """Why a worker that gets the folder `cwd` would break the rules of something inside it, else None.
    `sandboxed`: Atlas's own kernel rules already close the Atlas home and program to this worker."""
    cwd = canonical(cwd)
    if any(_inside(canonical(p), cwd) for p in config.protected_paths(paths)):
        return "workspace contains a protected folder; choose a narrower cwd"
    if not sandboxed:
        home, program = canonical(paths.root), program_root(paths)
        if is_within(home, cwd) or is_within(cwd, home):
            return "workspace contains the Atlas home; choose another cwd"
        if need_write and (is_within(program, cwd) or is_within(cwd, program)):
            return "workspace contains the running Atlas program; choose another cwd, or run Atlas from another copy"
    for child, _, rule, why in _nested_rules(paths, cwd, agent=agent, provider=provider, model=model):
        if rule == "closed" or need_write:
            return f"workspace contains the more restricted project '{child}' ({why}); choose a narrower cwd"
    return None


def _nested_rules(paths: AtlasPaths, cwd: Path, *, agent: str | None, provider: str, model: str | None):
    """(project, folder, 'closed' or 'read_only', reason) for every project inside `cwd` that restricts this worker more."""
    for child in config.projects(paths):
        at, why = canonical(resolve_user_path(child["path"], paths.home)), None
        if not _inside(at, cwd):
            continue
        if child["access"] == "never":
            why = "its access is never"
        elif child.get("agents") is not None and agent not in child["agents"]:
            why = "its agents list does not include this run"
        elif child.get("worker_policy"):
            pol, _ = worker_policy.validate_policy(paths, child["worker_policy"], scope="project")
            why = worker_policy.ceiling_violation(paths, {**pol, "source": f"project:{child['id']}"}, provider, model)
        if why:
            yield child["id"], at, "closed", why
        elif child["access"] == "read_only":
            yield child["id"], at, "read_only", "its access is read_only"


def worker_closed_inside(paths: AtlasPaths, cwd: Path, *, agent: str | None, provider: str, model: str | None) -> dict[str, tuple[Path, ...]]:
    """The same restrictions as `nested_refusal`, as folders for the kernel rules of a sandboxed worker. A run is refused before
    it starts, so this is a second, independent layer; commands get theirs from `closed_inside`."""
    rules = list(_nested_rules(paths, canonical(cwd), agent=agent, provider=provider, model=model))
    return {k: tuple(dict.fromkeys(at for _, at, rule, _ in rules if rule == k)) for k in ("closed", "read_only")}


def closed_inside(paths: AtlasPaths, root: Path) -> dict[str, tuple[Path, ...]]:
    """What code run for the whole project (a check, a scheduled command) must not touch inside `root`.
    closed: protected paths, the Atlas home, and nested projects with access `never` or their own worker or agent rules.
    read_only: nested projects that may only be read."""
    root = canonical(root)
    closed, read_only = [canonical(p) for p in config.protected_paths(paths)] + [canonical(paths.root)], []
    for e in config.projects(paths):
        at = canonical(resolve_user_path(e["path"], paths.home))
        if e["access"] == "never" or e.get("agents") is not None or (e.get("worker_policy") or {}).get("mode", "inherit") != "inherit":
            closed.append(at)
        elif e["access"] == "read_only":
            read_only.append(at)
    return {"closed": tuple(p for p in dict.fromkeys(closed) if _inside(p, root)),
            "read_only": tuple(p for p in dict.fromkeys(read_only) if _inside(p, root))}


def _inside(p: Path, root: Path) -> bool:
    return is_within(p, root) and not is_within(root, p)


def authorize_agent_project(slug: str | None, profile: dict | None, proj: dict) -> str | None:
    """Reason the agent may not work in this project, else None. Both sides must agree:
    the agent's declared `scope` and the project's optional `agents` allowlist."""
    if slug is None:
        return None
    scope = (profile or {}).get("scope") or {}
    if (scope.get("availability") == "project" or scope.get("projects")) and proj["id"] not in (scope.get("projects") or []):
        return f"agent '{slug}' is scoped to projects {sorted(scope.get('projects') or [])}, not '{proj['id']}'"
    if proj.get("agents") is not None and slug not in proj["agents"]:
        return f"agent '{slug}' is not in the agents allowed for project '{proj['id']}'"
    return None


def grant_signature(profile: dict) -> dict:
    """The permission-relevant part of a profile, for approval diffs."""
    perm = profile.get("permissions") or {}
    ex = profile.get("execution") or {}
    return {
        "mcp_tools": sorted((g["tool"], g["access"]) for g in perm.get("mcp_tools") or [] if g["access"] != "deny"),
        "tools": sorted((g["tool"], g["access"]) for g in perm.get("tools") or [] if g["access"] != "deny"),
        "filesystem": perm.get("filesystem", "none"),
        "network": perm.get("network", "none"),
        "external_destinations": sorted(perm.get("external_destinations") or []),
        "provider": ex.get("provider", "inherit"),
        "allowed_providers": sorted(ex.get("allowed_providers") or []),
        "sandbox_required": ex.get("sandbox_required", True),
    }


def approval_reasons(new: dict, old: dict | None) -> list[str]:
    """Which permission changes need owner approval (expansions only)."""
    old = old or grant_signature({})
    reasons = []
    for key in ("mcp_tools", "tools"):
        added = set(map(tuple, new[key])) - set(map(tuple, old[key]))
        for tool, access in sorted(added):
            reasons.append(f"grant {key[:-1].replace('_', ' ')} '{tool}' = {access}")
    # read-only access inside an invocation-authorized project is the baseline;
    # only write access is an expansion that needs the owner.
    if new["filesystem"] == "workspace_write" and old["filesystem"] != "workspace_write":
        reasons.append(f"filesystem access -> {new['filesystem']}")
    if RANK_NET[new["network"]] > RANK_NET[old["network"]]:
        reasons.append(f"network access -> {new['network']}")
    for dst in sorted(set(new["external_destinations"]) - set(old["external_destinations"])):
        reasons.append(f"external destination '{dst}'")
    if new["provider"] != "inherit" and new["provider"] != old["provider"]:
        reasons.append(f"pinned provider '{new['provider']}'")
    for p in sorted(set(new["allowed_providers"]) - set(old["allowed_providers"])):
        reasons.append(f"allowed provider '{p}'")
    if old["sandbox_required"] and not new["sandbox_required"]:
        reasons.append("sandbox no longer required")
    return reasons


RANK_FS = {"none": 0, "read_only": 1, "workspace_write": 2}
RANK_NET = {"none": 0, "local_only": 1, "declared": 2}


_FETCHERS = {"npx": ("--no-install", "--no", "--offline"), "pnpx": ("--offline",), "bunx": ("--no-install",),
             "uvx": ("--offline",), "pipx": ()}


def runtime_download(spec: dict) -> str | None:
    """The launcher that could fetch and run unreviewed code at start, if any."""
    argv = [spec.get("command") or "", *(spec.get("args") or [])]
    names = [re.sub(r"\.(cmd|exe|bat|ps1)$", "", re.split(r"[/\\]", a)[-1], flags=re.I) for a in argv]       # npx is npx.cmd on Windows
    names = [n.lower() if n.lower() in _FETCHERS or n.lower() in ("npm", "pnpm", "yarn") else n for n in names]
    for i, n in enumerate(names):
        if n in _FETCHERS and not any(x in _FETCHERS[n] for x in argv[i + 1:]):
            return n
        if n in ("npm", "pnpm", "yarn") and any(x in ("exec", "x", "dlx") for x in names[i + 1:i + 3]) \
                and not any(x in ("--no", "--offline") for x in argv[i + 1:]):
            return n
        if n == "uv" and "run" in names[i + 1:] and "--offline" not in argv[i + 1:]:
            return n
    return None
