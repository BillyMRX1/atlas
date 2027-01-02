"""atlas — command line front door. Every command is a thin call into atlas_core.api."""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from . import api
from .errors import AtlasError, missing_part
from .paths import AtlasPaths, PathError, use_home
from .redact import visible

JSON = False


def out(data: Any, human: str | None = None) -> None:
    if JSON or human is None:
        print(json.dumps(data, indent=2, sort_keys=False, default=str))
    else:
        say(human)


def say(text: object = "", **kw) -> None:
    """Every line for a person goes through here: text from files, models and tools must not control the terminal."""
    print(visible(text), **kw)


def table(rows: list[dict], cols: list[str]) -> str:
    if not rows:
        return "(none)"
    w = {c: max(len(c), *(len(str(r.get(c, ""))) for r in rows)) for c in cols}
    w = {c: v if c in ("path", cols[-1]) else min(v, 60) for c, v in w.items()}      # a cut path or explanation is useless
    line = "  ".join(c.upper().ljust(w[c]) for c in cols).rstrip()
    body = ["  ".join(str(r.get(c, ""))[: w[c]].ljust(w[c]) for c in cols).rstrip() for r in rows]
    return "\n".join([line, *body])


def is_tty() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def detect_caller(explicit: str | None) -> tuple[str | None, str]:
    if explicit:
        return explicit, "flag"
    if os.environ.get("ATLAS_CALLER"):
        return os.environ["ATLAS_CALLER"], "env:ATLAS_CALLER"
    return None, "unknown"


# ------------------------------------------------------------------ changes

def show_plan(plan: dict, with_diff: bool = True) -> None:
    if JSON:
        return out(plan)
    if not plan.get("id"):
        say(f"{plan['title']} [{plan['status']}]")
        if plan.get("message"):
            say(plan["message"])
        for item in plan.get("conflicts", []):
            say(f"Conflict: {item['path']} — {item['reason']}")
        return
    say(f"Staged change {plan['id']}: {plan['title']}  [{plan['status']}]")
    for f in plan["files"]:
        say(f"  {f['op']:9} {f['path']}" + (f"   # {f['note']}" if f.get("note") else ""))
    if plan.get("approval_reasons"):
        say("Requires owner approval:")
        for r in plan["approval_reasons"]:
            say(f"  - {r}")
    if plan.get("reload"):
        say("Reload: " + "; ".join(plan["reload"]))
    if with_diff:
        pv = api.preview_change(plan["id"], None)
        if pv["stale"]:
            say(f"WARNING stale: {pv['stale_paths']}")
        if pv["diff"]:
            say("--- diff (secrets masked) ---")
            say(pv["diff"].rstrip())
    say(f"Apply: {api.P().command('changes apply ' + plan['id'])}   Discard: {api.P().command('changes discard ' + plan['id'])}")


def apply_plan(change_id: str, assume_yes: bool = False) -> dict:
    """Owner channel = interactive terminal confirmation bound to the plan id."""
    pv = api.preview_change(change_id, None)
    if pv["requires_owner_approval"]:
        if not is_tty():
            raise AtlasError(f"this change needs owner approval: run `{api.P().command('changes apply ' + change_id)}` yourself in an interactive terminal, or use the GUI", "approval_required")
        show_plan(pv, with_diff=True)
        code = change_id[:6]
        ans = input(f"Type '{code}' to approve and apply (anything else cancels): ").strip()
        if ans != code:
            raise AtlasError("not approved; nothing changed", "cancelled")
        return api.apply_change(change_id, channel="cli-tty", reviewed_id=change_id)
    if not assume_yes and is_tty():
        show_plan(pv, with_diff=True)
        if input("Apply? [y/N] ").strip().lower() != "y":
            raise AtlasError("cancelled; nothing changed", "cancelled")
    elif not JSON:
        show_plan(pv, with_diff=False)
    return api.apply_change(change_id, channel="cli", reviewed_id=change_id)


def finish(plan: dict, apply_now: bool, yes: bool) -> None:
    if apply_now and plan.get("id"):
        res = apply_plan(plan["id"], assume_yes=yes)
        out(res, f"Applied {res['id']} ({res['title']}); backup {res['backup']}")
    else:
        show_plan(plan)


# ------------------------------------------------------------------ commands

def cmd_status(a):
    s = api.status()
    if JSON:
        return out(s)
    say(f"Atlas root: {s['atlas_root']}")
    say(f"Skills: {s['skills']['total']} ({s['skills']['invalid']} invalid, {s['skills']['disabled']} disabled)")
    say(f"MCP servers: {s['mcp_servers']}   Tools: {s['tools']}")
    say("Agents: " + ", ".join(f"{k}={v}" for k, v in s["agents"].items() if v) or "Agents: none")
    say(f"Pending changes: {s['pending_changes']}   Global default model: none (inherit)")
    provs = s.get("providers") or {}
    if provs and "error" not in provs:
        auth = s.get("delegatable_providers") or []
        say("Providers: " + ", ".join(f"{k}({'delegatable' if k in auth else 'not delegation_authorized'})" for k in sorted(provs)))
    elif provs:
        say(f"Providers: {provs['error']}")
    hint = s.get("contribution_hint")
    if hint:
        say(hint)
    h = s.get("harnesses")
    if isinstance(h, dict) and "error" not in h:
        for hid, info in h.items():
            say(f"  {hid:12} {info}")


def cmd_version(a):
    from . import INTERFACE, __version__
    from .paths import PACKAGED, REPO_ROOT
    kind = "package" if PACKAGED else "release" if (REPO_ROOT / "RELEASE.json").is_file() else "source checkout"
    out({"version": __version__, "interface": INTERFACE, "installed_as": kind, "location": str(REPO_ROOT)}, f"atlas {__version__} ({kind})")


def cmd_doctor(a):
    checks = api.system_checks()
    if a.system:
        out(checks, table(checks, ["state", "check", "detail"]))
        if any(c["state"] == "problem" for c in checks):
            sys.exit(4)
        return
    if JSON:
        return out(api.harnesses())             # the harness rows only; `doctor --system` gives the rest
    say(table(checks, ["state", "check"]).splitlines()[0].replace("CHECK", "CHECK / DETAIL"))
    for c in checks:
        say(f"{c['state']:8} {c['check']}: {c['detail']}")
    if any(c["check"] == "home" and c["state"] == "problem" for c in checks):
        sys.exit(4)
    say("\nHarnesses")
    rows = api.harnesses()
    for h in rows:
        say(f"{h.get('id'):12} detected={h.get('detected')} version={h.get('version') or '-'} verified={h.get('verified')}")
        for comp, st in (h.get("components") or {}).items():
            say(f"    {comp:13} {st.get('status') if isinstance(st, dict) else st}")
        for i in h.get("issues") or []:
            say(f"    ! {i}")
        if h.get("reload_required"):
            say(f"    reload: {h['reload_required']}")


def cmd_install(a):
    if a.cmd == "sync" and not (a.all or a.harness or a.component):
        plan = api.stage_sync()
    else:
        plan = api.stage_install(None if a.all or not a.harness else a.harness, a.component or None)
    if a.dry_run:
        show_plan(plan)
        if not JSON and not plan.get("files"):
            say("Nothing to change.")
        if plan.get("id"):
            api.discard_change(plan["id"])
        if not JSON:
            say("(dry run: no harness configuration changed)")
        return
    finish(plan, a.apply, a.yes)


def cmd_uninstall(a):
    plan = api.stage_uninstall(a.harness or None)
    if a.dry_run:
        show_plan(plan)
        if plan.get("id"):
            api.discard_change(plan["id"])
        if not JSON:
            say("(dry run: no harness configuration changed)")
        return
    finish(plan, a.apply, a.yes)


def _named_text(name: str) -> str:
    """A text file that the user named on the command line; `-` is the input. The only place that opens one."""
    try:
        return sys.stdin.read() if name == "-" else Path(name).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError, ValueError) as e:
        why = e.strerror if isinstance(e, OSError) and e.strerror else "it is not UTF-8 text" if isinstance(e, UnicodeDecodeError) else str(e)
        raise AtlasError(f"cannot read {name}: {why}", "invalid") from None


def _named_json(name: str) -> Any:
    try:
        return json.loads(_named_text(name))
    except ValueError as e:
        raise AtlasError(f"{'the input' if name == '-' else name} is not valid JSON: {e}", "invalid") from None


