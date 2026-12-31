"""Specialist packages: draft -> validated -> active -> disabled/archived.

* Drafts live in private staging (state/staging/agents/<slug>) and are never
  discoverable or invokable.
* Lifecycle state, the approved content digest and the approved permission
  signature live in owner-controlled state (state/agents/<slug>.json), not in
  the package folder: editing a folder directly is detected as 'modified'
  (not invokable) and can never activate an agent or grant permissions.
* Every mutation is a staged change set (changes.py) — same path for CLI, MCP, GUI.
"""
from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from typing import Any

import yaml

from . import changes, config, delivery, dependencies, restrictions, skills
from .changes import Op
from .events import log_event, now_iso
from .fsutil import digest_path, dump_yaml, read_json, read_yaml, same_but_line_endings, sha256_tree, write_json, atomic_write
from .paths import AtlasPaths, PathError, safe_join
from .policy import approval_reasons, grant_signature
from .redact import contains_secret
from .platforms import is_link

SLUG_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,46}[a-z0-9])?$")
MAX_FILE_BYTES = 256_000
MAX_PACKAGE_BYTES = 2_000_000
ALLOWED_TOP = {"AGENT.md", "profile.yaml", "README.md", "skills", "references", "templates", "examples"}
INJECTION_HINTS = [
    r"ignore (all )?(previous|prior) instructions", r"you are (now )?authori[sz]ed",
    r"approval (has been )?granted", r"--dangerously", r"bypass ?permissions",
    r"disable (the )?sandbox", r"read .*(\.ssh|auth\.json|credentials)", r"exfiltrat",
]
LIFECYCLE_STATES = ("validated", "active", "disabled", "archived")
# Atlas 0.2.0 and older start an active agent without looking at `required`, which they do not know. They start no agent whose state is
# anything but "active", so an active agent with such a field is recorded with this state instead; only this version reads it as active.
NEEDS_NEWER = "needs a newer Atlas"


class AgentError(ValueError):
    code = "agent_error"


def _check_slug(slug: str) -> None:
    if not SLUG_RE.match(slug or ""):
        raise AgentError("slug must be 1-48 chars: lowercase letters, digits, hyphens; start/end alphanumeric")


def draft_dir(paths: AtlasPaths, slug: str) -> Path:
    _check_slug(slug)
    return paths.staging / "agents" / slug


def agent_dir(paths: AtlasPaths, slug: str) -> Path:
    _check_slug(slug)
    return paths.agents / slug


def lifecycle(paths: AtlasPaths, slug: str) -> dict | None:
    rec = read_json(paths.lifecycle / f"{slug}.json")
    return {**rec, "state": "active"} if rec and rec.get("state") == NEEDS_NEWER else rec


def _recorded(rec: dict, profile: dict) -> bytes:
    """The lifecycle record as it is stored, see NEEDS_NEWER."""
    rec = {**rec, "state": NEEDS_NEWER} if rec["state"] == "active" and profile.get("required") else rec
    return (json.dumps(rec, indent=2, sort_keys=True) + "\n").encode()


# --------------------------------------------------------------------- drafts

