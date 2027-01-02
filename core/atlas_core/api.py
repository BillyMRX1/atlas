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

from . import agents as _agents
from . import changes as _changes
from . import config as _config
from . import dependencies as _dependencies
from . import events as _events
from . import platforms
from . import skills as _skills
from .changes import Op
from .errors import AtlasError, operation
from .fsutil import digest_path, dump_yaml, file_lock, read_json as _read_json, read_yaml
from .paths import PACKAGED, AtlasPaths, is_within
from .redact import redact_obj


def P() -> AtlasPaths:
    from . import home
    p = AtlasPaths.from_env()
    home.require(p)
    p.ensure_private_dirs()
    return p


# ------------------------------------------------------------------ overview

@operation
def status() -> dict:
    p = P()
    ag = _agents.list_agents(p)
    provs = {}
    try:
        for pid, prov in _config.providers(p).items():
            provs[pid] = {
                "executor": prov.get("executor"),
                "locality": prov.get("locality"),
                "delegation_authorized": bool(prov.get("delegation_authorized", False)),
                "isolation": prov.get("isolation"),
            }
    except Exception:  # a broken providers.yaml must not hide the rest of status
        provs = {"error": "providers config unreadable"}
    out = {
        "atlas_root": str(p.root), "command": p.command("").strip(), "atlas_source": str(p.source),
        "skills": {"total": len(sk := _skills.list_skills(p)), "invalid": sum(not s["valid"] for s in sk),
                   "disabled": sum(not s["enabled"] for s in sk)},
        "mcp_servers": len(_config.mcp_registry(p)),
        "tools": len(_config.tools_registry(p)),
        "agents": {s: sum(a["status"] == s for a in ag) for s in
                   ("active", "validated", "draft", "disabled", "archived", "modified", "unregistered")},
        "pending_changes": len(_changes.list_changes(p, "pending")),
        "providers": provs,
        "delegatable_providers": sorted(k for k, v in provs.items() if isinstance(v, dict) and v.get("delegation_authorized")),
        "contribution_hint": "per-project accepted contribution: atlas contribution summary <project>",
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


@operation
def system_checks() -> list[dict]:
    """What this machine and home offer. state: ok | info (optional or not set up yet) | problem. Works without a home."""
    import os
    import shutil
    from . import home, resolver
    p, out = AtlasPaths.from_env(), []

    def add(check: str, state: str, detail: str) -> None:
        out.append({"check": check, "state": state, "detail": detail})
    here = platforms.describe()
    add("platform", "ok", f"{here['system']} {here['release']}, {here['machine']}, Python {here['python']}")
    why = platforms.sandbox_refusal()
    add("sandbox", "problem" if why and here["system"] == "macos" else "info" if why else "ok", why or here["sandbox"]["detail"])
    mem, gpu = here["memory"], here["accelerator"]
    add("hardware", "info", (f"{mem['total'] / 2**30:.0f} GiB memory" if mem["total"] else "memory size unknown") + f"; accelerator: {gpu['kind']} ({gpu['detail']})")
    add("git", *(("ok", "installed") if shutil.which("git") else ("info", "not found; project state and `atlas runtime install` need it")))
    try:
        home.require(p)
    except AtlasError as e:
        add("home", "problem", str(e))
        return out
    add("home", "ok", str(p.root))
    private = platforms.private_home(p.root)
    add("home privacy", {platforms.VERIFIED: "ok", platforms.UNVERIFIED: "info"}.get(private["state"], "problem"), private["detail"])
    if platforms.is_network_path(p.root):
        add("home location", "problem", "on a network share: file locks and approvals are not reliable there; use a folder on this computer")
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
            if name == "config/policy.yaml" and (got.get("code_mode") or {}).get("enabled", True):
                mbin = _config.code_mode_binary()
                add("code_mode_runtime", "ok" if mbin else "problem",
                    f"monty binary available ({mbin})" if mbin else "CodeMode sandbox binary 'monty' not found; install pydantic-monty or set MONTY_BIN")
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
                {"ready": "ready", "binary_missing": f"the program '{live['binary']}' is not on PATH", "sandbox_missing": platforms.sandbox_refusal() or "the sandbox is missing",
                 "endpoint_down": f"no healthy answer from {live.get('endpoint')}; start the model server or set health_path"}[live["state"]])
        n = len(_config.projects(p))
        add("projects", "ok" if n else "info", f"{n} registered" if n else "none registered; workers may use no folder until you run `" + p.command("projects set") + "`")
    except (_config.ConfigError, ValueError) as e:
        add("configuration", "problem", str(e))
    n = sum(bool(a.get("invokable")) for a in _agents.list_agents(p))
    add("agents", "ok" if n else "info", f"{n} active" if n else f"none yet; see `{p.command('starter list')}` or `{p.command('agents create')}`")
    return out