def _named_files(pairs: list[str]) -> dict[str, str]:
    """`--file AGENT.md=./draft.md`, as often as needed."""
    out_ = {}
    for pair in pairs:
        rel, found, src = pair.partition("=")
        if not (rel and found and src):
            raise AtlasError(f"--file takes NAME-IN-THE-DRAFT=FILE, for example AGENT.md=./draft.md; got '{pair}'", "invalid")
        out_[rel] = _named_text(src)
    return out_


def cmd_import(a):
    out(api.import_inventory(a.harness))


def cmd_agents(a):
    sub = a.sub
    if sub == "list":
        rows = api.list_agents(include_drafts=not a.active, only_invokable=a.active)
        if JSON:
            return out(rows)
        if not rows:
            say("No specialist agents in this home yet.\n"
                  f"Create one: {hint('agents create <slug> --name ... --description ...')}")
            return
        say(table(rows, ["slug", "status", "version", "name", "reason"]))
    elif sub == "show":
        out(api.get_agent(a.slug, with_instructions=True))
    elif sub == "create":
        files = None
        name, desc = a.name, a.description
        if a.spec:
            spec = _named_json(a.spec)
            files = spec.get("files")
            name = name or spec.get("name")
            desc = desc or spec.get("description")
        if a.file:
            files = {**(files or {}), **_named_files(a.file)}
        d = api.create_draft(a.slug, name=name, description=desc, files=files,
                             from_agent=a.from_agent, origin=a.origin, overwrite=a.overwrite)
        rep = api.validate_draft(a.slug)
        if JSON:
            out({"draft": d, "validation": rep})
        else:
            say(f"Draft '{a.slug}' at {d['draft_path']} (not discoverable until applied)")
            print_validation(rep)
            say(f"Next: {hint('agents apply ' + a.slug)}   (or edit the draft files and re-validate)" if rep["ok"] else
                  f"Next: correct the draft files, then `{hint('agents validate ' + a.slug)}`")
    elif sub == "draft-files":
        out(api.update_draft(a.slug, _named_files(a.file)))
    elif sub == "validate":
        rep = api.validate_agent(a.slug)
        out(rep) if JSON else print_validation(rep)
        if not rep["ok"]:
            sys.exit(3)
    elif sub == "apply":
        plan = api.stage_agent(a.slug, activate=not a.no_activate, origin=a.origin)
        finish(plan, not a.stage_only, a.yes)
    elif sub in ("enable", "disable", "archive"):
        state = {"enable": "active", "disable": "disabled", "archive": "archived"}[sub]
        finish(api.stage_agent_state(a.slug, state), not a.stage_only, a.yes)
    elif sub == "delete":
        finish(api.stage_agent_delete(a.slug), not a.stage_only, a.yes)
    elif sub == "versions":
        rows = api.agent_versions(a.slug)
        out(rows, table(rows, ["version", "current", "digest"]))
    elif sub == "dependencies":
        rows = api.agent_dependencies(a.slug, a.skill)
        out(rows, table([{**r, **{k: (r[k] or "")[:12] for k in ("approved", "installed")}, "earlier": ", ".join(d[:12] for d in r["earlier"])} for r in rows],
                        ["agent", "skill", "state", "approved", "installed", "earlier"]))
    elif sub == "pin":
        if not (a.slug or a.all or a.skill):
            raise api.AtlasError("name an agent, or use --skill ID (all agents that use it) or --all", "invalid")
        finish(api.stage_agent_pins(a.slug, a.skill, a.to), not a.stage_only, a.yes)
    elif sub == "rollback":
        d = api.draft_from_version(a.slug, a.version)
        rep = api.validate_draft(a.slug)
        say(f"Draft created from v{a.version}; it is re-validated against current policy and its grants must be re-approved.")
        print_validation(rep)
        say(f"Next: {hint('agents apply ' + a.slug)}")
    elif sub == "discard":
        out(api.discard_draft(a.slug))
    elif sub == "load":
        caller, _ = detect_caller(None)
        out(api.load_agent(a.slug, caller=caller, cwd=a.cwd or os.getcwd()))


def print_validation(rep: dict) -> None:
    say(f"Validation: {'PASS' if rep['ok'] else 'FAIL'} ({rep['errors']} errors, {rep['warnings']} warnings)")
    for c in rep["checks"]:
        if c["status"] != "pass":
            say(f"  [{c['status'].upper()}] {c['id']}: {c['message']}" + (f"  → {c['fix']}" if c.get("fix") else ""))


def cmd_skills(a):
    if a.sub == "list":
        rows = api.list_skills()
        out(rows, table(rows, ["id", "kind", "valid", "enabled", "description"]))
    elif a.sub == "show":
        out(api.get_skill(a.id, full=True))
    elif a.sub == "import":
        finish(api.stage_skill_import(a.path, a.id), not a.stage_only, a.yes)
    elif a.sub in ("enable", "disable"):
        finish(api.stage_skill_enabled(a.id, a.sub == "enable"), not a.stage_only, a.yes)
    elif a.sub == "delete":
        finish(api.stage_skill_delete(a.id), not a.stage_only, a.yes)
    if a.sub in ("import", "enable", "disable", "delete") and not a.stage_only and not JSON:
        say(f"Connected tools see this after `{hint('sync --apply')}`.")


def cmd_mcp(a):
    if a.sub == "list":
        rows = api.list_mcp()
        out(rows, table(rows, ["name", "transport", "exposure", "enabled", "description"]))
    elif a.sub == "add":
        spec = _named_json(a.spec)
        finish(api.stage_mcp_upsert(a.name, spec), not a.stage_only, a.yes)
    elif a.sub == "remove":
        finish(api.stage_mcp_remove(a.name), not a.stage_only, a.yes)


def cmd_models(a):
    rows = api.list_models()
    out(rows, table([{**r, "delegated_runs": "accepted" if r["delegation"]["eligible"] else "refused"} for r in rows], ["provider", "model", "status", "locality", "delegated_runs", "live"]) +
        "\nNo global default model: runs inherit the calling harness unless --provider/--model is given.")


def cmd_tools(a):
    rows = api.list_tools()
    out(rows, table(rows, ["id", "effect", "enabled", "description"]))


def cmd_worker_policy(a):
    caller, _ = detect_caller(a.caller)
    if a.sub == "show":
        res = api.get_worker_policy(caller=caller, cwd=a.cwd or os.getcwd())
        eff = res["effective"]
        txt = (f"effective: mode={eff['mode']} source={eff['source']} "
               f"provider={eff.get('provider') or 'inherit'} model={eff.get('model') or 'inherit'} "
               f"on_unavailable={eff.get('on_unavailable', 'refuse')}\n"
               f"sessions: {len(res.get('sessions') or {})}  project overrides: {len(res.get('projects') or {})}\n"
               f"note: {res['native_subagents_note']}")
        out(res, txt)
    elif a.sub == "set":
        pol = {
            "mode": a.mode,
            "provider": a.provider,
            "model": a.model,
            "allowed_workers": a.allow or [],
            "on_unavailable": a.on_unavailable,
        }
        res = api.set_worker_policy(pol, caller=caller, by=caller or "cli")
        p = res["policy"]
        warns = ("\nwarnings: " + "; ".join(res["warnings"])) if res.get("warnings") else ""
        out(res, f"worker policy set ({p['source']}): mode={p['mode']} provider={p.get('provider') or 'inherit'} "
                 f"model={p.get('model') or 'inherit'} on_unavailable={p['on_unavailable']}{warns}")
    elif a.sub == "clear":
        res = api.clear_worker_policy(caller=caller)
        out(res, f"worker policy cleared for '{res['cleared']}' (back to inherit)")


def hint(rest: str) -> str:
    """A command to show: it names the home if it is not the standard one, so that following it changes the right one."""
    return AtlasPaths.from_env().command(rest)


def cmd_init(a):
    r = api.init_home()
    out(r, f"Created an Atlas home at {r['path']}. Nothing is switched on: no provider, project, agent or schedule.\n"
           f"Next: `{hint('doctor')}` checks this machine; `{hint('starter list')}` shows example agents and skills to add.")