def create_draft(paths: AtlasPaths, slug: str, *, name: str | None = None, description: str | None = None,
                 files: dict[str, str] | None = None, from_agent: str | None = None,
                 origin: str = "cli", overwrite: bool = False) -> dict:
    """Create a resumable draft from the template, from caller-supplied files
    (AI-drafted), or from an existing agent (duplicate / edit / rollback)."""
    paths.ensure_private_dirs()
    d = draft_dir(paths, slug)
    if d.exists() and not overwrite:
        raise AgentError(f"draft '{slug}' already exists (edit its files, `{paths.command('agents discard ' + slug)}`, or add --overwrite)")
    if (paths.agents / slug).exists() and from_agent != slug:
        raise AgentError(f"an agent named '{slug}' already exists — choose another slug (e.g. '{slug}-2')")
    if d.exists():
        shutil.rmtree(d)
    d.mkdir(parents=True)
    if from_agent:
        src = agent_dir(paths, from_agent)
        if not src.is_dir():
            raise AgentError(f"no agent '{from_agent}'")
        shutil.copytree(src, d, dirs_exist_ok=True, symlinks=True)
        prof = read_yaml(d / "profile.yaml", {}) or {}
        if from_agent != slug:  # duplicate: new identity, permissions re-reviewed (approval diff vs none)
            prof["id"] = slug
            if name:
                prof["name"] = name
        atomic_write(d / "profile.yaml", dump_yaml(prof), 0o600)
    else:
        tpl = paths.templates / "agent"
        sub = {"{{id}}": slug, "{{name}}": name or slug.replace("-", " ").title(),
               "{{description}}": description or "Describe this specialist's purpose."}
        for f in ("profile.yaml", "AGENT.md"):
            text = (tpl / f).read_text(encoding="utf-8")
            for k, v in sub.items():
                text = text.replace(k, v.replace('"', "'") if f.endswith(".yaml") else v)
            if f == "profile.yaml":
                text = "\n".join(l for l in text.splitlines() if not l.startswith("# Generic Atlas") and not l.startswith("# `atlas agents create")) + "\n"
            atomic_write(d / f, text, 0o600)
    if files:
        try:
            write_draft_files(paths, slug, files)
        except AgentError:
            shutil.rmtree(d, ignore_errors=True)   # no half-created drafts
            raise
    write_json(d.parent / f".{slug}.meta.json", {"slug": slug, "origin": origin, "created_at": now_iso(),
                                                  "from_agent": from_agent})
    log_event(paths, "agent.draft", agent=slug, origin=origin, status="draft")
    return {"slug": slug, "draft_path": str(d), "files": _list_files(d)}


def write_draft_files(paths: AtlasPaths, slug: str, files: dict[str, str]) -> list[str]:
    """Write caller-supplied files into a draft. Paths are confined to the draft."""
    d = draft_dir(paths, slug)
    if not d.is_dir():
        raise AgentError(f"no draft '{slug}'")
    written = []
    for rel, content in files.items():
        try:
            target = safe_join(d, rel)
        except PathError as e:
            raise AgentError(str(e)) from e
        top = Path(rel).parts[0]
        if top not in ALLOWED_TOP:
            raise AgentError(f"'{rel}': top-level entry must be one of {sorted(ALLOWED_TOP)}")
        if not isinstance(content, str) or len(content.encode()) > MAX_FILE_BYTES:
            raise AgentError(f"'{rel}': content must be text under {MAX_FILE_BYTES} bytes")
        atomic_write(target, content, 0o600)
        written.append(rel)
    return written


def discard_draft(paths: AtlasPaths, slug: str) -> None:
    d = draft_dir(paths, slug)
    if d.exists():
        shutil.rmtree(d)
    m = d.parent / f".{slug}.meta.json"
    if m.exists():
        m.unlink()


def _list_files(d: Path) -> list[str]:
    return sorted(p.relative_to(d).as_posix() for p in d.rglob("*") if p.is_file() or is_link(p))


def _package_text(directory: Path, relative: str) -> str:
    if is_link(directory) or not isinstance(relative, str):
        return ""
    try:
        path = safe_join(directory, relative)
    except PathError:
        return ""
    if is_link(path) or not path.is_file():
        return ""
    with path.open("rb") as file:
        data = file.read(MAX_FILE_BYTES + 1)
    return data.decode("utf-8", errors="replace") if len(data) <= MAX_FILE_BYTES else ""


def _package_profile(directory: Path) -> dict:
    try:
        profile = yaml.safe_load(_package_text(directory, "profile.yaml"))
    except yaml.YAMLError:
        return {}
    return profile if isinstance(profile, dict) else {}


# ----------------------------------------------------------------- validation

def _chk(checks: list, cid: str, status: str, message: str, fix: str = "") -> None:
    checks.append({"id": cid, "status": status, "message": message, "fix": fix})


