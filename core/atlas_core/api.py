"""The only operation surface. CLI, MCP gateway and GUI call these functions and
nothing else, so validation, policy and the commit pathway cannot diverge.

Every function returns JSON-serialisable data and raises `AtlasError`
(with `.code`) for expected failures. Mutations never write directly: they
return a staged change plan that is applied with `apply_change`.
"""
from __future__ import annotations

import contextlib as _contextlib
import itertools as _itertools
import json as _json
import re as _re
import shutil
from pathlib import Path
from typing import Any

from . import agents as _agents
from . import changes as _changes
from . import config as _config
from . import events as _events
from . import skills as _skills
from .changes import Op
from .fsutil import digest_path, dump_yaml, file_lock, read_json as _read_json, read_yaml
from .paths import PACKAGED, AtlasPaths
from .redact import redact_obj


class AtlasError(Exception):
    def __init__(self, message: str, code: str = "error", **details: Any):
        super().__init__(message)
        self.code = code
        self.details = details

    def as_dict(self) -> dict:
        return {"error": str(self), "code": self.code, **self.details}


def _wrap(fn):
    def inner(*a, **kw):
        try:
            return fn(*a, **kw)
        except AtlasError:
            raise
        except (_agents.AgentError, _changes.ChangeError, _config.ConfigError, ValueError, FileNotFoundError) as e:
            raise AtlasError(str(e), getattr(e, "code", e.__class__.__name__.lower())) from e
    inner.__name__ = fn.__name__
    inner.__doc__ = fn.__doc__
    return inner


def P() -> AtlasPaths:
    from . import home
    p = AtlasPaths.from_env()
    home.require(p)
    p.ensure_private_dirs()
    return p


# ------------------------------------------------------------------ overview

@_wrap
def status() -> dict:
    p = P()
    ag = _agents.list_agents(p)
    out = {
        "atlas_root": str(p.root), "command": p.command("").strip(), "atlas_source": str(p.source),
        "skills": {"total": len(sk := _skills.list_skills(p)), "invalid": sum(not s["valid"] for s in sk),
                   "disabled": sum(not s["enabled"] for s in sk)},
        "mcp_servers": len(_config.mcp_registry(p)),
        "tools": len(_config.tools_registry(p)),
        "agents": {s: sum(a["status"] == s for a in ag) for s in
                   ("active", "validated", "draft", "disabled", "archived", "modified", "unregistered")},
        "pending_changes": len(_changes.list_changes(p, "pending")),
        "policy": {k: v for k, v in _config.policy(p).items() if k not in ("protected_paths",)},
        "worker_policy": _worker_policy_summary(p),
        "global_default_model": None,
    }
    try:
        from . import harness
        out["harnesses"] = harness.summary(p)
    except ImportError:
        out["harnesses"] = {"error": "harness module unavailable"}
    return out