def cmd_setup(a):
    """Shows the state; creates a home if there is none; or tries the installation in a throwaway home."""
    if a.report and os.path.lexists(a.report):          # say it now, not after a minute of checks
        raise AtlasError(f"{a.report} exists already; name another file", "exists")
    s = api.setup_state()
    if not (a.plan or a.verify or s["home_ready"]):
        where = s["home"]
        if not a.yes and not is_tty():
            raise AtlasError(f"no Atlas home at {where} yet; add --yes to create it, or --plan to only look", "not_initialized")
        if not a.yes and input(f"Create an Atlas home at {where}? Nothing is switched on in it, and no other tool is changed. [y/N] ").strip().lower() != "y":
            raise AtlasError("cancelled; nothing changed", "cancelled")
        api.init_home()
        s = api.setup_state()
    if a.verify:
        say("Trying this installation in a throwaway home. This can take a minute ...", file=sys.stderr)
        s["verification"] = api.self_check()
    rows = s.get("verification", [])
    if a.report:
        shared = api.setup_state(shareable=True) | ({"verification": api.shareable(rows)} if rows else {})
        _new_file(a.report, json.dumps(shared, indent=2, ensure_ascii=False) + "\n")
    if JSON:
        out(s)
    elif a.verify:
        out(rows, table(rows, ["state", "check", "detail"]))
        count = {k: sum(r["state"] == k for r in rows) for k in ("PASSED", "FAILED", "BLOCKED", "UNSUPPORTED", "NOT TESTED")}
        say("\n" + ", ".join(f"{v} {k.lower()}" for k, v in count.items()))
    else:
        say(f"Atlas {s['version']} on {s['system']} {s['machine']}, Python {s['python']}")
        say(f"Program: {s['installed_at']}\nHome:    {s['home']}" + ("" if s["home_ready"] else " (not created yet)"))
        say("\n" + table(s["features"], ["state", "feature", "detail"]))
        say("\nAI coding tools: " + (", ".join(f"{t['name']} ({'connected' if t['connected'] else 'not connected'})" for t in s["tools"]) or "none found"))
        say("\nNext:\n" + "\n".join(f"  {n}" for n in s["next"]) if s["next"] else "\nNothing left to do.")
    if a.report:
        say(f"Report: {a.report}. Nothing was sent; read it before you share it.", file=sys.stderr)
    return 1 if any(r["state"] == "FAILED" for r in rows) else 4 if s["problems"] else 0


def _new_file(name: str, text: str) -> None:
    """A file that the user named to write to. One that exists is never replaced."""
    try:
        with open(name, "x", encoding="utf-8", newline="\n") as f:
            f.write(text)
    except FileExistsError:
        raise AtlasError(f"{name} exists already; name another file", "exists") from None
    except OSError as e:
        raise AtlasError(f"cannot write {name}: {e.strerror or e}", "invalid") from None


def cmd_starter(a):
    if a.sub == "list":
        rows = api.list_starter()
        return out(rows, table(rows, ["id", "kind", "installed", "description"]) + f"\nAdd one: {hint('starter add <id>')}")
    finish(api.stage_starter(a.id), not a.stage_only, a.yes)


def cmd_resources(a):
    if a.sub == "queue":
        rows = api.resource_queue(a.resource, avg_duration_s=a.avg_duration)
        if JSON:
            return out(rows)
        lines = []
        for r in rows:
            est = f"~{r['estimated_wait_s']}s ({r['estimate_basis']})" if r["estimated_wait_s"] is not None else "unknown"
            lines.append(f"{r['resource']} [{r['state']}] active={len(r['active_holders'])} queued={r['queue_depth']} est_wait={est}")
            for h in r["active_holders"]:
                lines.append(f"  holder slot={h['slot']} pid={h['pid']} project={h.get('project') or '-'} label={h['label']}")
            for w in r["waiting"]:
                lines.append(f"  wait #{w['position']} prio={w['priority']} project={w.get('project') or '-'} waited={w.get('wait_s')}s label={w['label']}")
        return out(rows, "\n".join(lines) if lines else "No active or queued shared resources.")
    if a.sub == "hold":
        r = api.hold_resource(a.resource, reason=a.reason, hours=a.hours, by=detect_caller(None)[0] or "owner")
        return out(r, f"{r['resource']} is reserved until {r['until'] or 'you release it'}: {r['reason']}")
    if a.sub == "release":
        return out(api.release_resource(a.resource))
    if a.sub == "recover":
        return out(api.recover_resource(a.resource))
    if a.sub == "run":
        from . import coordination
        argv = a.command[1:] if a.command[:1] == ["--"] else a.command
        if not argv:
            raise AtlasError("give a command after --", "usage")
        try:
            fh = coordination.wait(a.resource, seconds=a.queue, priority=a.priority, label=os.path.basename(argv[0]), owner="command")
        except coordination.CoordinationError as e:
            raise AtlasError(str(e), e.code) from e
        if fh is None:
            raise AtlasError(f"'{a.resource}' is in use", "resource_busy")
        os.set_inheritable(fh.fileno(), True)          # the command itself now holds the lock, until it exits
        try:
            os.execvp(argv[0], argv)
        except OSError as e:
            raise AtlasError(f"cannot start {argv[0]}: {e.strerror}", "not_found") from e
    rows = [{"resource": r["resource"], "state": r.get("state") or "", "waiting": len(r["waiting"]) or "", "held_for": (r["hold"] or {}).get("reason", ""), "until": (r["hold"] or {}).get("until") or "",
             "in_use": ", ".join(f"{u['label']} (pid {u['pid']})" for u in r["in_use"])} for r in api.resources()]
    out(api.resources(), table(rows, ["resource", "state", "in_use", "waiting", "held_for", "until"]) + "\nOnly Atlas takes part; other programs can join with `" + hint("resources run") + "`.")


def cmd_runtime(a):
    """Installed releases. Works without a home: it only concerns the Atlas code."""
    from . import release
    from .paths import AtlasPaths
    p = AtlasPaths.from_env()

    def owner(what: str, rid: str) -> None:
        from .worker_policy import check_not_worker
        check_not_worker()
        if not is_tty():
            raise AtlasError(f"{what} changes what every harness runs: do it yourself in an interactive terminal", "approval_required")
        code = rid[-6:]
        if input(f"{what} {rid}. Type '{code}' to confirm (anything else cancels): ").strip() != code:
            raise AtlasError("not confirmed; nothing changed", "cancelled")
    try:
        if a.sub == "list":
            rows = release.installed(p)
            return out(rows, table(rows, ["id", "active", "installed_at"]))
        if a.sub == "verify":
            r = release.verify(p, a.id or release.active(p) or "")
            out(r)
            return None if r["ok"] else sys.exit(4)
        if a.sub == "install":
            r = release.install(p, Path(a.repo).expanduser().resolve(), a.ref)
            r.pop("files", None)
            return out(r, f"Installed {r['id']} (not active). Next: {hint('runtime activate ' + r['id'])}")
        if a.sub == "activate":
            owner("Activate release", a.id)
            r = release.activate(p, a.id)
        elif a.sub == "rollback":
            owner("Roll back from release", release.active(p) or "none")
            r = release.rollback(p)
        else:
            release.remove(p, a.id)
            r = {"removed": a.id}
        out(r)
    except release.ReleaseError as e:
        raise AtlasError(str(e), e.code) from e


def cmd_policy(a):
    if a.sub == "approve":
        return finish(api.stage_policy_approval(), not a.stage_only, a.yes)
    r = api.policy_status()
    out(r if JSON else r["effective"])
    if r["ignored_loosenings"] and not JSON:
        say(f"IGNORED, looser than the shipped limits and not approved: {', '.join(r['ignored_loosenings'])}. Approve with: {hint('policy approve')}")


def cmd_projects(a):
    caller, _ = detect_caller(None)
    who = f"{caller or 'owner'} via cli"
    if a.sub == "list":
        r = api.list_projects()
        out(r, table(r["projects"], ["id", "access", "workers", "approval", "path"]) +
            ("" if r["baseline"] else f"\nNo approved baseline yet: direct edits are not detected. Run: {hint('projects baseline')}"))
    elif a.sub == "history":
        rows = api.project_history(a.id)
        out(rows, table([{**r, "change": f"{(r.get('previous') or {}).get('access', '-')} -> {(r.get('new') or {}).get('access', 'removed')}"}
                         for r in rows], ["requested_at", "project", "change", "requested_by", "decision", "approved_via", "reason"]))
    elif a.sub == "set":
        wp = None
        if a.local_only or a.worker:
            provider, _, model = (a.worker or "").partition(":")
            wp = {"mode": "fixed_worker", "provider": provider, "model": model or None, "on_unavailable": a.on_unavailable} if a.worker \
                else {"mode": "local_only", "on_unavailable": a.on_unavailable}
        path = a.path if a.path is None or a.path == "~" or a.path.startswith("~/") else os.path.abspath(a.path)
        finish(api.stage_project(a.id, path=path, access=a.access, worker_policy=wp, agents=a.agent, reason=a.reason,
                                 requested_by=who), not a.stage_only, a.yes)
    elif a.sub == "remove":
        finish(api.stage_project_remove(a.id, reason=a.reason, requested_by=who), not a.stage_only, a.yes)
    elif a.sub == "baseline":
        finish(api.stage_project_baseline(), not a.stage_only, a.yes)