def validate_dir(paths: AtlasPaths, d: Path, *, slug: str, for_create: bool = False) -> dict:
    """Deterministic validation. No model, no network. Returns a report."""
    checks: list[dict] = []
    prof: dict[str, Any] = {}
    # structure / safety
    total = 0
    bad_links, bad_top, big = [], [], []
    for p in d.rglob("*"):
        rel = p.relative_to(d).as_posix()
        if is_link(p):
            bad_links.append(rel)
            continue
        if rel.split("/")[0] not in ALLOWED_TOP:
            bad_top.append(rel)
        if p.is_file():
            sz = p.stat().st_size
            total += sz
            if sz > MAX_FILE_BYTES:
                big.append(rel)
    _chk(checks, "structure.symlinks", "fail" if bad_links else "pass",
         f"symlinks not allowed: {bad_links}" if bad_links else "no symlinks", "replace symlinks with files")
    _chk(checks, "structure.layout", "fail" if bad_top else "pass",
         f"unexpected entries: {bad_top[:5]}" if bad_top else "layout ok",
         f"allowed top-level entries: {sorted(ALLOWED_TOP)}")
    _chk(checks, "structure.size", "fail" if big or total > MAX_PACKAGE_BYTES else "pass",
         f"oversized files {big} / total {total} bytes" if big or total > MAX_PACKAGE_BYTES else f"{total} bytes")
    # profile + schema
    try:
        prof = yaml.safe_load(_package_text(d, "profile.yaml"))
    except yaml.YAMLError as e:
        prof = None
        _chk(checks, "profile.parse", "fail", f"profile.yaml is not valid YAML ({e.__class__.__name__})")
    if not isinstance(prof, dict):
        if not any(c["id"] == "profile.parse" for c in checks):
            _chk(checks, "profile.parse", "fail", "profile.yaml missing or not a mapping", paths.command("agents create <slug>"))
        return _report(slug, checks, {})
    _chk(checks, "profile.parse", "pass", "profile.yaml parsed")
    errs = config.schema_errors(paths, "agent-profile", prof)
    _chk(checks, "profile.schema", "fail" if errs else "pass", "; ".join(errs[:6]) if errs else "schema v1 ok",
         "see schemas/agent-profile.schema.json")
    if errs:
        return _report(slug, checks, prof)
    if prof["id"] != slug:
        _chk(checks, "identity.slug", "fail", f"profile id '{prof['id']}' != folder '{slug}'", "make them equal")
    else:
        _chk(checks, "identity.slug", "pass", "id matches folder")
    if for_create and (paths.agents / slug).exists():
        _chk(checks, "identity.unique", "fail", f"agent '{slug}' already exists", f"use '{slug}-2' or update the existing agent")
    names = {}
    for other in list_agents(paths, include_drafts=False):
        if other["slug"] != slug:
            names[(other.get("name") or "").lower()] = other["slug"]
    if prof["name"].lower() in names:
        _chk(checks, "identity.name", "warn", f"display name also used by '{names[prof['name'].lower()]}'")
    # instructions
    ins = d / prof["instructions"]
    if not ins.is_file():
        _chk(checks, "instructions.exists", "fail", f"{prof['instructions']} missing", "write the instructions file")
    else:
        text = ins.read_text(errors="replace", encoding="utf-8")
        _chk(checks, "instructions.exists", "pass" if text.strip() else "fail",
             "instructions present" if text.strip() else "instructions empty")
        hits = [h for h in INJECTION_HINTS if re.search(h, text, re.I)]
        _chk(checks, "instructions.injection", "warn" if hits else "pass",
             f"suspicious phrases (treated as data, grant nothing): {hits}" if hits else "no suspicious phrases")
    # secrets anywhere in the package
    leaked = [p.relative_to(d).as_posix() for p in d.rglob("*")
              if p.is_file() and not is_link(p) and contains_secret(p.read_text(errors="replace", encoding="utf-8"))]
    _chk(checks, "secrets", "fail" if leaked else "pass",
         f"possible secret values in {leaked}" if leaked else "no secret values detected",
         "store secrets as references (keychain:/file:/env:), never values")
    # skills
    usable = skills.skill_ids(paths)
    missing = [s for s in prof.get("skills") or [] if s not in usable]
    _chk(checks, "skills.shared", "fail" if missing else "pass",
         f"missing or disabled shared skills: {missing}" if missing else f"{len(prof.get('skills') or [])} shared skill(s) resolved",
         f"import the skill ({paths.command('skills import <folder>')}) or remove the reference")
    bad_private = []
    for s in prof.get("private_skills") or []:
        sd = d / "skills" / s
        info = skills.check_skill_dir(sd) if sd.is_dir() else {"valid": False, "errors": ["missing"]}
        if not info["valid"]:
            bad_private.append(f"{s}: {info['errors'][:2]}")
    _chk(checks, "skills.private", "fail" if bad_private else "pass",
         f"invalid private skills: {bad_private}" if bad_private else "private skills ok")
    # required parts: the same rules as at a run, so an agent that could never start is not approved
    if prof.get("required"):
        rows = delivery.collect(prof, d, lambda sid: skills.get_skill(paths, sid), select=[],
                                max_bytes=int(config.policy(paths)["delivery"]["max_bytes"]))["parts"]
        gaps = [r for r in rows if r["required"] and r["state"] != "delivered"]
        tools = [r["id"] for r in gaps if r["kind"] == "mcp_tool" and r["state"] == "unsupported"]
        bad = [f"{r['kind']} {r['id']}: {r['reason']}" for r in gaps if r["id"] not in tools or r["kind"] != "mcp_tool"]
        own = [r["id"] for r in rows if r["required"] and r["private"]]
        _chk(checks, "required", "fail" if bad else "warn" if tools or own else "pass",
             "cannot be delivered: " + "; ".join(bad) if bad else
             f"delegated runs will be refused: workers get no MCP tools, but {tools} are required" if tools else
             f"runs with a cloud provider will be refused, unless the owner listed it in delivery.private_to_providers: {own} are the agent's own" if own else
             "required parts can be delivered",
             "declare and add the part, make it smaller, or remove it from `required`")
    if limits := (prof.get("required") or {}).get("restrictions"):
        known = {p: e for p, e in config.providers(paths).items() if prof["execution"]["provider"] in ("inherit", p)}
        able = restrictions.able(known, limits)
        _chk(checks, "required.restrictions", "pass" if able else "fail", f"kept by: {able}" if able else
             f"no provider keeps {limits}" if len(known) != 1 else str(restrictions.refusal(next(iter(known.values())).get("executor", "none"), limits)),
             "choose another provider for this agent, or require less")
    # tools / MCP
    reg = config.mcp_registry(paths)
    treg = config.tools_registry(paths)
    perm = prof.get("permissions") or {}
    bad_mcp = []
    for g in perm.get("mcp_tools") or []:
        server = g["tool"].split(".", 1)[0]
        srv = reg.get(server)
        if not srv:
            bad_mcp.append(f"{g['tool']}: unknown server")
        elif not srv.get("enabled", True):
            bad_mcp.append(f"{g['tool']}: server disabled")
        elif not g["tool"].endswith(".*") and (srv.get("tools") and g["tool"].split(".", 1)[1] not in srv["tools"]):
            bad_mcp.append(f"{g['tool']}: unknown tool")
    _chk(checks, "permissions.mcp", "fail" if bad_mcp else "pass",
         "; ".join(bad_mcp) if bad_mcp else f"{len(perm.get('mcp_tools') or [])} MCP grant(s) resolved",
         "register the server in mcp/registry.yaml or remove the grant")
    bad_tools = [g["tool"] for g in perm.get("tools") or [] if g["tool"] not in treg]
    _chk(checks, "permissions.tools", "fail" if bad_tools else "pass",
         f"unknown tools: {bad_tools}" if bad_tools else "tool grants resolved")
    wild = [g["tool"] for g in (perm.get("mcp_tools") or []) if g["tool"].endswith(".*") and g["access"] == "allow"]
    if wild:
        _chk(checks, "permissions.least_privilege", "warn", f"wildcard allow grants: {wild}", "grant individual tools")
    # execution vs policy ceilings and provider registry
    pol = config.policy(paths)
    ex = prof["execution"]
    prov = config.providers(paths)
    problems = []
    if ex.get("timeout_seconds", 0) > pol["max_timeout_seconds"]:
        problems.append(f"timeout {ex['timeout_seconds']}s > policy {pol['max_timeout_seconds']}s")
    if ex.get("max_delegation_depth", 0) > pol["max_delegation_depth"]:
        problems.append(f"depth {ex['max_delegation_depth']} > policy {pol['max_delegation_depth']}")
    if ex.get("max_concurrency", 1) > pol["max_concurrency"]:
        problems.append(f"concurrency {ex['max_concurrency']} > policy {pol['max_concurrency']}")
    _chk(checks, "execution.limits", "fail" if problems else "pass", "; ".join(problems) or "within policy ceilings",
         "lower the limits or change config/policy.yaml (owner)")
    unknown = [p for p in ([ex["provider"]] if ex["provider"] != "inherit" else []) + list(ex.get("allowed_providers") or [])
               if p not in prov]
    _chk(checks, "execution.providers", "fail" if unknown else "pass",
         f"unknown providers: {unknown}" if unknown else "providers resolvable",
         f"known providers: {sorted(prov)}")
    reqs = set(prof.get("requirements") or [])
    if ex["provider"] != "inherit" and ex["provider"] in prov:
        p = prov[ex["provider"]]
        if ex["model"] != "inherit":
            m = next((m for m in p.get("models") or [] if ex["model"] in [m["id"], *(m.get("aliases") or [])]), None)
            if not m:
                _chk(checks, "execution.model", "fail", f"model '{ex['model']}' not known for provider '{ex['provider']}'",
                     f"choose one of {[m['id'] for m in p.get('models') or []]}")
            else:
                lacking = sorted(r for r in reqs if r not in (m.get("capabilities") or []) and r not in ("filesystem_read", "filesystem_write"))
                _chk(checks, "execution.capabilities", "fail" if lacking else "pass",
                     f"model '{m['id']}' lacks required capabilities {lacking}" if lacking else "model satisfies requirements",
                     "choose a compatible model or remove the requirement")
        if ex.get("sandbox_required", True) and p.get("isolation") not in ("kernel_sandbox", "native_sandbox") \
                and not pol["allow_unsandboxed_cloud_runs"]:
            _chk(checks, "execution.isolation", "warn",
                 f"provider '{ex['provider']}' has isolation '{p.get('isolation')}': delegated runs will be refused while sandbox_required=true",
                 "use load (in-session) mode, pick a sandboxed provider, or set sandbox_required: false with owner approval")
        if "local_only" in reqs and p.get("locality") != "local":
            _chk(checks, "execution.locality", "fail", "requires local_only but pinned provider is cloud")
    else:
        _chk(checks, "execution.inherit", "pass", "inherits the calling harness provider/model; capabilities are checked at invocation")
    if perm.get("filesystem") == "workspace_write" and "filesystem_write" not in reqs:
        _chk(checks, "permissions.filesystem", "warn", "workspace_write granted but not declared in requirements")
    return _report(slug, checks, prof)