@operation
def setup_state(*, shareable: bool = False) -> dict:
    """What a person, or an assistant that helps them, needs to finish an installation. Reads only. `shareable`: fit to be
    sent to somebody, with placeholders instead of private names and folders."""
    import platform
    from . import INTERFACE, __version__, home
    p = AtlasPaths.from_env()
    ready, checks = home.info(p) is not None, system_checks()
    problems = [c for c in checks if c["state"] == "problem" and not (c["check"] == "home" and not ready)]
    tools = [{"id": h["id"], "name": h["name"], "version": h.get("version"), "connected": bool(h.get("configured")),
              "would_change": sorted(h.get("config_paths") or [])} for h in _harness_rows(p) if h["detected"] and h["id"] != "generic-shell"]
    refused = platforms.sandbox_refusal()
    on = [c["check"][9:] for c in checks if c["check"].startswith("provider ") and c["state"] == "ok"]
    waiting = [{"id": c["id"], "title": c["title"], "do": p.command(f"changes apply {c['id']}")} for c in _changes.list_changes(p, "pending")] if ready else []
    features = [{"feature": name, "state": state, "detail": detail} for name, state, detail in (
        ("agents, skills, approvals, MCP server", "available" if ready else "needs a home", "no model is needed"),
        ("connect an AI coding tool", "available" if tools else "no tool found", ", ".join(t["name"] for t in tools)),
        ("delegated workers", "unsupported" if refused else "available" if on else "needs a provider", refused or "docs/providers.md"),
        ("project checks in a sandbox", "unsupported" if refused else "available", refused or "needs no model"),
        ("schedules", "available", f"you start the scheduler yourself: {p.command('scheduler start')}"))]
    todo = [f"{c['check']}: {c['detail']}" for c in problems] + [f"decide: {w['do']}" for w in waiting]
    todo += [p.command("setup")] if not ready else []
    if ready and not any(c["check"] == "agents" and c["state"] == "ok" for c in checks):
        todo.append(p.command("starter add code-reviewer"))
    todo += [p.command(f"install {t['id']} --dry-run") for t in tools if ready and not t["connected"]]
    state = {"schema": "atlas-setup/1", "version": __version__, "interface": INTERFACE, "installed_at": str(p.source), "home": str(p.root), "home_ready": ready,
             "system": platforms.NAME, "machine": platform.machine(), "python": platform.python_version(), "problems": len(problems),
             "checks": checks, "features": features, "tools": tools, "providers_ready": on, "waiting_for_approval": waiting, "next": todo}
    if not shareable:
        return redact_obj(state)
    return _shareable(p, state)


def _shareable(p: AtlasPaths, data):
    """The user's folder is a private name itself; the Atlas home may stand elsewhere."""
    import os
    import platform
    from .redact import impersonal
    words = [os.environ.get("USERNAME", ""), os.environ.get("USER", ""), p.home.name, platform.node(), platform.node().split(".")[0]]
    folders = {str(p.home): "~", str(platforms.user_home()): "~", str(Path.home()): "~"} | ({} if is_within(p.root, p.home) else {str(p.root): "<atlas home>"})
    return impersonal(data, folders, words)


@operation
def shareable(data: list) -> list:
    """The same data without secrets and private names, for a report that the user may send to somebody."""
    return _shareable(AtlasPaths.from_env(), data)


def _harness_rows(p: AtlasPaths) -> list[dict]:
    from . import harness, home
    if home.info(p) is None:                       # without a home there is nothing to compare with; only look
        return [harness.detect(p, h) for h in harness.known(p)]
    return [{**h, "config_paths": harness.detect(p, h["id"])["config_paths"]} for h in harness.doctor(p)]


@operation
def self_check() -> list[dict]:
    """Try this installation in a throwaway home. Changes nothing of the user, starts no model."""
    from . import selfcheck
    return selfcheck.run()


@operation
def list_starter() -> list[dict]:
    from . import starter
    return starter.entries(P())


@operation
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

@operation
def list_skills() -> list[dict]:
    return _skills.list_skills(P())


@operation
def get_skill(skill_id: str, full: bool = False) -> dict:
    s = _skills.get_skill(P(), skill_id, full=full)
    if not s:
        raise AtlasError(f"no skill '{skill_id}'", "not_found")
    return s


def _users(p, skill_id: str) -> list[str]:
    return [a["slug"] for a in _agents.list_agents(p, include_drafts=False) if skill_id in (a["profile"].get("skills") or [])]


@operation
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
        "source": provenance or str(srcp), "imported_digest": digest_path(srcp), "imported_by": "atlas skills import"}), encoding="utf-8", newline="\n")
    users = _users(p, sid)
    reasons = [f"overwrite existing skill '{sid}'"] if dest.exists() else []
    if reasons and users:
        reasons.append(f"used by agents: {', '.join(users)}. Their workers keep the approved content until you run `{p.command('agents pin --skill ' + sid)}`")
    return _changes.stage(p, "skill.import", f"Import skill '{sid}'",
                          [Op("copytree", str(dest), base=digest_path(dest), src=str(stage_dir), note="import skill")],
                          approval_reasons=reasons, meta={"skill": sid, "used_by_agents": users, "cleanup_staging": [str(stage_dir)]})


@operation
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


@operation
def stage_skill_delete(skill_id: str) -> dict:
    p = P()
    s = _skills.get_skill(p, skill_id)
    if not s:
        raise AtlasError(f"no skill '{skill_id}'", "not_found")
    d = p.global_skills / skill_id
    if s["kind"] != "global" or not d.is_dir():
        raise AtlasError(f"'{skill_id}' ships with Atlas; use `{P().command('skills disable ' + skill_id)}`", "invalid")
    users = _users(p, skill_id)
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


