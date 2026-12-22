"""atlas — command line front door. Every command is a thin call into atlas_core.api."""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from . import api
from .api import AtlasError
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
            spec = json.loads(sys.stdin.read() if a.spec == "-" else Path(a.spec).read_text())
            files = spec.get("files")
            name = name or spec.get("name")
            desc = desc or spec.get("description")
        for kv in a.file or []:
            rel, _, src = kv.partition("=")
            files = files or {}
            files[rel] = Path(src).read_text()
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
        files = {}
        for kv in a.file:
            rel, _, src = kv.partition("=")
            files[rel] = Path(src).read_text()
        out(api.update_draft(a.slug, files))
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
        spec = json.loads(Path(a.spec).read_text() if a.spec != "-" else sys.stdin.read())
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


def cmd_starter(a):
    if a.sub == "list":
        rows = api.list_starter()
        return out(rows, table(rows, ["id", "kind", "installed", "description"]) + f"\nAdd one: {hint('starter add <id>')}")
    finish(api.stage_starter(a.id), not a.stage_only, a.yes)


def cmd_resources(a):
    if a.sub == "hold":
        r = api.hold_resource(a.resource, reason=a.reason, hours=a.hours, by=detect_caller(None)[0] or "owner")
        return out(r, f"{r['resource']} is reserved until {r['until'] or 'you release it'}: {r['reason']}")
    if a.sub == "release":
        return out(api.release_resource(a.resource))
    if a.sub == "run":
        from . import coordination
        argv = a.command[1:] if a.command[:1] == ["--"] else a.command
        if not argv:
            raise AtlasError("give a command after --", "usage")
        try:
            fh = coordination.acquire(a.resource, label=os.path.basename(argv[0]), owner="command")
        except coordination.CoordinationError as e:
            raise AtlasError(str(e), e.code) from e
        if fh is None:
            raise AtlasError(f"'{a.resource}' is in use", "resource_busy")
        os.set_inheritable(fh.fileno(), True)          # the command itself now holds the lock, until it exits
        try:
            os.execvp(argv[0], argv)
        except OSError as e:
            raise AtlasError(f"cannot start {argv[0]}: {e.strerror}", "not_found") from e
    rows = [{"resource": r["resource"], "held_for": (r["hold"] or {}).get("reason", ""), "until": (r["hold"] or {}).get("until") or "",
             "in_use": ", ".join(f"{u['label']} (pid {u['pid']})" for u in r["in_use"])} for r in api.resources()]
    out(api.resources(), table(rows, ["resource", "in_use", "held_for", "until"]) + "\nOnly Atlas takes part; other programs can join with `" + hint("resources run") + "`.")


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
    task = Path(a.task_file).read_text() if a.task_file else a.task
    if not task:
        raise AtlasError("give --task or --task-file", "usage")
    if getattr(a, "verify", None):
        if a.reference or a.no_tools or a.discard_trace:
            raise AtlasError("--reference, --no-tools and --discard-trace do not work with --verify", "usage")
        if not a.write or a.background:
            raise AtlasError("--verify needs --write and runs in the foreground (no --background)", "usage")
        return out(api.run_verified(a.agent, task, cwd=a.cwd or os.getcwd(), profile_id=a.verify,
                                    max_repairs=a.max_repairs, caller=caller, provider=a.provider, model=a.model, timeout=a.timeout))
    res = api.run(a.agent, task, cwd=a.cwd or os.getcwd(), provider=a.provider, model=a.model,
                  caller=caller, readonly=not a.write, wait=not a.background, timeout=a.timeout,
                  reference=a.reference, no_tools=a.no_tools, keep_trace=not a.discard_trace)
    if JSON:
        return out(res)
    for k in ("job_id", "status", "provider", "model_requested", "model_observed", "duration_s", "error"):
        if res.get(k) is not None:
            say(f"{k}: {res[k]}")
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
    crit = Path(a.criterion_file).read_text() if a.criterion_file else a.criterion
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
    if a.id:
        return out(api.job(a.id))
    rows = api.list_jobs(a.limit)
    out(rows, table(rows, ["id", "status", "provider", "agent", "started_at", "duration_s"]))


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
    else:
        try:
            sections = json.loads(Path(a.sections).read_text() if a.sections != "-" else sys.stdin.read())
        except ValueError as e:
            raise AtlasError(f"sections must be a JSON object: {e}", "bad_json") from e
        caller, _ = detect_caller(None)
        out(api.handoff_update(cwd, a.base_version, sections, by=a.by or caller))


def cmd_activity(a):
    rows = api.events(a.limit, a.kind, a.status)
    out(rows, table(rows, ["ts", "kind", "status", "agent", "provider", "change_id"]))


def cmd_gui(a):
    if not is_tty():
        raise AtlasError(f"the web page can approve changes, so start it yourself in an interactive terminal: {hint('gui')}", "approval_required")
    from . import gui_server  # optional component
    gui_server.serve(port=a.port, open_browser=not a.no_browser)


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
    p = add("doctor", cmd_doctor, "check this machine, the home and each harness")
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
    q = rsp.add_parser("hold", help="keep Atlas away, for example during a benchmark"); q.add_argument("resource")
    q.add_argument("--reason", required=True); q.add_argument("--hours", type=float)
    q = rsp.add_parser("release", help="end a hold"); q.add_argument("resource")
    q = rsp.add_parser("run", help="run any command while holding a resource: atlas resources run gpu -- <command>"); q.add_argument("resource")
    q.add_argument("command", nargs=argparse.REMAINDER)
    p = add("runtime", cmd_runtime, "installed Atlas releases: install, activate, verify, roll back")
    vsp = p.add_subparsers(dest="sub", required=True)
    vsp.add_parser("list", help="installed releases")
    q = vsp.add_parser("install", help="install a committed version; uncommitted files are never included"); q.add_argument("repo")
    q.add_argument("--ref", default="HEAD")
    q = vsp.add_parser("verify", help="check every file of a release"); q.add_argument("id", nargs="?")
    q = vsp.add_parser("activate", help="make a release the current one"); q.add_argument("id")
    vsp.add_parser("rollback", help="go back to the previous release")
    q = vsp.add_parser("remove", help="delete an inactive release"); q.add_argument("id")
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
    p.add_argument("--reference", help="your own id for this job; find it again with: atlas jobs --reference")
    p.add_argument("--no-tools", action="store_true", help="the worker can only answer, not read or run anything (Pi workers)")
    p.add_argument("--discard-trace", action="store_true", help="keep only the answer, not the worker's raw output")
    p.add_argument("--verify", metavar="PROFILE", help="opt-in: verify with a registered profile and repair on failure")
    p.add_argument("--max-repairs", type=int, default=2, help="repair attempts after the first (max 3)")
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
    p = add("activity", cmd_activity, "redacted event log"); p.add_argument("--limit", type=int, default=50)
    p.add_argument("--kind"); p.add_argument("--status")
    from . import cli_schedule
    cli_schedule.register(add, apply_flags, sys.modules[__name__])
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
        a.fn(a)
        return 0
    except AtlasError as e:
        if JSON:
            print(json.dumps(e.as_dict()), file=sys.stderr)
        else:
            say(f"atlas: {e} [{e.code}]", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