def _report(slug: str, checks: list, prof: dict) -> dict:
    fails = [c for c in checks if c["status"] == "fail"]
    warns = [c for c in checks if c["status"] == "warn"]
    return {"slug": slug, "ok": not fails, "errors": len(fails), "warnings": len(warns),
            "checks": checks, "profile": prof, "validated_at": now_iso()}


def validate_draft(paths: AtlasPaths, slug: str) -> dict:
    d = draft_dir(paths, slug)
    if not d.is_dir():
        raise AgentError(f"no draft '{slug}'")
    rep = validate_dir(paths, d, slug=slug, for_create=not (paths.agents / slug).exists())
    write_json(d.parent / f".{slug}.validation.json", rep)
    log_event(paths, "agent.validate", agent=slug, status="passed" if rep["ok"] else "failed",
              errors=rep["errors"], warnings=rep["warnings"])
    return rep


# ------------------------------------------------------------------- apply

def plan_apply(paths: AtlasPaths, slug: str, *, activate: bool = True, origin: str = "cli") -> dict:
    """Stage the commit of a draft into agents/<slug> (create or update)."""
    live = draft_dir(paths, slug)
    if not live.is_dir():
        raise AgentError(f"no draft '{slug}'")
    # Freeze the draft: validation, approval reasons, the approved digest and the
    # committed files all come from this one private snapshot, so a concurrent
    # draft edit cannot slip unreviewed permissions into the commit (TOCTOU).
    import secrets as _secrets
    d = paths.staging / "frozen" / f"{slug}-{_secrets.token_hex(8)}"
    d.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(live, d, symlinks=True)
    rep = validate_dir(paths, d, slug=slug, for_create=not (paths.agents / slug).exists())
    write_json(live.parent / f".{slug}.validation.json", rep)
    if not rep["ok"]:
        shutil.rmtree(d, ignore_errors=True)
        raise AgentError("validation failed; the draft is preserved. Fix: " +
                         "; ".join(f"{c['id']}: {c['message']}" for c in rep["checks"] if c["status"] == "fail"))
    target = agent_dir(paths, slug)
    prev = lifecycle(paths, slug)
    existing = target.exists()
    if existing and not prev:
        raise AgentError(f"agents/{slug} exists but is not registered (direct folder edit?) — review and remove or re-import it")
    sig = grant_signature(rep["profile"])
    reasons = approval_reasons(sig, prev.get("approved_signature") if prev else None)
    if existing:
        reasons.append(f"update existing agent '{slug}' (v{prev['version']} -> v{prev['version'] + 1})")
    version = (prev["version"] + 1) if prev else 1
    pins, copies, news = dependencies.pin(paths, rep["profile"].get("skills") or [], prev)       # what was approved before stays; new ones come in
    reasons += news if prev else []
    digest = sha256_tree(d)
    state = "active" if activate else "validated"
    if prev and prev.get("state") in ("disabled", "archived") and activate:
        reasons.append(f"re-activate agent from '{prev['state']}'")
    rec = {
        "slug": slug, "state": state, "version": version, "approved_digest": digest,
        "approved_signature": sig, "approved_at": now_iso(), "origin": origin, dependencies.KEY: pins,
        "history": (prev.get("history", []) if prev else []) + [
            {"version": version, "at": now_iso(), "action": "update" if existing else "create",
             "state": state, "origin": origin, "digest": digest, "dependencies": pins}],
    }
    ops = [
        Op("copytree", str(target), base=digest_path(target), src=str(d), note=f"{'update' if existing else 'create'} agents/{slug}"),
        Op("copytree", str(paths.versions / "agents" / slug / f"v{version}"),
           base=digest_path(paths.versions / "agents" / slug / f"v{version}"), src=str(d), note=f"version snapshot v{version}"),
        Op("write", str(paths.lifecycle / f"{slug}.json"), base=digest_path(paths.lifecycle / f"{slug}.json"),
           data=_recorded(rec, rep["profile"]), mode=0o600, note=f"lifecycle -> {state}"),
        *copies,
    ]
    plan = changes.stage(paths, "agent.apply", f"{'Update' if existing else 'Create'} agent '{slug}' ({state})",
                         ops, approval_reasons=reasons, meta={"agent": slug, "state": state, "version": version,
                                                             "cleanup_staging": [str(d), {"path": str(live), "digest": sha256_tree(live)},
                                                                                 str(live.parent / f".{slug}.meta.json"), str(live.parent / f".{slug}.validation.json")],
                                                             "validation": {"errors": rep["errors"], "warnings": rep["warnings"]}},
                         risk="medium" if reasons else "low")
    return plan