def cmd_resolve(a):
    caller, src = detect_caller(a.caller)
    r = api.resolve(agent=a.agent, provider=a.provider, model=a.model, caller=caller, mode=a.mode, cwd=a.cwd or os.getcwd())
    r.setdefault("caller_source", src)
    out(r)


def cmd_run(a):
    caller, src = detect_caller(a.caller)
    if a.resume:
        if a.agent or a.task or a.task_file or a.verify or a.write:
            raise AtlasError("--resume goes on with the recorded agent, task, folder and profile; give only the loop id, --reconciled and --queue", "usage")
        result = api.resume_verified(a.resume, reconciled=a.reconciled, caller=a.caller, queue=a.queue)
        out(result)
        return 0 if (result.get("verdict") or {}).get("profile_passed") else 1
    if a.reconciled:
        raise AtlasError("--reconciled belongs to --resume", "usage")
    task = _named_text(a.task_file) if a.task_file else a.task
    if not task:
        raise AtlasError("give --task or --task-file", "usage")
    skills = None if a.skills is None else [s.strip() for s in a.skills.split(",") if s.strip()]
    if getattr(a, "verify", None):
        if a.reference or a.no_tools or a.discard_trace:
            raise AtlasError("--reference, --no-tools and --discard-trace do not work with --verify", "usage")
        if not a.write or a.background:
            raise AtlasError("--verify needs --write and runs in the foreground (no --background)", "usage")
        result = api.run_verified(a.agent, task, cwd=a.cwd or os.getcwd(), profile_id=a.verify,
                                    max_repairs=a.max_repairs, caller=caller, provider=a.provider, model=a.model, timeout=a.timeout,
                                    skills=skills, queue=a.queue, priority=a.priority, assignment=a.assignment)
        out(result)
        return 0 if result["verdict"]["profile_passed"] else 1
    res = api.run(a.agent, task, cwd=a.cwd or os.getcwd(), provider=a.provider, model=a.model,
                  caller=caller, readonly=not a.write, wait=not a.background, timeout=a.timeout,
                  reference=a.reference, no_tools=a.no_tools, keep_trace=not a.discard_trace, queue=a.queue, priority=a.priority, skills=skills, assignment=a.assignment)
    if JSON:
        return out(res)
    for k in ("job_id", "status", "provider", "model_requested", "model_observed", "duration_s", "error"):
        if res.get(k) is not None:
            say(f"{k}: {res[k]}")
    if res.get("delivery"):
        say(f"delivery: {res['delivery']['state']}")
    for n in res.get("notes") or []:
        say(f"note: {n}")
    r = res.get("result")
    if isinstance(r, dict):
        if r.get("compact"):
            say("--- result (compact) ---")
            say(r["compact"])
        if r.get("handle"):
            say(f"full output: {hint('result ' + r['handle'])}" + ("  (truncated above)" if r.get("truncated") else ""))
    elif r:
        say("--- result ---")
        say(r)
    if res.get("status") not in ("succeeded", "running", "queued"):
        sys.exit(4)


def cmd_qa_review(a):
    builds = dict(x.split("=", 1) for x in a.build)
    crit = _named_text(a.criterion_file) if a.criterion_file else a.criterion
    caller, _ = detect_caller(a.caller)
    out(api.qa_review(a.scenario, builds, crit, a.cwd or os.getcwd(), agent=a.agent, caller=caller))


def cmd_qa(a):
    out(api.qa(a.scenario))


def cmd_verify(a):
    cwd = a.cwd or os.getcwd()
    if a.request_grant:
        return finish(api.stage_verification_grant(a.profile, cwd=cwd), not a.stage_only, a.yes)
    if a.revoke_grant:
        return finish(api.stage_verification_revoke(a.profile, cwd=cwd), not a.stage_only, a.yes)
    r = api.verify(a.profile, cwd=cwd)
    out(r)
    if r["status"] != "passed":
        sys.exit(4)


def cmd_jobs(a):
    if a.reference:
        return out(api.find_job(a.reference))
    if a.brief and not a.id:
        raise AtlasError("--brief needs a job id", "usage")
    if a.id:
        return out(api.job_brief(a.id) if a.brief else api.job(a.id))
    rows = api.list_jobs(a.limit)
    out(rows, table(rows, ["id", "status", "provider", "agent", "started_at", "duration_s"]))


def cmd_loops(a):
    rows = api.verified_runs(a.limit)
    out(rows, table(rows, ["loop_id", "state", "attempts", "resumable", "agent", "project", "started_at"]))


def cmd_cancel(a):
    out(api.cancel(a.id))


def cmd_result(a):
    r = api.result(a.handle, a.offset, a.limit)
    out(r, r.get("content", ""))


def cmd_changes(a):
    if a.sub == "list":
        rows = api.list_changes(a.status)
        out(rows, table(rows, ["id", "status", "kind", "title", "requires_owner_approval"]))
    elif a.sub == "show":
        show_plan(api.preview_change(a.id))
    elif a.sub == "apply":
        res = apply_plan(a.id, assume_yes=a.yes)
        out(res, f"Applied {res['id']} ({res['title']}); backup {res['backup']}")
    elif a.sub == "discard":
        out(api.discard_change(a.id))
    elif a.sub == "recover":
        if a.native_restored and not is_tty():
            raise AtlasError("native recovery acknowledgement requires an interactive terminal", "approval_required")
        result = api.recover_changes(native_restored=a.native_restored)
        out(result, f"Recovery: {result['status']}" + (f" (backup {result['backup']})" if result.get("backup") else ""))


def cmd_backups(a):
    rows = api.list_backups()
    out(rows, table(rows, ["id", "kind", "title", "created_at"]))


def cmd_rollback(a):
    plan = api.stage_restore(a.backup)
    if plan["meta"].get("conflicts"):
        say("Conflicts (changed after the original apply; will NOT be overwritten): " + ", ".join(plan["meta"]["conflicts"]))
    finish(plan, a.apply, a.yes)


def cmd_handoff(a):
    cwd = a.cwd or os.getcwd()
    if a.sub == "show":
        out(api.handoff_read(cwd))
    elif a.sub == "resume":
        from . import continuity_lease
        caller, _ = detect_caller(None)
        actor = a.by or caller
        sid = continuity_lease.resolve_cli_session_id(actor)
        if a.recover:
            mode = "owner_authorized" if a.recover == "owner" else "expired"
            approved = False
            if mode == "owner_authorized":
                if not is_tty():
                    raise AtlasError("owner-authorized recovery requires an interactive terminal", "approval_required")
                ans = input(f"Recover active planner lease on '{cwd}' to '{actor or 'owner'}'? Type 'RECOVER' to confirm: ").strip()
                if ans != "RECOVER":
                    raise AtlasError("not approved; nothing changed", "cancelled")
                approved = True
            out(api.continuity_recover(cwd, a.base_version, mode=mode, to_harness=a.transfer or actor or "owner",
                                       to_owner_id=a.owner_id, by=actor, reason=a.reason or "", owner_approved=approved))
        elif a.transfer:
            out(api.continuity_transfer(cwd, a.base_version, to_harness=a.transfer, to_owner_id=a.owner_id,
                                        by=actor, owner_id=a.from_owner_id, lease_token=a.lease_token,
                                        reason=a.reason or "", session_id=sid))
        elif a.claim:
            out(api.continuity_claim(cwd, caller=actor, owner_id=a.owner_id,
                                     lease_token=a.lease_token, session_id=sid))
        else:
            out(api.continuity_resume(cwd, caller=actor, owner_id=a.owner_id,
                                      compact=a.compact, provider=a.provider, model=a.model, session_id=sid))
    else:
        try:
            sections = _named_json(a.sections)
        except ValueError as e:
            raise AtlasError(f"sections must be a JSON object: {e}", "bad_json") from e
        caller, _ = detect_caller(None)
        out(api.handoff_update(cwd, a.base_version, sections, by=a.by or caller))


def cmd_checkpoint(a):
    from . import continuity_lease
    cwd = a.cwd or os.getcwd()
    caller, _ = detect_caller(None)
    actor = a.by or caller
    sid = continuity_lease.resolve_cli_session_id(actor)
    if a.verify_task or a.accept_task:
        tid = a.accept_task or a.verify_task
        out(api.continuity_verify(cwd, tid, accept=bool(a.accept_task), by=actor,
                                  base_version=a.base_version, lease_token=a.lease_token,
                                  owner_id=a.owner_id, session_id=sid))
        return
    if a.file is None:
        out(api.continuity_resume(cwd, caller=actor, owner_id=a.owner_id,
                                  compact=a.compact, session_id=sid))
        return
    try:
        data = _named_json(a.file)
    except ValueError as e:
        raise AtlasError(f"checkpoint must be a JSON object: {e}", "bad_json") from e
    out(api.continuity_checkpoint(cwd, 0 if a.base_version is None else a.base_version, data,
                                  by=actor, owner_id=a.owner_id, claim=a.claim,
                                  lease_token=a.lease_token, session_id=sid))