@_wrap
def system_checks() -> list[dict]:
    """What this machine and home offer. state: ok | info (optional or not set up yet) | problem. Works without a home."""
    import os
    import shutil
    from . import home, resolver
    p, out = AtlasPaths.from_env(), []

    def add(check: str, state: str, detail: str) -> None:
        out.append({"check": check, "state": state, "detail": detail})
    box = os.access(resolver.SANDBOX_EXEC, os.X_OK)
    add("sandbox", "ok" if box else "problem", "sandbox-exec is available" if box else "sandbox-exec is missing: local workers and verification are refused")
    add("git", *(("ok", "installed") if shutil.which("git") else ("info", "not found; project state and `atlas runtime install` need it")))
    try:
        home.require(p)
    except AtlasError as e:
        add("home", "problem", str(e))
        return out
    add("home", "ok", str(p.root))
    from . import qa_player, verify_loop
    files = {"config/policy.yaml": lambda: _config.policy(p), "config/verify_profiles.yaml": lambda: verify_loop.load_profiles(p.config),
             "config/skills.yaml": lambda: _skills.skills_state(p), "mcp/registry.yaml": lambda: _config.mcp_registry(p),
             "tools/registry.yaml": lambda: _config.tools_registry(p),
             "config/commands.yaml": lambda: _config.load_validated(p, "commands", p.config / "commands.yaml", {"schema_version": 1, "commands": {}}),
             "config/scheduler.yaml": lambda: _config.load_validated(p, "scheduler", p.config / "scheduler.yaml", {"schema_version": 1}),
             "config/qa_scenarios.yaml": lambda: (p.config / "qa_scenarios.yaml").exists() and qa_player.load_config(p.config)}
    bad = 0
    for name, load in files.items():
        try:
            got = load()
            if name == "config/policy.yaml" and got["ignored"]:
                add(name, "info", f"looser than the shipped limits and not approved, so ignored: {', '.join(got['ignored'])}; see `{p.command('policy approve')}`")
        except (ValueError, OSError) as e:
            bad += 1
            add(name, "problem", str(e))
    for var in ("CODEX_HOME", "CLAUDE_CONFIG_DIR"):
        if os.environ.get(var):
            add(var, "info", "is set, but `atlas install` writes to the tool's standard folder only")
    try:
        provs = _config.providers(p)
        on = {k: v for k, v in provs.items() if v.get("delegation_authorized")}
        can = {k: resolver.delegation(p, k, v) for k, v in on.items()}
        able = sorted(k for k, c in can.items() if c["eligible"])
        add("providers", "ok" if able else "info", "may run delegated work: " + ", ".join(able) if able else
            "authorized, but Atlas refuses delegated runs on: " + ", ".join(sorted(on)) if on else
            "none is authorized, so `atlas run` is refused. Loading agents into your own session works without one. To authorize one: config/providers.yaml")
        for pid, prov in sorted(on.items()):
            if not can[pid]["eligible"]:
                add(f"provider {pid}", "info", "authorized, but delegated runs are refused: " + "; ".join(b["reason"] for b in can[pid]["blockers"]))
                continue
            live = resolver.provider_live(pid, prov)
            add(f"provider {pid}", "ok" if live["state"] == "ready" else "problem",
                {"ready": "ready", "binary_missing": f"the program '{live['binary']}' is not on PATH", "sandbox_missing": "sandbox-exec is missing",
                 "endpoint_down": f"no healthy answer from {live.get('endpoint')}; start the model server or set health_path"}[live["state"]])
        n = len(_config.projects(p))
        add("projects", "ok" if n else "info", f"{n} registered" if n else "none registered; workers may use no folder until you run `" + p.command("projects set") + "`")
    except (_config.ConfigError, ValueError) as e:
        add("configuration", "problem", str(e))
    n = sum(bool(a.get("invokable")) for a in _agents.list_agents(p))
    add("agents", "ok" if n else "info", f"{n} active" if n else f"none yet; see `{p.command('starter list')}` or `{p.command('agents create')}`")
    return out


@_wrap
def list_starter() -> list[dict]:
    from . import starter
    return starter.entries(P())


@_wrap
def stage_starter(item_id: str) -> dict:
    """Stage adding one starter agent or skill to the home. Never replaces anything there."""
    from . import starter
    p = P()
    e = starter.pick(p, item_id)
    if e["kind"] == "skill":
        return stage_skill_import(e["path"], item_id, provenance="atlas-starter")
    _agents.create_draft(p, item_id, files=starter.files(e), origin="atlas-starter")
    rep = _agents.validate_draft(p, item_id)
    if not rep["ok"]:
        raise AtlasError(f"starter agent '{item_id}' does not pass validation here: {rep['checks']}", "invalid")
    return stage_agent(item_id, activate=True, origin="atlas-starter")


# -------------------------------------------------------------------- skills

@_wrap
def list_skills() -> list[dict]:
    return _skills.list_skills(P())


@_wrap
def get_skill(skill_id: str, full: bool = False) -> dict:
    s = _skills.get_skill(P(), skill_id, full=full)
    if not s:
        raise AtlasError(f"no skill '{skill_id}'", "not_found")
    return s