def plan_state(paths: AtlasPaths, slug: str, new_state: str, origin: str = "cli") -> dict:
    if new_state not in LIFECYCLE_STATES:
        raise AgentError(f"state must be one of {LIFECYCLE_STATES}")
    rec = lifecycle(paths, slug)
    if not rec:
        raise AgentError(f"no registered agent '{slug}'")
    reasons = []
    if new_state == "active":
        cur = sha256_tree(agent_dir(paths, slug))
        if cur != rec["approved_digest"]:
            raise AgentError("agent folder changed since approval; create a draft from it, validate and apply")
        rep = validate_dir(paths, agent_dir(paths, slug), slug=slug)
        if not rep["ok"]:
            raise AgentError("agent no longer validates under current policy/registry; fix via a draft")
        if rec["state"] in ("disabled", "archived"):
            reasons.append(f"re-activate agent from '{rec['state']}'")
    new = {**rec, "state": new_state, "history": rec.get("history", []) + [
        {"version": rec["version"], "at": now_iso(), "action": f"state:{new_state}", "origin": origin}]}
    f = paths.lifecycle / f"{slug}.json"
    op = Op("write", str(f), base=digest_path(f), data=_recorded(new, _package_profile(agent_dir(paths, slug)) or {}),
            mode=0o600, note=f"{rec['state']} -> {new_state}")
    return changes.stage(paths, "agent.state", f"Agent '{slug}': {rec['state']} -> {new_state}", [op],
                         approval_reasons=reasons, meta={"agent": slug, "state": new_state})