def cmd_activity(a):
    rows = api.events(a.limit, a.kind, a.status)
    out(rows, table(rows, ["ts", "kind", "status", "agent", "provider", "change_id"]))


def cmd_deliverable(a):
    task = _named_json(a.file)
    r = api.verify_deliverable(a.cwd or os.getcwd(), task)
    out(r)
    if not r.get("ok"):
        sys.exit(4)


def cmd_delegation(a):
    plan = _named_json(a.file)
    if a.sub == "plan":
        from . import delegation
        out(delegation.validate_plan(plan))
    else:
        hist = _named_json(a.history) if a.history else None
        out(api.plan_delegation(plan, policy_mode=a.policy_mode, recent_history=hist, drift_threshold=a.drift_threshold))


def cmd_contribution(a):
    if a.sub == "record":
        out(api.record_contribution(a.project, _named_json(a.file)))
    else:
        r = api.contribution_summary(a.project, revision=a.revision)
        if JSON or a.format == "json":
            print(json.dumps({k: v for k, v in r.items() if k not in ("markdown", "cli")}, indent=2, default=str))
        elif a.format == "cli":
            say(r["cli"])
        else:
            say(r["markdown"])


def cmd_review(a):
    r = api.local_review(a.repo, staged=a.staged, base=a.base, expect=a.expect, agent=a.agent, provider=a.provider, model=a.model)
    if JSON:
        out({k: v for k, v in r.items() if k != "markdown"})
    else:
        say(r["markdown"])
    if r.get("up_to_date") is False:
        say("atlas: the change was edited since that review; review it again", file=sys.stderr)
        sys.exit(5)


def cmd_context(a):
    skills = [x.strip() for x in a.skills.split(",") if x.strip()] if a.skills is not None else None
    r = api.preview_delivery(
        a.agent,
        skills=skills,
        max_bytes=a.max_bytes,
        provider=a.provider,
        progressive=not a.no_progressive,
    )
    if JSON or a.format == "json":
        print(json.dumps({k: v for k, v in r.items() if k != "markdown"}, indent=2, default=str))
    else:
        say(r["markdown"])


def cmd_gui(a):
    if not is_tty():
        raise AtlasError(f"the web page can approve changes, so start it yourself in an interactive terminal: {hint('gui')}", "approval_required")
    from . import gui_server  # optional component
    gui_server.serve(port=a.port, open_browser=not a.no_browser)


def _confirm_owner_release(what: str, rid: str) -> bool:
    """Interactive owner TTY confirmation bound to the last 6 characters of a release id."""
    from .worker_policy import check_not_worker
    check_not_worker()
    if not is_tty():
        raise AtlasError(f"{what} changes what every harness runs: do it yourself in an interactive terminal", "approval_required")
    code = rid[-6:]
    return input(f"{what} {rid}. Type '{code}' to confirm (anything else cancels): ").strip() == code


def cmd_upgrade(a):
    """Self-upgrade and automatic update management (also aliased as `atlas update`)."""
    if getattr(a, "auto_sub", None):
        sub = a.auto_sub
        if sub == "status":
            r = api.upgrade_auto_status()
            if JSON:
                return out(r)
            say(f"automatic upgrades: {'enabled' if r['enabled'] else 'disabled'}  "
                f"channel={r['channel']}  interval={r['interval_hours']}h  auto_apply={r['auto_apply']}")
            say(f"grant: {r['grant']['state']}  unattended_ready={r['unattended_ready']}")
            say(f"install method: {r['installation']['method']}  self_upgrade_supported={r['installation']['self_upgrade_supported']}")
            for b in r["unattended_blockers"]:
                say(f"  blocker: {b}")
            if r.get("last_outcome"):
                lo = r["last_outcome"]
                say(f"last outcome: {lo.get('state')} ({lo.get('reason')}) at {lo.get('recorded_at')}")
            if r.get("failed_releases"):
                say(f"suppressed failed releases: {', '.join(sorted(r['failed_releases']))}")
            return
        if sub == "enable":
            plan = api.stage_upgrade_auto_enable(
                channel=a.channel, interval_hours=a.interval_hours, auto_apply=a.auto_apply,
            )
            finish(plan, not a.stage_only, a.yes)
            return
        if sub == "disable":
            r = api.upgrade_auto_disable()
            return out(r, "Automatic upgrades disabled, grant revoked, and updater schedule removed (Atlas and your home are kept).")
        if sub == "plan":
            r = api.upgrade_auto_plan(system=a.system, interval_hours=a.interval_hours)
            if JSON:
                return out(r)
            for n in r["notes"]:
                say(n)
            say(f"\nfile: {r['file']}\n\n{r['content']}")
            if r.get("service_file"):
                say(f"service file: {r['service_file']}\n\n{r['service_content']}")
            say("enable:\n" + "\n".join(f"  {x}" for x in r["enable"]))
            say("disable:\n" + "\n".join(f"  {x}" for x in r["disable"]))
            return
        if sub == "tick":
            r = api.upgrade_auto_tick()
            return out(r)
    if a.check:
        r = api.upgrade_check(channel=a.channel, version=a.target_version, allow_major=a.allow_major, retry_failed=a.retry_failed)
        if JSON:
            return out(r)
        say(f"{r['status']}: {r['reason']}")
        say(f"current: {r['current_version']} ({r['installation']['method']})  channel: {r['channel']}")
        if r.get("trust"):
            pub = r["trust"]["publisher_authenticity"]
            say(f"authenticity: {pub['state']} — {pub['detail']}")
        if r.get("warning"):
            say(f"warning: {r['warning']}")
        return
    if a.dry_run:
        r = api.upgrade_dry_run(channel=a.channel, version=a.target_version, allow_major=a.allow_major, retry_failed=a.retry_failed)
        if JSON:
            return out(r)
        say(f"{r['status']}: {r['reason']}  ready={r['ready']}")
        for b in r["blockers"]:
            say(f"  blocker: {b}")
        for step in r["steps"]:
            say(f"  {step}")
        return
    if a.recover:
        r = api.upgrade_recover()
        return out(r, f"recovery: {r['state']}" + (f" (restored {r['restored_id']})" if r.get("restored_id") else ""))
    if a.rollback:
        inst = api.upgrade_active_id()
        rid = inst.get("active_release_id") or ""
        if not inst.get("self_upgrade_supported"):
            raise AtlasError(f"rollback is supported for managed_runtime installations only (detected: {inst.get('method')})", "unsupported_install_method")
        if not _confirm_owner_release("Roll back from release", rid):
            raise AtlasError("not confirmed; nothing changed", "cancelled")
        r = api.upgrade_rollback(owner_channel="cli-tty", reviewed_id=rid)
        return out(r, f"rolled back to {r['restored_id']} ({r['restored_version']})")
    dry = api.upgrade_dry_run(channel=a.channel, version=a.target_version, allow_major=a.allow_major, retry_failed=a.retry_failed)
    if not dry.get("ready"):
        if JSON:
            return out(dry)
        say(f"{dry['status']}: {dry['reason']}")
        for b in dry["blockers"]:
            say(f"  blocker: {b}")
        return 0 if dry["status"] == "up_to_date" else 2
    sel = dry["selected"]
    target_ver = sel["version"]
    if not _confirm_owner_release("Upgrade to release", sel["tag_name"]):
        raise AtlasError("not confirmed; nothing changed", "cancelled")
    r = api.upgrade_run(
        channel=a.channel, version=target_ver, allow_major=a.allow_major,
        retry_failed=a.retry_failed, owner_channel="cli-tty", reviewed_version=target_ver,
    )
    if JSON:
        return out(r)
    say(f"{r['state']}: {r.get('reason') or r.get('release_id') or target_ver}")


def cmd_discover(a):
    s = api.status()
    out({"harnesses": api.harnesses(), "skills": len(api.list_skills()),
         "agents_invokable": [x["slug"] for x in api.list_agents(include_drafts=False, only_invokable=True)],
         "global_default_model": None, "pending_changes": s["pending_changes"]})