@_wrap
def stage_skill_import(src: str, skill_id: str | None = None, provenance: str | None = None) -> dict:
    """Copy a skill directory (never its symlinks) into skills/global with provenance."""
    p = P()
    srcp = Path(src).expanduser().resolve()
    if _config.is_protected(p, srcp) and not (srcp / "SKILL.md").is_file():
        raise AtlasError("source is protected and not a skill directory", "forbidden")
    info = _skills.check_skill_dir(srcp, expected_name=skill_id or srcp.name)
    if not info["valid"]:
        raise AtlasError("skill invalid: " + "; ".join(info["errors"]), "invalid")
    sid = skill_id or srcp.name
    dest = p.global_skills / sid
    stage_dir = p.staging / "skills" / sid
    if stage_dir.exists():
        shutil.rmtree(stage_dir)
    shutil.copytree(srcp, stage_dir, symlinks=True)
    staged = _skills.check_skill_dir(stage_dir, expected_name=sid)
    if not staged["valid"]:   # source changed between check and copy (e.g. symlink swap)
        shutil.rmtree(stage_dir, ignore_errors=True)
        raise AtlasError("skill invalid after copy: " + "; ".join(staged["errors"]), "invalid")
    (stage_dir / ".provenance.yaml").write_text(dump_yaml({
        "source": provenance or str(srcp), "imported_digest": digest_path(srcp), "imported_by": "atlas skills import"}))
    reasons = [f"overwrite existing skill '{sid}'"] if dest.exists() else []
    return _changes.stage(p, "skill.import", f"Import skill '{sid}'",
                          [Op("copytree", str(dest), base=digest_path(dest), src=str(stage_dir), note="import skill")],
                          approval_reasons=reasons, meta={"skill": sid, "cleanup_staging": [str(stage_dir)]})


@_wrap
def stage_skill_enabled(skill_id: str, enabled: bool) -> dict:
    p = P()
    if not _skills.get_skill(p, skill_id):
        raise AtlasError(f"no skill '{skill_id}'", "not_found")
    f = p.config / "skills.yaml"
    st = read_yaml(f, {"disabled": []}) or {"disabled": []}
    dis = set(st.get("disabled") or [])
    dis.discard(skill_id) if enabled else dis.add(skill_id)
    st["disabled"] = sorted(dis)
    return _changes.stage(p, "skill.state", f"{'Enable' if enabled else 'Disable'} skill '{skill_id}'",
                          [Op("write", str(f), base=digest_path(f), data=dump_yaml(st).encode(), note="skills state")],
                          meta={"skill": skill_id, "enabled": enabled})


@_wrap
def stage_skill_delete(skill_id: str) -> dict:
    p = P()
    s = _skills.get_skill(p, skill_id)
    if not s:
        raise AtlasError(f"no skill '{skill_id}'", "not_found")
    d = p.global_skills / skill_id
    if s["kind"] != "global" or not d.is_dir():
        raise AtlasError(f"'{skill_id}' ships with Atlas; use `{P().command('skills disable ' + skill_id)}`", "invalid")
    users = [a["slug"] for a in _agents.list_agents(p) if skill_id in (a.get("skills") or [])]
    ops = [Op("delete", str(d), base=digest_path(d), note="remove skill (backed up)")]
    f = p.config / "skills.yaml"
    st = read_yaml(f, None)
    if st and skill_id in (st.get("disabled") or []):
        st["disabled"] = [x for x in st["disabled"] if x != skill_id]
        ops.append(Op("write", str(f), base=digest_path(f), data=dump_yaml(st).encode(), note="skills state"))
    return _changes.stage(p, "skill.delete", f"Delete skill '{skill_id}'", ops, meta={"skill": skill_id}, risk="high",
                          approval_reasons=[f"delete skill '{skill_id}'"] + ([f"used by agents: {', '.join(users)}"] if users else []))


# ---------------------------------------------------------------- registries

def _mask_server(name: str, s: dict) -> dict:
    s = dict(s)
    s["env_refs"] = {k: (v.split(":", 1)[0] + ":***") for k, v in (s.get("env_refs") or {}).items()}
    return {"name": name, **redact_obj(s)}


@_wrap
def list_mcp() -> list[dict]:
    return [_mask_server(n, s) for n, s in sorted(_config.mcp_registry(P()).items())]


@_wrap
def stage_mcp_upsert(name: str, spec: dict, *, preserve_env_refs: bool = False) -> dict:
    p = P()
    base = digest_path(p.mcp_registry)
    reg = read_yaml(p.mcp_registry, {"schema_version": 1, "servers": {}})
    old = (reg.get("servers") or {}).get(name, {})
    if preserve_env_refs and "env_refs" not in spec and "env_refs" in old:
        spec = {**spec, "env_refs": old["env_refs"]}
    return _stage_mcp_spec(p, base, reg, name, spec)