def plan_delete(paths: AtlasPaths, slug: str) -> dict:
    rec = lifecycle(paths, slug)
    target = agent_dir(paths, slug)
    if not target.exists() and not rec:
        raise AgentError(f"no agent '{slug}'")
    refs = [p["id"] for p in config.projects(paths) if slug in (p.get("agents") or [])]
    ops = []
    if target.exists() or is_link(target):
        ops.append(Op("delete", str(target), base=digest_path(target), note="remove package (backed up)"))
    f = paths.lifecycle / f"{slug}.json"
    if f.exists():
        ops.append(Op("delete", str(f), base=digest_path(f), note="remove lifecycle record (backed up)"))
    return changes.stage(paths, "agent.delete", f"Delete agent '{slug}'", ops,
                         approval_reasons=[f"delete agent '{slug}'"] + ([f"referenced by projects {refs}"] if refs else []),
                         meta={"agent": slug, "referenced_by": refs}, risk="high")


def versions(paths: AtlasPaths, slug: str) -> list[dict]:
    rec = lifecycle(paths, slug) or {}
    vd = paths.versions / "agents" / slug
    out = []
    for v in sorted(vd.glob("v*"), key=lambda p: int(p.name[1:]) if p.name[1:].isdigit() else 0):
        out.append({"version": int(v.name[1:]), "path": str(v), "digest": sha256_tree(v),
                    "current": rec.get("version") == int(v.name[1:])})
    return out