def build() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="atlas", description="Atlas: shared skills, MCP, specialists and safe execution across AI harnesses.")
    from . import __version__
    ap.add_argument("--version", action="version", version=f"atlas {__version__}")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    ap.add_argument("--caller", dest="global_caller", help="calling harness id (claude|codex|antigravity|pi|...); set by Atlas-installed integrations")
    ap.add_argument("--home", dest="atlas_home", help="the Atlas home to use, before $ATLAS_HOME; an absolute path")
    sp = ap.add_subparsers(dest="cmd", required=True)

    def add(name, fn, help_):
        p = sp.add_parser(name, help=help_)
        p.set_defaults(fn=fn)
        return p

    def apply_flags(p):
        p.add_argument("--stage-only", action="store_true", help="stage and show the plan; do not apply")
        p.add_argument("--yes", "-y", action="store_true", help="apply low-risk plans without the y/N prompt")

    add("status", cmd_status, "overview")
    add("discover", cmd_discover, "what Atlas can offer this session (JSON)")
    add("version", cmd_version, "version and how this copy is installed")
    p = add("setup", cmd_setup, "finish an installation: what works here, what is missing, what to do next")
    p.add_argument("--plan", action="store_true", help="only look; change nothing")
    p.add_argument("--verify", action="store_true", help="try this installation in a throwaway home; exit code 1 if something fails")
    p.add_argument("--report", metavar="FILE", help="also write everything to a new file without secrets and private names")
    p.add_argument("--yes", "-y", action="store_true", help="create the home without asking")
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="the same as before the command")
    p = add("doctor", cmd_doctor, "check this machine, the home and each harness")
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="the same as before the command")
    p.add_argument("--system", action="store_true", help="only the machine and home checks; exit code 4 on a problem")
    p = add("install", cmd_install, "plan (and optionally apply) harness integration")
    p.add_argument("harness", nargs="*")
    p.add_argument("--all", action="store_true")
    p.add_argument("--component", action="append", choices=["skills", "mcp", "instructions"])
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--apply", action="store_true", help="apply after review (owner confirmation in a terminal)")
    p.add_argument("--yes", "-y", action="store_true")
    p = add("sync", cmd_install, "re-plan integration for new/changed skills (same as install)")
    p.add_argument("harness", nargs="*")
    p.add_argument("--all", action="store_true")
    p.add_argument("--component", action="append", choices=["skills", "mcp", "instructions"])
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--yes", "-y", action="store_true")
    p = add("uninstall", cmd_uninstall, "remove only Atlas-owned harness entries")
    p.add_argument("harness", nargs="*")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--yes", "-y", action="store_true")
    p = add("import", cmd_import, "list a harness's existing skills/MCP (read-only, no secret values)")
    p.add_argument("harness")

    p = add("agents", cmd_agents, "specialist packages")
    asp = p.add_subparsers(dest="sub", required=True)
    q = asp.add_parser("list", help="your agents"); q.add_argument("--active", action="store_true")
    q = asp.add_parser("show", help="one agent in full"); q.add_argument("slug")
    q = asp.add_parser("create", help="new draft (template, --spec JSON from a harness, or --from-agent)")
    q.add_argument("slug"); q.add_argument("--name"); q.add_argument("--description")
    q.add_argument("--spec", help="JSON file (or - for stdin): {name, description, files:{relpath: text}}")
    q.add_argument("--file", action="append", help="relpath=localfile, e.g. AGENT.md=./draft.md")
    q.add_argument("--from-agent"); q.add_argument("--overwrite", action="store_true")
    q.add_argument("--origin", default="cli")
    q = asp.add_parser("draft-files", help="replace files of a draft"); q.add_argument("slug"); q.add_argument("--file", action="append", required=True)
    q = asp.add_parser("validate", help="check a draft or an agent"); q.add_argument("slug")
    q = asp.add_parser("apply", help="stage, review and commit a draft"); q.add_argument("slug")
    q.add_argument("--no-activate", action="store_true"); q.add_argument("--origin", default="cli"); apply_flags(q)
    for s in ("enable", "disable", "archive", "delete"):
        q = asp.add_parser(s); q.add_argument("slug"); apply_flags(q)
    q = asp.add_parser("dependencies", help="which content of the shared skills is approved for your agents, and what changed since")
    q.add_argument("slug", nargs="*"); q.add_argument("--skill", help="only this shared skill: shows every agent that uses it")
    q = asp.add_parser("pin", help="approve the installed content of shared skills for agents, or go back to an earlier approved one")
    q.add_argument("slug", nargs="*"); q.add_argument("--all", action="store_true"); q.add_argument("--skill", help="only this shared skill")
    q.add_argument("--to", metavar="FINGERPRINT", help="with --skill: an earlier approved version (see `agents dependencies`)"); apply_flags(q)
    q = asp.add_parser("versions", help="stored versions"); q.add_argument("slug")
    q = asp.add_parser("rollback", help="make a draft from a stored version"); q.add_argument("slug"); q.add_argument("version", type=int)
    q = asp.add_parser("discard", help="discard a draft"); q.add_argument("slug")
    q = asp.add_parser("load", help="return instructions for in-session use (no worker)"); q.add_argument("slug")
    q.add_argument("--cwd", help="project directory, for attribution only (default: current directory)")

    p = add("starter", cmd_starter, "optional example agents and skills that ship with Atlas; none is installed by itself")
    stp = p.add_subparsers(dest="sub", required=True)
    stp.add_parser("list", help="what ships with Atlas")
    q = stp.add_parser("add", help="copy one into your home, where it is yours to change"); q.add_argument("id"); apply_flags(q)

    p = add("skills", cmd_skills, "shared skills")
    ssp = p.add_subparsers(dest="sub", required=True)
    ssp.add_parser("list", help="your skills")
    q = ssp.add_parser("show", help="one skill in full"); q.add_argument("id")
    q = ssp.add_parser("import", help="copy a skill folder into your home"); q.add_argument("path"); q.add_argument("--id"); apply_flags(q)
    for s, h in (("enable", "offer a disabled skill again"), ("disable", "keep a skill but stop offering it"), ("delete", "remove a skill (backed up)")):
        q = ssp.add_parser(s, help=h); q.add_argument("id"); apply_flags(q)

    p = add("mcp", cmd_mcp, "MCP registry")
    msp = p.add_subparsers(dest="sub", required=True)
    msp.add_parser("list", help="registered servers")
    q = msp.add_parser("add", help="register or replace a server"); q.add_argument("name"); q.add_argument("spec", help="JSON file or -"); apply_flags(q)
    q = msp.add_parser("remove", help="remove a server"); q.add_argument("name"); apply_flags(q)

    add("models", cmd_models, "providers and models (no global default)")
    add("tools", cmd_tools, "deterministic tool registry")
    p = add("resolve", cmd_resolve, "show how provider/model would be resolved")
    p.add_argument("--agent"); p.add_argument("--provider"); p.add_argument("--model"); p.add_argument("--caller")
    p.add_argument("--cwd"); p.add_argument("--mode", default="run", choices=["run", "load"])
    p = add("worker-policy", cmd_worker_policy, "view or configure session worker execution policy")
    wsp = p.add_subparsers(dest="sub", required=True)
    q = wsp.add_parser("show", help="the policy in force"); q.add_argument("--caller"); q.add_argument("--cwd")
    q = wsp.add_parser("set"); q.add_argument("mode", choices=["inherit", "local_only", "fixed_worker", "approved_pool", "direct_only"])
    q.add_argument("--provider"); q.add_argument("--model"); q.add_argument("--caller")
    q.add_argument("--allow", action="append", help="approved pool worker (provider or provider:model); repeatable")
    q.add_argument("--on-unavailable", default="refuse", choices=["refuse", "ask_leader", "direct_leader"])
    q = wsp.add_parser("clear", help="remove the session policy"); q.add_argument("--caller")
    add("init", cmd_init, "create an empty Atlas home at --home, $ATLAS_HOME or ~/.atlas")
    p = add("resources", cmd_resources, "model server, GPU and build slots shared by all Atlas homes on this Mac")
    rsp = p.add_subparsers(dest="sub", required=True)
    rsp.add_parser("status", help="locks and holds")
    q = rsp.add_parser("queue", help="show active holders, waiting queue, and wait estimate for shared resources")
    q.add_argument("resource", nargs="?")
    q.add_argument("--avg-duration", type=float, help="empirical average job duration (seconds) for wait estimate")
    q = rsp.add_parser("hold", help="keep Atlas away, for example during a benchmark"); q.add_argument("resource")
    q.add_argument("--reason", required=True); q.add_argument("--hours", type=float)
    q = rsp.add_parser("release", help="end a hold"); q.add_argument("resource")
    q = rsp.add_parser("recover", help="finish an interrupted model switch: the main server runs again, the leftover hold is lifted"); q.add_argument("resource")
    q = rsp.add_parser("run", help="run any command while holding a resource: atlas resources run gpu -- <command>"); q.add_argument("--queue", type=float, default=0, metavar="SECONDS", help="wait this long for a turn"); q.add_argument("--priority", default="normal", choices=["interactive", "scheduled", "normal", "background"])
    q.add_argument("resource"); q.add_argument("command", nargs=argparse.REMAINDER)
    p = add("runtime", cmd_runtime, "installed Atlas releases: install, activate, verify, roll back")
    vsp = p.add_subparsers(dest="sub", required=True)
    vsp.add_parser("list", help="installed releases")
    q = vsp.add_parser("install", help="install a committed version; uncommitted files are never included"); q.add_argument("repo")
    q.add_argument("--ref", default="HEAD")
    q = vsp.add_parser("verify", help="check every file of a release"); q.add_argument("id", nargs="?")
    q = vsp.add_parser("activate", help="make a release the current one"); q.add_argument("id")
    vsp.add_parser("rollback", help="go back to the previous release")
    q = vsp.add_parser("remove", help="delete an inactive release"); q.add_argument("id")
    up = add("upgrade", cmd_upgrade, "check, stage, verify, roll back and manage Atlas upgrades")
    up.add_argument("--check", action="store_true", help="only check for published releases")
    up.add_argument("--dry-run", action="store_true", help="run pre-flight checks and print the 14-step plan")
    up.add_argument("--version", dest="target_version", metavar="VERSION", help="target release version (e.g. 0.5.0a3 or v0.5.0-alpha.3)")
    up.add_argument("--channel", choices=["stable", "preview"], help="release channel (default: configured policy, shipped default stable)")
    up.add_argument("--rollback", action="store_true", help="roll back to the previous managed release")
    up.add_argument("--recover", action="store_true", help="recover an interrupted upgrade transaction")
    up.add_argument("--retry-failed", action="store_true", help="explicitly retry a release that previously failed health checks")
    up.add_argument("--allow-major", action="store_true", help="allow upgrading across a major version boundary")
    up.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="the same as before the command")
    ausp = up.add_subparsers(dest="auto_root")
    auto_p = ausp.add_parser("auto", help="manage optional automatic upgrade checks")
    auto_p.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    asp_up = auto_p.add_subparsers(dest="auto_sub", required=True)
    q = asp_up.add_parser("enable", help="stage owner-approved automatic upgrade checks")
    q.add_argument("--channel", choices=["stable", "preview"], default="stable")
    q.add_argument("--interval-hours", type=int, default=6)
    q.add_argument("--auto-apply", action="store_true", help="also authorize unattended activation once cryptographic release authenticity exists")
    q.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    apply_flags(q)
    q = asp_up.add_parser("disable", help="disable automatic upgrades, revoke grant and remove updater timer")
    q.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    q = asp_up.add_parser("status", help="show automatic upgrade policy, grant state and blockers (no network)")
    q.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    q = asp_up.add_parser("plan", help="print the OS-native timer plan without registering it")
    q.add_argument("--system", choices=["macos", "linux", "windows"])
    q.add_argument("--interval-hours", type=int)
    q.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    q = asp_up.add_parser("tick", help="run one scheduled check tick (no network if disabled)")
    q.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    up2 = add("update", cmd_upgrade, "alias for `atlas upgrade`")
    up2.add_argument("--check", action="store_true", help="only check for published releases")
    up2.add_argument("--dry-run", action="store_true", help="run pre-flight checks and print the 14-step plan")
    up2.add_argument("--version", dest="target_version", metavar="VERSION", help="target release version (e.g. 0.5.0a3 or v0.5.0-alpha.3)")
    up2.add_argument("--channel", choices=["stable", "preview"], help="release channel (default: configured policy, shipped default stable)")
    up2.add_argument("--rollback", action="store_true", help="roll back to the previous managed release")
    up2.add_argument("--recover", action="store_true", help="recover an interrupted upgrade transaction")
    up2.add_argument("--retry-failed", action="store_true", help="explicitly retry a release that previously failed health checks")
    up2.add_argument("--allow-major", action="store_true", help="allow upgrading across a major version boundary")
    up2.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="the same as before the command")
    ausp2 = up2.add_subparsers(dest="auto_root")
    auto_p2 = ausp2.add_parser("auto", help="manage optional automatic upgrade checks")
    auto_p2.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    asp_up2 = auto_p2.add_subparsers(dest="auto_sub", required=True)
    q = asp_up2.add_parser("enable", help="stage owner-approved automatic upgrade checks")
    q.add_argument("--channel", choices=["stable", "preview"], default="stable")
    q.add_argument("--interval-hours", type=int, default=6)
    q.add_argument("--auto-apply", action="store_true", help="also authorize unattended activation once cryptographic release authenticity exists")
    q.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    apply_flags(q)
    q = asp_up2.add_parser("disable", help="disable automatic upgrades, revoke grant and remove updater timer")
    q.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    q = asp_up2.add_parser("status", help="show automatic upgrade policy, grant state and blockers (no network)")
    q.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    q = asp_up2.add_parser("plan", help="print the OS-native timer plan without registering it")
    q.add_argument("--system", choices=["macos", "linux", "windows"])
    q.add_argument("--interval-hours", type=int)
    q.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    q = asp_up2.add_parser("tick", help="run one scheduled check tick (no network if disabled)")
    q.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    p = add("policy", cmd_policy, "effective limits; approve looser values in this home's policy")
    osp = p.add_subparsers(dest="sub", required=True)
    osp.add_parser("show", help="the limits in force")
    apply_flags(osp.add_parser("approve", help="approve looser values in your policy.yaml"))
    p = add("projects", cmd_projects, "project permissions: list, change with approval, audit history")
    psp = p.add_subparsers(dest="sub", required=True)
    psp.add_parser("list", help="registered folders and their access")
    q = psp.add_parser("history", help="who asked for what, and why"); q.add_argument("id", nargs="?")
    q = psp.add_parser("set", help="register a project or change its permissions"); q.add_argument("id")
    q.add_argument("--path"); q.add_argument("--access", choices=["never", "read_only", "write"])
    w = q.add_mutually_exclusive_group()
    w.add_argument("--worker", help="only this worker: provider:model"); w.add_argument("--local-only", action="store_true")
    q.add_argument("--on-unavailable", default="refuse", choices=["refuse", "ask_leader", "direct_leader"])
    q.add_argument("--agent", action="append", help="allow only these agents; repeatable")
    q.add_argument("--reason", required=True); apply_flags(q)
    q = psp.add_parser("remove", help="unregister a folder (its files stay)"); q.add_argument("id"); q.add_argument("--reason", required=True); apply_flags(q)
    q = psp.add_parser("baseline", help="approve the current file; later direct edits that widen access are refused"); apply_flags(q)
    p = add("run", cmd_run, "delegate a task to an isolated worker")
    p.add_argument("agent", nargs="?"); p.add_argument("--task"); p.add_argument("--task-file")
    p.add_argument("--provider"); p.add_argument("--model"); p.add_argument("--caller")
    p.add_argument("--cwd"); p.add_argument("--write", action="store_true", help="allow workspace writes (if agent+project permit)")
    p.add_argument("--background", action="store_true"); p.add_argument("--timeout", type=int)
    p.add_argument("--queue", type=float, metavar="SECONDS", help="wait this long for a busy local model (default: the home's policy; without one, not at all)")
    p.add_argument("--priority", choices=["interactive", "scheduled", "normal", "background"], help="who goes first when several wait")
    p.add_argument("--reference", help="your own id for this job; find it again with: atlas jobs --reference")
    p.add_argument("--skills", metavar="A,B", help="only these skills of the agent, plus its required ones (default: all; '' for the required ones alone); a/references/x.md: skill a with only this extra file")
    p.add_argument("--no-tools", action="store_true", help="the worker can only answer, not read or run anything (Pi workers)")
    p.add_argument("--discard-trace", action="store_true", help="keep only the answer, not the worker's raw output")
    p.add_argument("--verify", metavar="PROFILE", help="opt-in: verify with a registered profile and repair on failure")
    p.add_argument("--assignment", help="pre-registered contribution task ID for this deliverable")
    p.add_argument("--max-repairs", type=int, default=0, help="opt in only for replay-safe local edits, never external actions (max 3)")
    p.add_argument("--resume", metavar="LOOP", help="go on with an interrupted --verify run, within what is left of its budget; see: atlas loops")
    p.add_argument("--reconciled", action="store_true", help="with --resume: you looked at what the interrupted worker did")
    p = add("loops", cmd_loops, "runs with --verify, and which can be resumed")
    p.add_argument("--limit", type=int, default=20)
    p = add("verify", cmd_verify, "run a registered verification profile (no worker)")
    p.add_argument("profile"); p.add_argument("--cwd")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--request-grant", action="store_true", help="ask the owner to allow the wider capabilities this profile needs")
    g.add_argument("--revoke-grant", action="store_true"); apply_flags(p)
    p = add("qa", cmd_qa, "run a registered standalone-player QA scenario (experimental)")
    p.add_argument("scenario")
    p = add("qa-review", cmd_qa_review, "run a scenario per build and have a fresh QA agent adjudicate (experimental)")
    p.add_argument("scenario"); p.add_argument("--build", action="append", required=True, help="LABEL=registered_build_id")
    p.add_argument("--criterion"); p.add_argument("--criterion-file"); p.add_argument("--cwd")
    p.add_argument("--agent", required=True, help="an active agent of yours that judges the evidence"); p.add_argument("--caller")
    p = add("jobs", cmd_jobs, "delegated jobs"); p.add_argument("id", nargs="?"); p.add_argument("--limit", type=int, default=50)
    p.add_argument("--reference", help="the job started with this --reference")
    p.add_argument("--brief", action="store_true", help="with an id: outcome, risks and where the rest is, instead of the whole record")
    p = add("cancel", cmd_cancel, "cancel an Atlas-owned job"); p.add_argument("id")
    p = add("result", cmd_result, "authorized raw result retrieval"); p.add_argument("handle")
    p.add_argument("--offset", type=int, default=0); p.add_argument("--limit", type=int, default=20000)

    p = add("changes", cmd_changes, "staged change plans")
    csp = p.add_subparsers(dest="sub", required=True)
    q = csp.add_parser("list", help="staged and applied changes"); q.add_argument("--status")
    q = csp.add_parser("show", help="one change with its diff"); q.add_argument("id")
    q = csp.add_parser("apply", help="review and apply a change"); q.add_argument("id"); q.add_argument("--yes", "-y", action="store_true")
    q = csp.add_parser("discard", help="drop a staged change"); q.add_argument("id")
    q = csp.add_parser("recover", help="recover an interrupted apply without overwriting conflicts")
    q.add_argument("--native-restored", action="store_true",
                   help="acknowledge that affected native processes are stopped and pre-change files restored")
    add("backups", cmd_backups, "list backups")
    p = add("rollback", cmd_rollback, "stage restore of a backup (conflicts are never overwritten)")
    p.add_argument("backup"); p.add_argument("--apply", action="store_true"); p.add_argument("--yes", "-y", action="store_true")

    p = add("handoff", cmd_handoff, "project .ai/ handoff")
    hsp = p.add_subparsers(dest="sub", required=True)
    q = hsp.add_parser("show", help="the project's handoff notes"); q.add_argument("--cwd")
    q = hsp.add_parser("update"); q.add_argument("base_version", type=int); q.add_argument("sections", help="JSON file or -")
    q.add_argument("--cwd"); q.add_argument("--by")
    q = hsp.add_parser("resume", help="verify live state and resume optional project continuity (.ai/tasks.json)")
    q.add_argument("--cwd"); q.add_argument("--by", help="explicit actor/harness label (falls back to global --caller)")
    q.add_argument("--owner-id"); q.add_argument("--from-owner-id", help="current owner_id check during graceful --transfer")
    q.add_argument("--lease-token", help="opaque lease token required when mutating or transferring an active lease")
    q.add_argument("--claim", action="store_true"); q.add_argument("--compact", action="store_true")
    q.add_argument("--provider"); q.add_argument("--model")
    q.add_argument("--transfer", metavar="HARNESS", help="graceful handoff (requires current --lease-token if active)")
    q.add_argument("--recover", choices=["expired", "owner"], help="recovery handoff without original planner")
    q.add_argument("--base-version", type=int, default=0); q.add_argument("--reason", default="")
    p = add("checkpoint", cmd_checkpoint, "optional project continuity checkpoint (.ai/tasks.json)")
    p.add_argument("--cwd"); p.add_argument("--base-version", type=int, default=None); p.add_argument("--file", help="JSON file or -")
    p.add_argument("--by", help="explicit actor/harness label (falls back to global --caller)")
    p.add_argument("--owner-id"); p.add_argument("--lease-token"); p.add_argument("--claim", action="store_true"); p.add_argument("--compact", action="store_true")
    p.add_argument("--verify-task", metavar="ID"); p.add_argument("--accept-task", metavar="ID")
    p = add("activity", cmd_activity, "redacted event log"); p.add_argument("--limit", type=int, default=50)
    p.add_argument("--kind"); p.add_argument("--status")
    from . import cli_schedule
    cli_schedule.register(add, apply_flags, sys.modules[__name__])
    p = add("deliverable", cmd_deliverable, "deterministically verify one deliverable task spec against on-disk evidence")
    dsp = p.add_subparsers(dest="sub", required=True)
    q = dsp.add_parser("verify", help="verify artifacts, tests, compilation, write scope, and category honesty")
    q.add_argument("file", help="task JSON file or -")
    q.add_argument("--cwd")

    p = add("delegation", cmd_delegation, "optional advisory delegation planning (zero extra model calls)")
    dlsp = p.add_subparsers(dest="sub", required=True)
    q = dlsp.add_parser("plan", help="validate a delegation task plan JSON")
    q.add_argument("file", help="plan JSON file or -")
    q = dlsp.add_parser("recommend", help="emit advisory delegation recommendations for a plan")
    q.add_argument("file", help="plan JSON file or -")
    q.add_argument("--policy-mode", choices=["lead_decides", "local_preferred", "local_only", "explicit_provider"])
    q.add_argument("--history", help="optional recent history JSON file")
    q.add_argument("--drift-threshold", type=float, default=0.5)

    p = add("contribution", cmd_contribution, "optional metadata-only contribution and cost ledger")
    ctsp = p.add_subparsers(dest="sub", required=True)
    q = ctsp.add_parser("record", help="append one contribution event JSON")
    q.add_argument("project")
    q.add_argument("file", help="event JSON file or -")
    q = ctsp.add_parser("summary", help="summarize accepted contribution categories A-H")
    q.add_argument("project")
    q.add_argument("--revision")
    q.add_argument("--format", choices=["md", "json", "cli"], default="md")

    p = add("review", cmd_review, "check your current code changes; without --agent no model and no network is used")
    p.add_argument("--expect", metavar="CHANGE_ID", help="exit with 5 if the change is no longer the one an earlier review saw")
    p.add_argument("--agent", help="also let this agent read the change as a delegated worker; its remarks are listed apart")
    p.add_argument("--provider"); p.add_argument("--model")
    p.add_argument("repo", nargs="?", default=".", help="git repository to review (default: cwd)")
    p.add_argument("--staged", action="store_true", help="review staged changes instead of all uncommitted changes")
    p.add_argument("--base", help="review commits since this revision (base...HEAD)")

    p = add("context", cmd_context, "preview what a delegated worker would receive before running")
    ctxsp = p.add_subparsers(dest="sub", required=True)
    q = ctxsp.add_parser("preview", help="read-only delivery manifest preview for an agent")
    q.add_argument("agent")
    q.add_argument("--skills", help="comma-separated skill IDs or skill/references/file.md paths (empty string for none)")
    q.add_argument("--max-bytes", type=int)
    q.add_argument("--provider")
    q.add_argument("--no-progressive", action="store_true")
    q.add_argument("--format", choices=["md", "json"], default="md")
    p = add("gui", cmd_gui, "optional local management GUI (127.0.0.1)")
    p.add_argument("--port", type=int); p.add_argument("--no-browser", action="store_true")
    return ap


def main(argv: list[str] | None = None) -> int:
    global JSON
    from . import require_platform
    require_platform("atlas")
    ap = build()
    a = ap.parse_args(argv)
    JSON = a.json
    if a.global_caller:
        os.environ["ATLAS_CALLER"] = a.global_caller
    try:
        if a.atlas_home is not None:
            try:
                use_home(a.atlas_home)
            except PathError as e:
                raise AtlasError(str(e), "invalid") from None
        try:
            status = a.fn(a)
        except ImportError as e:
            raise missing_part(e) from e
        return status if type(status) is int else 0
    except AtlasError as e:
        if JSON:
            print(json.dumps(e.as_dict()), file=sys.stderr)
        else:
            say(f"atlas: {e} [{e.code}]", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    finally:
        JSON = False            # for the next call in the same process, such as a test's


if __name__ == "__main__":
    sys.exit(main())