@operation
def list_mcp() -> list[dict]:
    return [_mask_server(n, s) for n, s in sorted(_config.mcp_registry(P()).items())]


@operation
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
    from . import policy as _pol
    if spec.get("enabled", True) and (fetcher := _pol.runtime_download(spec)):   # disabling is always possible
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


@operation
def stage_mcp_enabled(name: str, enabled: bool) -> dict:
    p = P()
    base = digest_path(p.mcp_registry)
    reg = read_yaml(p.mcp_registry, {"schema_version": 1, "servers": {}})
    old = (reg.get("servers") or {}).get(name)
    if old is None:
        raise AtlasError(f"no MCP server '{name}'", "not_found")
    return _stage_mcp_spec(p, base, reg, name, {**old, "enabled": enabled})


@operation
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


@operation
def list_tools() -> list[dict]:
    return [{"id": k, **v} for k, v in sorted(_config.tools_registry(P()).items())]


@operation
def list_providers() -> dict:
    return _config.providers(P())


# -------------------------------------------------------------------- agents

@operation
def list_agents(include_drafts: bool = True, only_invokable: bool = False) -> list[dict]:
    return _agents.list_agents(P(), include_drafts=include_drafts, only_invokable=only_invokable)


@operation
def get_agent(slug: str, with_instructions: bool = False, *, draft: bool = False) -> dict:
    return _agents.get_agent(P(), slug, with_instructions=with_instructions, draft=draft)


@operation
def create_draft(slug: str, name: str | None = None, description: str | None = None,
                 files: dict[str, str] | None = None, from_agent: str | None = None,
                 origin: str = "cli", overwrite: bool = False) -> dict:
    p = P()
    with file_lock(p.staging / "drafts.lock"):
        return _agents.create_draft(p, slug, name=name, description=description, files=files,
                                    from_agent=from_agent, origin=origin, overwrite=overwrite)


@operation
def update_draft(slug: str, files: dict[str, str]) -> dict:
    p = P()
    with file_lock(p.staging / "drafts.lock"):
        return {"slug": slug, "written": _agents.write_draft_files(p, slug, files)}


@operation
def validate_draft(slug: str) -> dict:
    rep = _agents.validate_draft(P(), slug)
    rep.pop("profile", None)
    return rep


@operation
def validate_agent(slug: str) -> dict:
    p = P()
    d = _agents.agent_dir(p, slug)
    if not d.is_dir():
        return validate_draft(slug)
    rep = _agents.validate_dir(p, d, slug=slug)
    rep.pop("profile", None)
    return rep


@operation
def discard_draft(slug: str) -> dict:
    p = P()
    with file_lock(p.staging / "drafts.lock"):
        _agents.discard_draft(p, slug)
    return {"slug": slug, "discarded": True}


@operation
def stage_agent(slug: str, activate: bool = True, origin: str = "cli") -> dict:
    return _agents.plan_apply(P(), slug, activate=activate, origin=origin)


@operation
def stage_agent_state(slug: str, state: str, origin: str = "cli") -> dict:
    return _agents.plan_state(P(), slug, state, origin=origin)


@operation
def stage_agent_delete(slug: str) -> dict:
    return _agents.plan_delete(P(), slug)


@operation
def agent_versions(slug: str) -> list[dict]:
    return _agents.versions(P(), slug)


@operation
def agent_dependencies(slugs: list[str] | None = None, skill: str | None = None) -> list[dict]:
    p = P()
    return _dependencies.status(p, _agents.with_records(p, slugs or None), skill)


@operation
def stage_agent_pins(slugs: list[str] | None = None, skill: str | None = None, to: str | None = None, origin: str = "cli") -> dict:
    """Stage the installed content of shared skills (or an earlier approved one, `to`) as approved for these agents; None: all that declare it."""
    p = P()
    rows = _agents.with_records(p, slugs or None)
    return _dependencies.plan_pin(p, rows if slugs or not skill else [a for a in rows if skill in (a["profile"].get("skills") or [])], only=skill, to=to, origin=origin)


@operation
def draft_from_version(slug: str, version: int, origin: str = "cli", *, overwrite: bool = True) -> dict:
    p = P()
    with file_lock(p.staging / "drafts.lock"):
        return _agents.draft_from_version(p, slug, version, origin=origin, overwrite=overwrite)


# ------------------------------------------------------------------- changes

@operation
def list_changes(status: str | None = None) -> list[dict]:
    return _changes.list_changes(P(), status)


@operation
def preview_change(change_id: str, max_lines: int | None = 400) -> dict:
    return _changes.preview(P(), change_id, max_lines)


@operation
def apply_change(change_id: str, channel: str, reviewed_id: str | None = None) -> dict:
    return _changes.apply(P(), change_id, channel=channel, reviewed_id=reviewed_id)


@operation
def recover_changes(*, native_restored: bool = False) -> dict:
    return _changes.recover(P(), native_restored=native_restored)


@operation
def discard_change(change_id: str) -> dict:
    _changes.discard(P(), change_id)
    return {"id": change_id, "status": "discarded"}


@operation
def list_backups() -> list[dict]:
    return _changes.list_backups(P())