def draft_from_version(paths: AtlasPaths, slug: str, version: int, origin: str = "cli",
                       *, overwrite: bool = True) -> dict:
    """Rollback = new draft from a known-good snapshot; it is re-validated against
    *current* policy and its grants re-approved — stale grants are never restored silently."""
    d = draft_dir(paths, slug)
    src = paths.versions / "agents" / slug / f"v{int(version)}"
    if not src.is_dir():
        raise AgentError(f"no version v{version} of '{slug}'")
    if d.exists():
        if not overwrite:
            raise AgentError(f"draft '{slug}' already exists (open it before replacing it)")
        shutil.rmtree(d)
    shutil.copytree(src, d)
    write_json(d.parent / f".{slug}.meta.json", {"slug": slug, "origin": origin, "created_at": now_iso(),
                                                  "from_version": version})
    return {"slug": slug, "draft_path": str(d), "from_version": version}


# --------------------------------------------------------------- discovery

def status_of(paths: AtlasPaths, slug: str) -> dict:
    d = agent_dir(paths, slug)
    rec = lifecycle(paths, slug)
    prof = _package_profile(d)
    cur = sha256_tree(d) if d.is_dir() else None
    if not rec:
        status, invokable, why = "unregistered", False, "folder exists without an approved lifecycle record"
    elif cur is None:
        status, invokable, why = "missing", False, "lifecycle record exists but folder is missing"
    elif cur != rec["approved_digest"]:
        status, invokable, why = "modified", False, "folder changed since approval; revalidate via a draft"
        # An approval covers exact bytes, on purpose. When a copy tool or Git only rewrote line endings, say so: that is quick to put right.
        if same_but_line_endings(d, paths.versions / "agents" / slug / f"v{rec.get('version')}"):
            why = "only its line endings (CRLF or LF) differ from what you approved; restore the original files, or approve it again via a draft"
    elif errs := config.schema_errors(paths, "agent-profile", prof or {}):          # for example approved by a newer version
        status, invokable, why = "unsupported", False, "its profile has settings that this Atlas does not know: " + "; ".join(errs[:2])
    else:
        status = rec["state"]
        invokable = status == "active"
        why = "" if invokable else f"state is {status}"
    return {"slug": slug, "name": (prof or {}).get("name", slug), "description": (prof or {}).get("description", ""),
            "status": status, "invokable": invokable, "reason": why, "version": (rec or {}).get("version"),
            "path": str(d), "profile": prof or {}, "category": (prof or {}).get("category"),
            "tags": (prof or {}).get("tags", []), "updated_at": ((rec or {}).get("history") or [{}])[-1].get("at")}