def _stage_mcp_spec(p: AtlasPaths, base: str, reg: dict, name: str, spec: dict) -> dict:
    new = {**reg, "servers": {**(reg.get("servers") or {}), name: spec}}
    errs = _config.schema_errors(p, "mcp-registry", new)
    if errs:
        raise AtlasError("invalid MCP server definition: " + "; ".join(errs[:5]), "invalid")
    from . import gateway as _gw, policy as _pol
    if spec.get("enabled", True) and (fetcher := _gw._runtime_download(spec)):   # disabling is always possible
        raise AtlasError(f"'{fetcher}' can download code at launch; install a pinned version and register its path", "invalid")
    tools = spec.get("tools") or {}
    blocked = sorted(t for t, m in tools.items() if _pol.is_composite(t, m))
    executing = sorted(t for t, m in tools.items() if m.get("effect") == "execute")
    existed = name in (reg.get("servers") or {})
    return _changes.stage(p, "mcp.upsert", f"{'Update' if existed else 'Add'} MCP server '{name}'",
                          [Op("write", str(p.mcp_registry), base=base, data=dump_yaml(new).encode())],
                          approval_reasons=[f"{'change' if existed else 'register'} MCP server '{name}' ({spec.get('transport')})"]
                          + [f"tool '{name}.{t}' can execute code outside the sandbox" for t in executing],
                          meta={"server": name, "always_refused_composite_tools": blocked})


@_wrap
def stage_mcp_enabled(name: str, enabled: bool) -> dict:
    p = P()
    base = digest_path(p.mcp_registry)
    reg = read_yaml(p.mcp_registry, {"schema_version": 1, "servers": {}})
    old = (reg.get("servers") or {}).get(name)
    if old is None:
        raise AtlasError(f"no MCP server '{name}'", "not_found")
    return _stage_mcp_spec(p, base, reg, name, {**old, "enabled": enabled})


@_wrap
def stage_mcp_remove(name: str) -> dict:
    p = P()
    reg = read_yaml(p.mcp_registry, {"schema_version": 1, "servers": {}})
    if name not in (reg.get("servers") or {}):
        raise AtlasError(f"no MCP server '{name}'", "not_found")
    servers = dict(reg["servers"])
    servers.pop(name)
    users = [a["slug"] for a in _agents.list_agents(p, include_drafts=False)
             if any(g["tool"].split(".", 1)[0] == name for g in (a["profile"].get("permissions") or {}).get("mcp_tools") or [])]
    return _changes.stage(p, "mcp.remove", f"Remove MCP server '{name}'",
                          [Op("write", str(p.mcp_registry), base=digest_path(p.mcp_registry),
                              data=dump_yaml({**reg, "servers": servers}).encode())],
                          approval_reasons=[f"remove MCP server '{name}'"] + ([f"used by agents {users}"] if users else []),
                          meta={"server": name, "used_by": users})


@_wrap
def list_tools() -> list[dict]:
    return [{"id": k, **v} for k, v in sorted(_config.tools_registry(P()).items())]


@_wrap
def list_providers() -> dict:
    return _config.providers(P())


# -------------------------------------------------------------------- agents

@_wrap
def list_agents(include_drafts: bool = True, only_invokable: bool = False) -> list[dict]:
    return _agents.list_agents(P(), include_drafts=include_drafts, only_invokable=only_invokable)


@_wrap
def get_agent(slug: str, with_instructions: bool = False, *, draft: bool = False) -> dict:
    return _agents.get_agent(P(), slug, with_instructions=with_instructions, draft=draft)


@_wrap
def create_draft(slug: str, name: str | None = None, description: str | None = None,
                 files: dict[str, str] | None = None, from_agent: str | None = None,
                 origin: str = "cli", overwrite: bool = False) -> dict:
    p = P()
    with file_lock(p.staging / "drafts.lock"):
        return _agents.create_draft(p, slug, name=name, description=description, files=files,
                                    from_agent=from_agent, origin=origin, overwrite=overwrite)


@_wrap
def update_draft(slug: str, files: dict[str, str]) -> dict:
    p = P()
    with file_lock(p.staging / "drafts.lock"):
        return {"slug": slug, "written": _agents.write_draft_files(p, slug, files)}


@_wrap
def validate_draft(slug: str) -> dict:
    rep = _agents.validate_draft(P(), slug)
    rep.pop("profile", None)
    return rep


@_wrap
def validate_agent(slug: str) -> dict:
    p = P()
    d = _agents.agent_dir(p, slug)
    if not d.is_dir():
        return validate_draft(slug)
    rep = _agents.validate_dir(p, d, slug=slug)
    rep.pop("profile", None)
    return rep


@_wrap
def discard_draft(slug: str) -> dict:
    p = P()
    with file_lock(p.staging / "drafts.lock"):
        _agents.discard_draft(p, slug)
    return {"slug": slug, "discarded": True}