@operation
def stage_restore(backup_id: str) -> dict:
    return _changes.plan_restore(P(), backup_id)


# -------------------------------------------------------------------- events

@operation
def events(limit: int = 200, kind: str | None = None, status: str | None = None) -> list[dict]:
    return _events.read_events(P(), limit=limit, kind=kind, status=status)


# ----------------------------------------- harness / run / handoff (modules)
# Implemented in harness.py, runner.py, handoff.py. Thin pass-throughs keep a
# single surface for CLI/MCP/GUI.

@operation
def harnesses() -> list[dict]:
    from . import harness
    return harness.doctor(P())


def _release_only(p: AtlasPaths) -> AtlasPaths:
    """Harnesses may only be pointed at an installed release: a checkout changes under them."""
    if not PACKAGED and p.launch_root == p.source:
        raise AtlasError("this Atlas is not the active installed release, so harnesses cannot be connected to it; "
                         f"install one with `{p.command('runtime install')}` and `{p.command('runtime activate <id>')}`", "not_a_release")
    return p


@operation
def stage_install(harness_ids: list[str] | None = None, components: list[str] | None = None) -> dict:
    from . import harness
    return harness.plan_install(_release_only(P()), harness_ids, components)


@operation
def stage_sync() -> dict:
    from . import harness
    return harness.plan_sync(_release_only(P()))


@operation
def stage_uninstall(harness_ids: list[str] | None = None) -> dict:
    from . import harness
    return harness.plan_uninstall(P(), harness_ids)


@operation
def import_inventory(harness_id: str) -> dict:
    from . import harness
    return harness.import_inventory(P(), harness_id)


@operation
def list_models() -> list[dict]:
    from . import runner
    return runner.list_models(P())


def _worker_policy_summary(p: AtlasPaths) -> dict:
    from . import worker_policy as _wp
    return _wp.list_all(p)


@operation
def get_worker_policy(caller: str | None = None, cwd: str | None = None) -> dict:
    from . import worker_policy as _wp
    return _wp.list_all(P(), caller=caller, cwd=cwd)


@operation
def set_worker_policy(policy: dict, *, caller: str | None = None, by: str | None = None) -> dict:
    from . import worker_policy as _wp
    return _wp.set_session_policy(P(), policy, caller=caller, by=by)


@operation
def clear_worker_policy(caller: str | None = None) -> dict:
    from . import worker_policy as _wp
    return _wp.clear_session_policy(P(), caller=caller)


def init_home() -> dict:
    from . import home
    try:
        return home.init(AtlasPaths.from_env())
    except ValueError as e:
        raise AtlasError(str(e), "invalid") from e


@operation
def policy_status() -> dict:
    p = P()
    eff = _config.policy(p)
    return {"effective": {k: v for k, v in eff.items() if k != "ignored"}, "ignored_loosenings": eff["ignored"],
            "file": str(p.config / "policy.yaml")}


@operation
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


@operation
def list_projects() -> dict:
    from . import projects
    return projects.list_projects(P())


@operation
def project_history(project_id: str | None = None) -> list[dict]:
    from . import projects
    return projects.history(P(), project_id)


@operation
def stage_project(project_id: str, *, path: str | None = None, access: str | None = None, worker_policy: dict | None = None,
                  agents: list[str] | None = None, reason: str = "", requested_by: str = "unknown") -> dict:
    from . import projects
    return projects.stage_set(P(), project_id, path=path, access=access, worker=worker_policy, agents=agents,
                              reason=reason, requested_by=requested_by)


@operation
def stage_project_remove(project_id: str, *, reason: str = "", requested_by: str = "unknown") -> dict:
    from . import projects
    return projects.stage_remove(P(), project_id, reason=reason, requested_by=requested_by)


@operation
def stage_project_baseline() -> dict:
    from . import projects
    return projects.stage_baseline(P())


@operation
def resolve(agent: str | None = None, provider: str | None = None, model: str | None = None,
            caller: str | None = None, mode: str = "run", cwd: str | None = None,
            worker_policy: dict | None = None) -> dict:
    from . import runner
    return runner.resolve(P(), agent=agent, provider=provider, model=model, caller=caller, mode=mode,
                          cwd=cwd, worker_policy=worker_policy)


@operation
def load_agent(slug: str, caller: str | None = None, cwd: str | None = None) -> dict:
    from . import runner
    return runner.load(P(), slug, caller=caller, cwd=cwd)


@operation
def run(agent: str | None, task: str, *, cwd: str, provider: str | None = None, model: str | None = None,
        caller: str | None = None, readonly: bool = True, wait: bool = True, timeout: int | None = None,
        worker_policy: dict | None = None, reference: str | None = None, no_tools: bool = False, keep_trace: bool = True,
        queue: float | None = None, priority: str | None = None, queue_limit: float | None = None, assignment: str | None = None,
        skills: list[str] | None = None) -> dict:
    """`skills`: which of the agent's skills this task needs (default: all). `queue`: seconds to wait for a busy local model (default: policy). `queue_limit` caps it for callers that cannot wait long."""
    from . import runner
    if queue is None:
        queue = runner.queue_rule(P(), caller)["wait_seconds"]
    if queue_limit is not None:
        queue = min(queue, queue_limit)
    return runner.start(P(), agent=agent, task=task, cwd=cwd, provider=provider, model=model,
                        caller=caller, readonly=readonly, wait=wait, timeout=timeout,
                        worker_policy=worker_policy, client_ref=reference, no_tools=no_tools, retain_raw_trace=keep_trace,
                        queue_seconds=queue, priority=priority, skills=skills, assignment=assignment)