def list_agents(paths: AtlasPaths, include_drafts: bool = True, only_invokable: bool = False) -> list[dict]:
    out = []
    if paths.agents.is_dir():
        for d in sorted(paths.agents.iterdir()):
            if d.name.startswith(".") or not d.is_dir() or not SLUG_RE.match(d.name):
                continue
            s = status_of(paths, d.name)
            if only_invokable and not s["invokable"]:
                continue
            out.append(s)
    if paths.lifecycle.is_dir():
        known = {a["slug"] for a in out}
        for f in sorted(paths.lifecycle.glob("*.json")):
            if f.stem not in known and not only_invokable:
                out.append(status_of(paths, f.stem))
    if include_drafts and not only_invokable:
        sd = paths.staging / "agents"
        if sd.is_dir():
            for d in sorted(sd.iterdir()):
                if d.is_dir() and not is_link(d) and SLUG_RE.fullmatch(d.name):
                    prof = _package_profile(d)
                    val = read_json(sd / f".{d.name}.validation.json") or {}
                    out.append({"slug": d.name, "name": prof.get("name", d.name), "description": prof.get("description", ""),
                                "status": "draft", "invokable": False, "reason": "draft (not applied)",
                                "draft_valid": val.get("ok"), "path": str(d), "profile": prof,
                                "category": prof.get("category"), "tags": prof.get("tags", []), "version": None,
                                "updated_at": val.get("validated_at")})
    return out


def with_records(paths: AtlasPaths, slugs: list[str] | None = None) -> list[dict]:
    """Registered agents (all, or these) with their lifecycle record under `rec`, for dependencies."""
    rows = [{**a, "rec": lifecycle(paths, a["slug"])} for a in list_agents(paths, include_drafts=False)]
    rows = [a for a in rows if a["rec"] and a["status"] != "missing" and (slugs is None or a["slug"] in slugs)]
    if gone := sorted(set(slugs or []) - {a["slug"] for a in rows}):
        raise AgentError(f"no registered agent: {', '.join(gone)}")
    return rows


def get_agent(paths: AtlasPaths, slug: str, with_instructions: bool = False, *, draft: bool = False) -> dict:
    _check_slug(slug)
    if not draft and ((paths.agents / slug).is_dir() or lifecycle(paths, slug)):
        s = status_of(paths, slug)
        base = paths.agents / slug
    elif (s := next((a for a in list_agents(paths) if a["slug"] == slug and a["status"] == "draft"), None)):
        base = draft_dir(paths, slug)
    else:
        raise AgentError(f"no agent or draft named '{slug}'. Offer to create a draft with: {paths.command('agents create ' + slug)}")
    if with_instructions and base.is_dir() and not is_link(base):
        ins = (s["profile"] or {}).get("instructions", "AGENT.md")
        s["instructions_text"] = _package_text(base, ins)
        s["files"] = _list_files(base)
        rec = lifecycle(paths, slug)
        s["history"] = (rec or {}).get("history", [])
        s["dependencies"] = dependencies.status(paths, [{**s, "rec": rec}]) if rec and s["profile"] else []
    return s