@_wrap
def stage_agent(slug: str, activate: bool = True, origin: str = "cli") -> dict:
    return _agents.plan_apply(P(), slug, activate=activate, origin=origin)


@_wrap
def stage_agent_state(slug: str, state: str, origin: str = "cli") -> dict:
    return _agents.plan_state(P(), slug, state, origin=origin)


@_wrap
def stage_agent_delete(slug: str) -> dict:
    return _agents.plan_delete(P(), slug)


@_wrap
def agent_versions(slug: str) -> list[dict]:
    return _agents.versions(P(), slug)


@_wrap
def draft_from_version(slug: str, version: int, origin: str = "cli", *, overwrite: bool = True) -> dict:
    p = P()
    with file_lock(p.staging / "drafts.lock"):
        return _agents.draft_from_version(p, slug, version, origin=origin, overwrite=overwrite)


# ------------------------------------------------------------------- changes

@_wrap
def list_changes(status: str | None = None) -> list[dict]:
    return _changes.list_changes(P(), status)


@_wrap
def preview_change(change_id: str, max_lines: int | None = 400) -> dict:
    return _changes.preview(P(), change_id, max_lines)


@_wrap
def apply_change(change_id: str, channel: str, reviewed_id: str | None = None) -> dict:
    return _changes.apply(P(), change_id, channel=channel, reviewed_id=reviewed_id)


@_wrap
def recover_changes(*, native_restored: bool = False) -> dict:
    return _changes.recover(P(), native_restored=native_restored)


@_wrap
def discard_change(change_id: str) -> dict:
    _changes.discard(P(), change_id)
    return {"id": change_id, "status": "discarded"}


@_wrap
def list_backups() -> list[dict]:
    return _changes.list_backups(P())


@_wrap
def stage_restore(backup_id: str) -> dict:
    return _changes.plan_restore(P(), backup_id)


# -------------------------------------------------------------------- events

@_wrap
def events(limit: int = 200, kind: str | None = None, status: str | None = None) -> list[dict]:
    return _events.read_events(P(), limit=limit, kind=kind, status=status)


# ----------------------------------------- harness / run / handoff (modules)
# Implemented in harness.py, runner.py, handoff.py. Thin pass-throughs keep a
# single surface for CLI/MCP/GUI.

@_wrap
def harnesses() -> list[dict]:
    from . import harness
    return harness.doctor(P())


def _release_only(p: AtlasPaths) -> AtlasPaths:
    """Harnesses may only be pointed at an installed release: a checkout changes under them."""
    if not PACKAGED and p.launch_root == p.source:
        raise AtlasError("this Atlas is not the active installed release, so harnesses cannot be connected to it; "
                         f"install one with `{p.command('runtime install')}` and `{p.command('runtime activate <id>')}`", "not_a_release")
    return p


@_wrap
def stage_install(harness_ids: list[str] | None = None, components: list[str] | None = None) -> dict:
    from . import harness
    return harness.plan_install(_release_only(P()), harness_ids, components)


@_wrap
def stage_sync() -> dict:
    from . import harness
    return harness.plan_sync(_release_only(P()))


@_wrap
def stage_uninstall(harness_ids: list[str] | None = None) -> dict:
    from . import harness
    return harness.plan_uninstall(P(), harness_ids)


@_wrap
def import_inventory(harness_id: str) -> dict:
    from . import harness
    return harness.import_inventory(P(), harness_id)


@_wrap
def list_models() -> list[dict]:
    from . import runner
    return runner.list_models(P())


def _worker_policy_summary(p: AtlasPaths) -> dict:
    from . import worker_policy as _wp
    return _wp.list_all(p)


@_wrap
def get_worker_policy(caller: str | None = None, cwd: str | None = None) -> dict:
    from . import worker_policy as _wp
    return _wp.list_all(P(), caller=caller, cwd=cwd)


@_wrap
def set_worker_policy(policy: dict, *, caller: str | None = None, by: str | None = None) -> dict:
    from . import worker_policy as _wp
    return _wp.set_session_policy(P(), policy, caller=caller, by=by)


@_wrap
def clear_worker_policy(caller: str | None = None) -> dict:
    from . import worker_policy as _wp
    return _wp.clear_session_policy(P(), caller=caller)


def init_home() -> dict:
    from . import home
    try:
        return home.init(AtlasPaths.from_env())
    except ValueError as e:
        raise AtlasError(str(e), "invalid") from e