@operation
def find_job(reference: str) -> dict:
    """The job that was started with this reference."""
    from . import runner
    if (found := runner.find_job(P(), reference)) is None:
        raise AtlasError(f"no job was started with the reference '{reference}'", "not_found")
    return found


@operation
def job(job_id: str) -> dict:
    from . import runner
    return runner.job(P(), job_id)


@operation
def job_brief(job_id: str) -> dict:
    """What a reviewer needs first: outcome, risks, and where the rest is. Nothing is left out without a word about it."""
    from . import compact, runner
    runner.job(P(), job_id)                     # settles a job whose process is gone, and checks the id
    return compact.build_compact_result(_read_json(P().jobs / f"{job_id}.json"))


@operation
def list_jobs(limit: int = 50) -> list[dict]:
    from . import runner
    return runner.list_jobs(P(), limit)


@operation
def cancel(job_id: str) -> dict:
    from . import runner
    return runner.cancel(P(), job_id)


@operation
def result(handle: str, offset: int = 0, limit: int = 20000) -> dict:
    from . import runner
    return runner.result(P(), handle, offset, limit)


@operation
def handoff_read(cwd: str) -> dict:
    from . import handoff
    return handoff.read(P(), cwd)


@operation
def handoff_update(cwd: str, base_version: int, sections: dict[str, str], by: str | None = None) -> dict:
    from . import handoff
    return handoff.update(P(), cwd, base_version, sections, by=by)


@operation
def continuity_checkpoint(cwd: str, base_version: int, data: dict, *, by: str | None = None,
                          owner_id: str | None = None, claim: bool = False,
                          lease_token: str | None = None, session_id: str | None = None) -> dict:
    from . import continuity
    return continuity.checkpoint(P(), cwd, base_version, data, by=by, owner_id=owner_id,
                                 claim=claim, lease_token=lease_token, session_id=session_id)


@operation
def continuity_resume(cwd: str, *, caller: str | None = None, owner_id: str | None = None,
                      compact: bool = False, provider: str | None = None,
                      model: str | None = None, session_id: str | None = None,
                      bound_token: str | None = None) -> dict:
    from . import continuity
    return continuity.resume(P(), cwd, caller=caller, owner_id=owner_id,
                             compact=compact, provider=provider, model=model,
                             session_id=session_id, bound_token=bound_token)


@operation
def continuity_claim(cwd: str, *, caller: str | None = None, owner_id: str | None = None,
                     lease_token: str | None = None, session_id: str | None = None) -> dict:
    from . import continuity
    return continuity.claim(P(), cwd, caller=caller, owner_id=owner_id,
                            lease_token=lease_token, session_id=session_id)


@operation
def continuity_verify(cwd: str, task_id: str, *, accept: bool = False, by: str | None = None,
                      base_version: int | None = None, lease_token: str | None = None,
                      owner_id: str | None = None, session_id: str | None = None) -> dict:
    from . import continuity
    return continuity.verify_task(P(), cwd, task_id, accept=accept, by=by,
                                  base_version=base_version, lease_token=lease_token,
                                  owner_id=owner_id, session_id=session_id)


@operation
def continuity_transfer(cwd: str, base_version: int, *, to_harness: str, to_owner_id: str | None = None,
                        by: str | None = None, owner_id: str | None = None, lease_token: str | None = None,
                        reason: str = "", session_id: str | None = None) -> dict:
    from . import continuity
    return continuity.transfer(P(), cwd, base_version, to_harness=to_harness, to_owner_id=to_owner_id,
                               by=by, owner_id=owner_id, lease_token=lease_token,
                               reason=reason, session_id=session_id)


@operation
def continuity_recover(cwd: str, base_version: int, *, mode: str, to_harness: str, to_owner_id: str | None = None,
                       by: str | None = None, reason: str = "", owner_approved: bool = False) -> dict:
    from . import continuity
    return continuity.recover(P(), cwd, base_version, mode=mode, to_harness=to_harness, to_owner_id=to_owner_id,
                              by=by, reason=reason, owner_approved=owner_approved)


@operation
def verify_deliverable(cwd: str, task: dict) -> dict:
    """Deterministically verify one deliverable task spec against on-disk evidence (never executes shell commands)."""
    from . import verification
    root = Path(cwd).expanduser().resolve()
    if not root.is_dir():
        raise AtlasError(f"cwd is not a directory: {cwd}", "invalid")
    return verification.verify_task_obj(root, task)