@_wrap
def policy_status() -> dict:
    p = P()
    eff = _config.policy(p)
    return {"effective": {k: v for k, v in eff.items() if k != "ignored"}, "ignored_loosenings": eff["ignored"],
            "file": str(p.config / "policy.yaml")}


@_wrap
def stage_policy_approval() -> dict:
    """Let the owner accept the looser values in exactly the current policy file."""
    from .fsutil import sha256_file
    p = P()
    loose = _config.policy(p)["ignored"]
    if not loose:
        raise AtlasError("the policy file does not loosen anything; no approval is needed", "not_needed")
    own = read_yaml(p.config / "policy.yaml", {})
    f = _config.policy_approval_file(p)
    rec = {"schema_version": 1, "sha256": sha256_file(p.config / "policy.yaml"), "loosened": loose}
    return _changes.stage(p, "policy.approve", "Accept looser limits in this home's policy",
                          [Op("write", str(f), base=digest_path(f), mode=0o600, data=(_json.dumps(rec, indent=2, sort_keys=True) + "\n").encode())],
                          approval_reasons=[f"loosen '{k}' to {own.get(k, (own.get('code_mode') or {}).get(k.split('.')[-1]))}" for k in loose], risk="high")


@_wrap
def list_projects() -> dict:
    from . import projects
    return projects.list_projects(P())


@_wrap
def project_history(project_id: str | None = None) -> list[dict]:
    from . import projects
    return projects.history(P(), project_id)


@_wrap
def stage_project(project_id: str, *, path: str | None = None, access: str | None = None, worker_policy: dict | None = None,
                  agents: list[str] | None = None, reason: str = "", requested_by: str = "unknown") -> dict:
    from . import projects
    return projects.stage_set(P(), project_id, path=path, access=access, worker=worker_policy, agents=agents,
                              reason=reason, requested_by=requested_by)


@_wrap
def stage_project_remove(project_id: str, *, reason: str = "", requested_by: str = "unknown") -> dict:
    from . import projects
    return projects.stage_remove(P(), project_id, reason=reason, requested_by=requested_by)


@_wrap
def stage_project_baseline() -> dict:
    from . import projects
    return projects.stage_baseline(P())


@_wrap
def resolve(agent: str | None = None, provider: str | None = None, model: str | None = None,
            caller: str | None = None, mode: str = "run", cwd: str | None = None,
            worker_policy: dict | None = None) -> dict:
    from . import runner
    return runner.resolve(P(), agent=agent, provider=provider, model=model, caller=caller, mode=mode,
                          cwd=cwd, worker_policy=worker_policy)


@_wrap
def load_agent(slug: str, caller: str | None = None, cwd: str | None = None) -> dict:
    from . import runner
    return runner.load(P(), slug, caller=caller, cwd=cwd)


@_wrap
def run(agent: str | None, task: str, *, cwd: str, provider: str | None = None, model: str | None = None,
        caller: str | None = None, readonly: bool = True, wait: bool = True, timeout: int | None = None,
        worker_policy: dict | None = None, reference: str | None = None, no_tools: bool = False, keep_trace: bool = True) -> dict:
    from . import runner
    return runner.start(P(), agent=agent, task=task, cwd=cwd, provider=provider, model=model,
                        caller=caller, readonly=readonly, wait=wait, timeout=timeout,
                        worker_policy=worker_policy, client_ref=reference, no_tools=no_tools, retain_raw_trace=keep_trace)


@_wrap
def find_job(reference: str) -> dict:
    """The job that was started with this reference."""
    from . import runner
    if (found := runner.find_job(P(), reference)) is None:
        raise AtlasError(f"no job was started with the reference '{reference}'", "not_found")
    return found


@_wrap
def job(job_id: str) -> dict:
    from . import runner
    return runner.job(P(), job_id)


@_wrap
def list_jobs(limit: int = 50) -> list[dict]:
    from . import runner
    return runner.list_jobs(P(), limit)


@_wrap
def cancel(job_id: str) -> dict:
    from . import runner
    return runner.cancel(P(), job_id)


@_wrap
def result(handle: str, offset: int = 0, limit: int = 20000) -> dict:
    from . import runner
    return runner.result(P(), handle, offset, limit)


@_wrap
def handoff_read(cwd: str) -> dict:
    from . import handoff
    return handoff.read(P(), cwd)


@_wrap
def handoff_update(cwd: str, base_version: int, sections: dict[str, str], by: str | None = None) -> dict:
    from . import handoff
    return handoff.update(P(), cwd, base_version, sections, by=by)


@_wrap
def verify(profile_id: str, *, cwd: str, build_held: bool = False) -> dict:
    """Run a registered verification profile once (no worker)."""
    from . import verify_loop, vsandbox
    import time as _t
    import uuid
    proj, prof, caps, grant = _verification(profile_id, cwd, need_write=False)
    try:
        cap = vsandbox.effective(caps, prof)
    except vsandbox.SandboxUnavailable:
        cap = {}                       # run_profile reports it
    if cap.get("project_writes") and cap["workspace"] != "copy":
        _verification(profile_id, cwd, need_write=True)      # it writes in the real project
    ev = P().state / "loops" / ("v_" + _t.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8])
    with _heavy(prof, caps, build_held):
        r = verify_loop.run_profile(prof, proj["root"], ev, capabilities=caps, grant=grant, inside=_closed(proj))
    return {"profile": profile_id, "project": proj["id"], "evidence_dir": str(ev), **r}


def _closed(proj: dict) -> dict:
    from . import policy
    return policy.closed_inside(P(), Path(proj["root"]))


@_contextlib.contextmanager
def _heavy(profile: dict, caps: dict, held: bool = False):
    """Builds that take the whole machine (Unity, Gradle) run one at a time across all Atlas homes.
    `held`: the caller already has the build slot."""
    from . import coordination
    if held or (caps.get(profile.get("sandbox")) or {}).get("workspace") != "copy":
        yield
        return
    try:
        fh = coordination.acquire("build", label=f"verify {profile.get('sandbox')}", owner=str(P().root))
    except coordination.CoordinationError as e:
        raise AtlasError(str(e), "resource_held" if e.code == "held" else "coordination_unavailable") from e
    if fh is None:
        raise AtlasError("another heavy build is running on this Mac; try again when it finishes", "resource_busy")
    try:
        yield
    finally:
        coordination.release(fh)


@_wrap
def resources() -> list[dict]:
    from . import coordination
    return coordination.status()


@_wrap
def hold_resource(resource: str, *, reason: str, hours: float | None = None, by: str = "owner") -> dict:
    from datetime import datetime, timedelta, timezone
    from . import coordination, worker_policy
    worker_policy.check_not_worker()
    until = datetime.now(timezone.utc) + timedelta(hours=hours) if hours else None
    return coordination.hold(resource, reason=reason, until=until, by=by)


@_wrap
def release_resource(resource: str) -> dict:
    from . import coordination, worker_policy
    worker_policy.check_not_worker()
    return {"resource": resource, "released": coordination.unhold(resource)}


def _grant_file(project_id: str, profile_id: str) -> Path:
    if not _re.fullmatch(r"[A-Za-z0-9_-]{1,64}", profile_id):
        raise AtlasError("invalid verify profile id", "invalid")
    return P().state / "verification_grants" / f"{project_id}--{profile_id}.json"


def _verification(profile_id: str, cwd: str, *, need_write: bool) -> tuple[dict, dict, dict, str | None]:
    """(project, profile, sandbox capabilities, granted digest) under current authorization."""
    from . import policy, verify_loop, vsandbox
    proj, why = policy.authorize_workspace(P(), Path(cwd), need_write=need_write)
    if proj is None:
        raise verify_loop.VerifyError(why, "scope")
    prof = verify_loop.get_profile(P().config, profile_id, proj["id"], P().defaults)
    rec = _read_json(_grant_file(proj["id"], profile_id), {}) or {}
    return proj, prof, vsandbox.load_capabilities(P().sandbox), rec.get("digest")


@_wrap
def stage_verification_grant(profile_id: str, *, cwd: str) -> dict:
    """Ask the owner to allow the capabilities a verify profile needs beyond the closed sandbox."""
    from . import vsandbox
    proj, prof, caps, _ = _verification(profile_id, cwd, need_write=False)
    try:
        cap = vsandbox.effective(caps, prof)
    except vsandbox.SandboxUnavailable as e:
        raise AtlasError(str(e), e.code, **e.details) from e
    if not cap["needs_grant"]:
        raise AtlasError(f"profile '{profile_id}' runs in the closed sandbox; no grant is needed", "not_needed")
    f = _grant_file(proj["id"], profile_id)
    rec = {"schema_version": 1, "project": proj["id"], "profile": profile_id, "sandbox": cap["name"],
           "capabilities": cap["needs_grant"], "project_writes": cap["project_writes"],
           "steps": [st["argv"] for st in prof["steps"]], "digest": vsandbox.digest(prof, cap, proj["root"])}
    return _changes.stage(P(), "verify.grant", f"Allow verification '{profile_id}' on project '{proj['id']}'",
                          [Op("write", str(f), base=digest_path(f), mode=0o600, data=(_json.dumps(rec, indent=2, sort_keys=True) + "\n").encode(),
                              note="valid only for exactly these commands and capabilities")],
                          approval_reasons=[f"verification on '{proj['id']}' may use: {c}" for c in cap["needs_grant"]],
                          meta={"project": proj["id"], "profile": profile_id}, risk="high")