@operation
def plan_delegation(plan: dict, *, cwd: str | None = None, policy_mode: str | None = None,
                    recent_history: list[dict] | None = None, drift_threshold: float = 0.5) -> dict:
    """Validate a task plan and emit advisory-only delegation recommendations (zero model calls, zero permissions granted)."""
    from . import delegation, resolver
    p = P()
    available = [a["slug"] for a in _agents.list_agents(p, only_invokable=True)]
    local_ready = False
    try:
        provs = _config.providers(p)
        local_ready = any(
            v.get("locality") == "local" and v.get("delegation_authorized") and resolver.provider_live(k, v).get("state") == "ready"
            for k, v in provs.items()
        )
    except Exception:
        local_ready = False
    return delegation.recommend(
        plan,
        available_agents=available,
        local_worker_ready=local_ready,
        policy_mode=policy_mode,
        recent_history=recent_history,
        drift_threshold=drift_threshold,
    )


@operation
def record_contribution(project: str, event: dict) -> dict:
    """Append one metadata-only contribution event (never prompts or secrets)."""
    from . import contribution
    return contribution.append_event(P().state, project, event)


@operation
def local_review(repo: str, *, staged: bool = False, base: str | None = None, expect: str | None = None,
                 agent: str | None = None, provider: str | None = None, model: str | None = None) -> dict:
    """Optional local review of current code changes. Never publishes anything. With `expect`, says whether an earlier
    review (its `change_id`) still describes the change. With `agent`, a worker you authorized adds its own remarks."""
    from . import codereview
    evidence = codereview.review(repo, staged=staged, base=base)
    if expect:
        evidence["up_to_date"] = evidence["change_id"] == expect
    if agent and evidence["file_count"]:
        job = run(agent, codereview.model_task(evidence), cwd=str(repo), provider=provider, model=model, readonly=True, wait=True)
        if job.get("status") != "succeeded":
            raise AtlasError(f"the reviewing worker ended as '{job.get('status')}' ({job.get('error_category')}); its job is {job.get('job_id')}", "worker_failed")
        handle = job["result"]["handle"]
        text, at = "", 0
        while at is not None:
            part = result(handle, at, 200_000)
            text, at = text + part["content"], part["next_offset"]
        evidence["model_review"] = {**codereview.read_remarks(text, evidence), "agent": agent, "provider": job.get("provider"), "model": job.get("observed_model"),
                                    "job_id": job["job_id"], "result_handle": handle, "duration_s": job.get("duration_s"),
                                    "answer_understood": text.strip().strip("`*. ").upper().endswith("NONE") or "|" in text}
        evidence["note"] = "findings come from deterministic checks; the model's remarks are listed apart and nobody has confirmed them"
        if codereview.review(repo, staged=staged, base=base)["change_id"] != evidence["change_id"]:
            evidence["up_to_date"] = False       # edited while the model was reading
    evidence["markdown"] = codereview.render_review_markdown(evidence)
    return evidence


@operation
def contribution_summary(project: str, *, revision: str | None = None) -> dict:
    """Compute honest contribution categories A–H for `project` (keeping unknown metrics unmeasurable/unobserved)."""
    from . import contribution
    evs, warns = contribution.load_events_resilient(P().state, project, revision=revision)
    summary = contribution.summarize(evs, project=project, revision=revision, warnings=warns)
    summary["markdown"] = contribution.render_markdown(summary)
    summary["cli"] = contribution.render_cli(summary)
    return summary


@operation
def resource_queue(resource: str | None = None, *, avg_duration_s: float | None = None) -> list[dict]:
    """Structured queue snapshot for one or all known shared resources."""
    from . import coordination
    if resource:
        return [coordination.queue_status(resource, avg_duration_s=avg_duration_s)]
    return [coordination.queue_status(r["resource"], avg_duration_s=avg_duration_s) for r in coordination.status()]


@operation
def preview_delivery(agent: str, *, skills: list[str] | None = None, max_bytes: int | None = None,
                     provider: str | None = None, progressive: bool = True) -> dict:
    """Read-only preview of what a delegated worker would receive for this agent before spending model tokens."""
    from . import delivery, runner, workers
    p = P()
    st = _agents.get_agent(p, agent, with_instructions=True)
    profile = st.get("profile") or {}
    role = st.get("instructions_text") or ""
    pol = _config.policy(p)
    limits = pol["delivery"]
    eff_max = int(limits["max_bytes"]) if max_bytes is None else max(int(max_bytes), 0)
    provs = _config.providers(p)
    prov = provs.get(provider) if provider else None
    executor = (prov or {}).get("executor", "pi")
    demands = (profile.get("required") or {}).get("restrictions") or []
    prog_cap = workers.progressive_support(executor, demands)
    eff_prog = bool(progressive) and prog_cap["supported"] and limits.get("progressive", "auto") != "off"
    report = runner.deliver(p, agent, profile, role, prov, provider, {**limits, "max_bytes": eff_max}, skills, None, progressive=eff_prog)
    out = delivery.manifest(report)
    out["agent"] = agent
    out["provider"] = provider
    out["progressive_support"] = prog_cap
    out["progressive_enabled"] = eff_prog
    out["markdown"] = delivery.render_manifest_md(report)
    return out


@operation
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


@operation
def resources() -> list[dict]:
    """Shared resources of this Mac. A local model server known to this home also has `state` and `detail`."""
    from . import config, coordination, local_models, runner
    rows = {r["resource"]: r for r in coordination.status()}
    for prov in config.providers(P()).values():
        if prov.get("locality") == "local" and (name := coordination.local_resource(prov.get("endpoint"))):
            row = rows.setdefault(name, {"resource": name, "hold": None, "in_use": [], "waiting": [], "slots_seen": 0})
            row["state"], row["detail"] = local_models.state(prov, row)
    return [rows[k] for k in sorted(rows)]