@_wrap
def stage_verification_revoke(profile_id: str, *, cwd: str) -> dict:
    proj, *_ = _verification(profile_id, cwd, need_write=False)
    f = _grant_file(proj["id"], profile_id)
    if not f.exists():
        raise AtlasError("there is no grant to revoke", "not_found")
    return _changes.stage(P(), "verify.revoke", f"Revoke verification grant '{profile_id}' on '{proj['id']}'",
                          [Op("delete", str(f), base=digest_path(f))], meta={"project": proj["id"], "profile": profile_id})


@_wrap
def run_verified(agent: str, task: str, *, cwd: str, profile_id: str, max_repairs: int = 2, caller: str | None = None,
                 provider: str | None = None, model: str | None = None, timeout: int | None = None,
                 client_ref: str | None = None, build_held: bool = False) -> dict:
    """Opt-in author -> verify -> repair loop around run(). The chosen provider and model apply to every repair;
    the project stays locked for other writers until the loop ends. Jobs get the references <client_ref>.0, .1, ..."""
    from . import verify_loop, vsandbox
    proj, prof, caps, grant = _verification(profile_id, cwd, need_write=True)
    try:        # decide before spending a worker run on something that could not be verified
        vsandbox.require_grant(prof, vsandbox.effective(caps, prof), proj["root"], grant)
    except vsandbox.SandboxUnavailable as e:
        raise AtlasError(str(e), e.code, **e.details) from e

    def _verify(profile, root, evidence):
        with _heavy(profile, caps, build_held):
            return verify_loop.run_profile(profile, root, evidence, capabilities=caps, grant=grant, inside=_closed(proj))

    from . import coordination
    numbers = _itertools.count()
    lock = coordination.lock_project(Path(proj["root"]), label=f"verified loop {profile_id}", owner=str(P().root))
    if lock is None:
        raise AtlasError(f"another run is writing in project '{proj['id']}'; retry later", "project_busy")

    def _run(agent_, brief, **kw):
        from . import runner
        return runner.start(P(), agent=agent_, task=brief, cwd=kw["cwd"], caller=kw.get("caller"), readonly=False, wait=True,
                            provider=provider, model=model, timeout=timeout, project_lock=lock,
                            client_ref=f"{client_ref}.{next(numbers)}" if client_ref else None)
    try:
        return verify_loop.run_loop(P().state, agent=agent, task=task, cwd=cwd, project_id=proj["id"],
                                    project_root=proj["root"], profile_id=profile_id, profile=prof,
                                    run_fn=_run, max_repairs=max_repairs, caller=caller, verify_fn=_verify)
    finally:
        coordination.unlock_project(lock)


@_wrap
def qa(scenario_id: str) -> dict:
    """Run one registered standalone-player QA scenario (host-side, real OS input)."""
    from . import qa_player
    return qa_player.run_scenario(P().state, P().config, scenario_id)


@_wrap
def qa_review(scenario_id: str, builds: dict, criterion: str, review_cwd: str, agent: str,
              caller: str | None = None) -> dict:
    """Atlas runs the scenario per build; a fresh read-only QA agent adjudicates each packet."""
    from . import policy, qa_review as _qr
    proj, why = policy.authorize_workspace(P(), Path(review_cwd), need_write=False)
    if proj is None:
        raise ValueError(why)

    def _run(agent_, brief, **kw):
        from . import runner
        return runner.start(P(), agent=agent_, task=brief, cwd=kw["cwd"], caller=kw.get("caller"),
                            readonly=True, wait=True)
    return _qr.run_review(P().state, P().config, scenario_id=scenario_id, builds=builds, criterion=criterion,
                          review_root=Path(proj["root"]), agent=agent, run_fn=_run, caller=caller)