@operation
def recover_resource(resource: str) -> dict:
    """Finish an interrupted model switch: make sure the main server runs, then lift the leftover hold."""
    from . import config, coordination, local_models, runner, worker_policy
    worker_policy.check_not_worker()
    if coordination.active_hold(resource) is None:
        return {"resource": resource, "recovered": False, "detail": "nothing to recover"}
    prov = next((p for p in config.providers(P()).values() if p.get("locality") == "local" and coordination.local_resource(p.get("endpoint")) == resource), None)
    if prov is None:
        raise AtlasError(f"'{resource}' is no local model server of this home", "not_found")
    try:
        done = local_models.recover(prov, resource)
    except local_models.SwitchError as e:
        raise AtlasError(f"not recovered: {e}", "resource_held") from e
    return {"resource": resource, "recovered": done, "detail": "" if done else "a switch is still going on; nothing was changed"}


@operation
def hold_resource(resource: str, *, reason: str, hours: float | None = None, by: str = "owner") -> dict:
    from datetime import datetime, timedelta, timezone
    from . import coordination, worker_policy
    worker_policy.check_not_worker()
    until = datetime.now(timezone.utc) + timedelta(hours=hours) if hours else None
    return coordination.hold(resource, reason=reason, until=until, by=by)


@operation
def release_resource(resource: str) -> dict:
    from . import coordination, worker_policy
    worker_policy.check_not_worker()
    if coordination.is_switch(coordination.active_hold(resource)):
        slots = coordination.claim(resource)
        if slots is None:
            raise AtlasError("a model switch is going on; it lifts this hold itself. To end it, cancel its job", "resource_busy")
        for fh in slots:
            coordination.release(fh)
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


@operation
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


@operation
def stage_verification_revoke(profile_id: str, *, cwd: str) -> dict:
    proj, *_ = _verification(profile_id, cwd, need_write=False)
    f = _grant_file(proj["id"], profile_id)
    if not f.exists():
        raise AtlasError("there is no grant to revoke", "not_found")
    return _changes.stage(P(), "verify.revoke", f"Revoke verification grant '{profile_id}' on '{proj['id']}'",
                          [Op("delete", str(f), base=digest_path(f))], meta={"project": proj["id"], "profile": profile_id})


@operation
def run_verified(agent: str, task: str, *, cwd: str, profile_id: str, max_repairs: int = 0, caller: str | None = None,
                 provider: str | None = None, model: str | None = None, timeout: int | None = None,
                 client_ref: str | None = None, build_held: bool = False, skills: list[str] | None = None,
                 queue: float | None = None, priority: str | None = None, assignment: str | None = None,
                 resume: str | None = None, reconciled: bool = False) -> dict:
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
    numbers = _itertools.count(len(verify_loop.read_loop(P().state, resume)["attempts"]) if resume else 0)
    options = {"provider": provider, "model": model, "timeout": timeout, "client_ref": client_ref, "skills": skills, "queue": queue, "priority": priority}

    def _jobs(loop_id):
        from . import runner
        return [runner.liveness(P(), r) for f in P().jobs.glob("j_*.json") if (r := _read_json(f)) and r.get("contribution_parent") == loop_id]
    lock = coordination.lock_project(Path(proj["root"]), label=f"verified loop {profile_id}", owner=str(P().root))
    if lock is None:
        raise AtlasError(f"another run is writing in project '{proj['id']}'; retry later", "project_busy")

    def _run(agent_, brief, **kw):
        from . import runner
        return runner.start(P(), agent=agent_, task=brief, cwd=kw["cwd"], caller=kw.get("caller"), readonly=False, wait=True,
                            provider=provider, model=model, timeout=timeout, project_lock=lock, skills=skills, contribution_parent=kw["loop_id"],
                            queue_seconds=queue, priority=priority, assignment=assignment,
                            client_ref=f"{client_ref}.{next(numbers)}" if client_ref else None)
    try:
        return verify_loop.run_loop(P().state, agent=agent, task=task, cwd=cwd, project_id=proj["id"],
                                    project_root=proj["root"], profile_id=profile_id, profile=prof,
                                    run_fn=_run, max_repairs=max_repairs, caller=caller, verify_fn=_verify, assignment=assignment,
                                    resume_loop_id=resume, jobs_fn=_jobs, reconciled=reconciled, options=options)
    finally:
        coordination.unlock_project(lock)


@operation
def resume_verified(loop_id: str, *, reconciled: bool = False, caller: str | None = None, queue: float | None = None) -> dict:
    """Go on with an interrupted verified run: the same task, folder, profile, worker and the rest of its budget. An attempt that was
    running is settled from its job record. If that cannot tell what it did, nothing runs until `reconciled` says that somebody looked."""
    from . import verify_loop
    rec = verify_loop.read_loop(P().state, loop_id)
    if not rec.get("task"):
        raise AtlasError(f"loop {loop_id} was made by an older version and did not keep its task; start a new run", "invalid")
    if rec.get("stop_reason") in verify_loop.TERMINAL_STOPS:
        raise AtlasError(f"loop {loop_id} is finished ({rec['stop_reason']}); start a new run", "finished")
    o = {**(rec.get("options") or {}), **({"queue": queue} if queue is not None else {})}
    return run_verified(rec["agent"], rec["task"], cwd=rec["cwd"], profile_id=rec["profile"], caller=caller or rec.get("caller"),
                        assignment=rec.get("assignment"), resume=loop_id, reconciled=reconciled, **o)


@operation
def verified_runs(limit: int = 20) -> list[dict]:
    from . import verify_loop
    return verify_loop.list_loops(P().state, limit)


@operation
def qa(scenario_id: str) -> dict:
    """Run one registered standalone-player QA scenario (host-side, real OS input)."""
    from . import qa_player
    return qa_player.run_scenario(P().state, P().config, scenario_id)


@operation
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


# ------------------------------------------------------------------ upgrades

@operation
def upgrade_check(channel: str | None = None, version: str | None = None,
                  allow_major: bool = False, retry_failed: bool = False) -> dict:
    """Read-only check for published Atlas releases matching the selected channel."""
    from . import upgrade
    return upgrade.check_for_updates(
        AtlasPaths.from_env(), channel=channel, version=version,
        allow_major=allow_major, retry_failed=retry_failed,
    )


@operation
def upgrade_dry_run(channel: str | None = None, version: str | None = None,
                    allow_major: bool = False, retry_failed: bool = False) -> dict:
    """Read-only pre-flight check and ordered plan for upgrading Atlas."""
    from . import upgrade
    return upgrade.dry_run_upgrade(
        AtlasPaths.from_env(), channel=channel, version=version,
        allow_major=allow_major, retry_failed=retry_failed,
    )


@operation
def upgrade_auto_status() -> dict:
    """Read-only status of automatic upgrade settings, grant validity and blockers (no network)."""
    from . import upgrade
    return upgrade.auto_status(AtlasPaths.from_env())


@operation
def upgrade_auto_plan(system: str | None = None, interval_hours: int | None = None) -> dict:
    """Return the OS-native timer plan for automatic upgrade checks (writes nothing)."""
    from . import upgrade
    return upgrade.auto_schedule(AtlasPaths.from_env(), system=system, interval_hours=interval_hours)


@operation
def stage_upgrade_auto_enable(channel: str = "stable", interval_hours: int = 6,
                              auto_apply: bool = False) -> dict:
    """Stage owner-approved enablement of automatic upgrade checks."""
    from . import upgrade
    return upgrade.stage_auto_enable(
        P(), channel=channel, interval_hours=interval_hours, auto_apply=auto_apply,
    )


@operation
def upgrade_auto_disable(unregister_service: bool = True) -> dict:
    """Disable automatic upgrades, revoke the owner grant and remove the updater timer."""
    from . import upgrade
    return upgrade.disable_auto(P(), unregister_service=unregister_service)


@operation
def upgrade_auto_tick() -> dict:
    """Run one scheduled automatic upgrade check tick (no network if disabled)."""
    from . import upgrade
    return upgrade.run_auto_tick(P())


@operation
def upgrade_run(channel: str | None = None, version: str | None = None,
                allow_major: bool = False, retry_failed: bool = False,
                owner_channel: str | None = None, reviewed_version: str | None = None) -> dict:
    """Run the upgrade lifecycle. Requires owner_channel in ('cli-tty', 'gui') and reviewed_version matching the target."""
    from . import upgrade, upgrade_versions
    p = AtlasPaths.from_env()
    if owner_channel not in ("cli-tty", "gui"):
        raise AtlasError("activating an upgrade changes what every harness runs: run `atlas upgrade` in an interactive terminal", "approval_required")

    def confirm(rid: str) -> bool:
        if not reviewed_version:
            return False
        try:
            want = upgrade_versions.normalize_version(reviewed_version)
        except upgrade_versions.DiscoveryError:
            return False
        return rid.startswith(f"{want}-")

    return upgrade.perform_upgrade(
        p, channel=channel, version=version, allow_major=allow_major,
        retry_failed=retry_failed, confirm_activation=confirm,
    )


@operation
def upgrade_active_id() -> dict:
    """Return the active managed release id and installation info (no network)."""
    from . import upgrade
    return upgrade.detect_installation(AtlasPaths.from_env())


@operation
def upgrade_rollback(owner_channel: str | None = None, reviewed_id: str | None = None) -> dict:
    """Roll back to the previous managed release. Requires owner_channel in ('cli-tty', 'gui')."""
    from . import upgrade
    p = AtlasPaths.from_env()
    if owner_channel not in ("cli-tty", "gui"):
        raise AtlasError("rolling back changes what every harness runs: run `atlas upgrade --rollback` in an interactive terminal", "approval_required")

    def confirm(rid: str) -> bool:
        return reviewed_id == rid

    return upgrade.rollback_upgrade(p, confirm_rollback=confirm)


@operation
def upgrade_recover() -> dict:
    """Recover from an interrupted upgrade transaction and clean leftover staging folders."""
    from . import upgrade
    return upgrade.recover_upgrade(AtlasPaths.from_env())
