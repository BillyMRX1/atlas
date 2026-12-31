"""atlas schedule / scheduler / quota: thin commands around sched.service; human output lives here."""
from __future__ import annotations

import os
import signal
import sys

import yaml

from . import owned, platforms
from .errors import AtlasError
from .fsutil import atomic_write

cli = None      # the running cli module, set by register(): importing it here would load a second copy without its --json flag


def _load(path: str) -> dict:
    """A schedule definition from a YAML/JSON file, or stdin when path is '-'."""
    try:
        text = sys.stdin.read() if path == "-" else open(path, encoding="utf-8").read()
    except OSError as e:
        raise AtlasError(f"cannot read {path}: {e.strerror}", "not_found") from e
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise AtlasError(f"{path}: not valid YAML/JSON: {e}", "usage") from e
    if not isinstance(data, dict):
        raise AtlasError(f"{path}: expected a mapping of settings", "usage")
    return data


def _hold_resources(klass: str) -> list[str]:
    if klass == "build":
        return ["build"]
    if klass == "gpu_exclusive":
        return ["gpu"]
    if klass == "local_llm":
        from . import api, config, coordination
        endpoint = next((p.get("endpoint") for p in config.providers(api.P()).values()
                         if p.get("locality") == "local" and p.get("endpoint")), None)
        res = coordination.local_resource(endpoint) if endpoint else None
        if not res:
            raise AtlasError("no local model server is configured", "not_found")
        return [res]
    raise AtlasError("light work cannot be held; pause the schedules instead", "usage")


# ------------------------------------------------------------------ schedule

def cmd_schedule(a):
    from .sched import service
    sub = a.sub
    if sub == "list":
        rows = service.list_schedules()
        cli.out(rows, cli.table([{**r, "state": "paused" if r.get("paused") else ("active" if r.get("active") else "inactive")}
                                 for r in rows], ["id", "name", "when", "next_fire_at", "last_state", "state"]))
    elif sub == "template":
        from .paths import AtlasPaths
        d = AtlasPaths.from_env().templates / "schedules"
        names = sorted(f.stem for f in d.glob("*.yaml"))
        if a.id is None:
            cli.out(names, "\n".join(names) + f"\nPrint one: {cli.hint('schedule template <name>')} > my-schedule.yaml")
        elif a.id not in names:
            raise AtlasError(f"no template '{a.id}'; choose one of {names}", "not_found")
        else:
            text = (d / f"{a.id}.yaml").read_text(encoding="utf-8")
            cli.out(yaml.safe_load(text), text.rstrip("\n"))
    elif sub == "show":
        s = service.show(a.id)
        if cli.JSON:
            return cli.out(s)
        cli.say(f"{s['id']}: {'active' if s['active'] else 'inactive'} — {s.get('when') or 'no trigger'}")
        if s.get("why"):
            cli.say(f"  activation: {s['why']}")
        for t in s.get("next") or []:
            cli.say(f"  next fire: {t}")
        st = s.get("state") or {}
        if st:
            cli.say(f"  state: {'paused' if st.get('paused') else 'running'}; next_fire_at={st.get('next_fire_at') or '-'}; "
                  f"consecutive_failures={st.get('consecutive_failures', 0)}")
        for r in s.get("approval_reasons") or []:
            cli.say(f"  requires approval: {r}")
        for p in s.get("problems") or []:
            cli.say(f"  problem: {p}")
    elif sub == "validate":
        r = service.validate(_load(a.file))
        if cli.JSON:
            cli.out(r)
            if not r["ok"]:
                sys.exit(4)
        elif r["ok"]:
            cli.say("valid")
            cli.say(f"runs: {r['when']}")
            for t in r["next"]:
                cli.say(f"next: {t}")
            for reason in r["approval_reasons"]:
                cli.say(f"requires approval: {reason}")
        else:
            for p in r["problems"]:
                cli.say(f"problem: {p}")
            sys.exit(4)
    elif sub in ("create", "edit"):
        data = _load(a.file)
        if sub == "edit" and data.get("id") != a.id:
            raise AtlasError(f"the file's id {data.get('id')!r} does not match {a.id!r}", "usage")
        cli.finish(service.stage_save(data, activate=a.activate), not a.stage_only, a.yes)
    elif sub == "export":
        from . import api
        from .sched import definitions
        f = definitions.definition_file(api.P(), a.id)
        if not f.exists():
            raise AtlasError(f"schedule '{a.id}' not found", "not_found")
        text = f.read_text(encoding="utf-8")
        cli.out(yaml.safe_load(text), text)
    elif sub == "import":
        cli.finish(service.stage_save(_load(a.file), activate=False), not a.stage_only, a.yes)
    elif sub == "enable":
        cli.finish(service.stage_enable(a.id), not a.stage_only, a.yes)
    elif sub == "delete":
        cli.finish(service.stage_delete(a.id), not a.stage_only, a.yes)
    elif sub == "disable":
        cli.out(service.disable(a.id))
    elif sub == "pause":
        cli.out(service.pause(a.id, a.reason or "paused by the owner"))
    elif sub == "resume":
        cli.out(service.resume(a.id))
    elif sub == "run":
        r = service.run_now(a.id, owner=cli.is_tty() and not os.environ.get("ATLAS_DELEGATION_DEPTH", "0").strip("0"),
                            inputs=_load(a.inputs) if a.inputs else None, reference=a.reference)
        cli.out(r, f"execution {r['execution']}" + ("" if r["scheduler_running"] else
                 f"\nThe scheduler is not running; the run will start when it does: {cli.hint('scheduler start')}"))
    elif sub == "cancel":
        cli.out(service.cancel(a.xid))
    elif sub == "history":
        rows = service.executions(a.id, state=a.state, limit=a.limit)
        cli.out(rows, cli.table(rows, ["id", "schedule_id", "state", "scheduled_for", "duration_s", "reason"]))
    elif sub == "logs":
        _logs(a)
    elif sub == "events":
        r = service.events(a.after, a.limit)
        cli.out(r, cli.table(r["events"], ["seq", "at", "schedule_id", "execution", "from", "to", "reason"]) + f"\nNext: {cli.hint('schedule events --after ' + str(r['next']))}")
    elif sub == "inbox":
        rows = service.inbox(unread_only=not a.all)
        cli.out(rows, cli.table([{**r, "at": service.iso(r["created_at"])} for r in rows], ["at", "title", "count", "execution_id"]))
        if a.mark_read:
            service.mark_read()
    elif sub == "approvals":
        if a.action == "approve":
            if not a.xid:
                raise AtlasError(f"give an execution id: {cli.hint('schedule approvals approve <execution id>')}", "usage")
            cli.finish(service.stage_approval(a.xid, a.route), not a.stage_only, a.yes)
        elif a.action == "reject":
            if not a.xid:
                raise AtlasError(f"give an execution id: {cli.hint('schedule approvals reject <execution id>')}", "usage")
            cli.out(service.reject(a.xid))
        else:
            rows = service.approvals()
            cli.out(rows, cli.table(rows, ["execution", "name", "step", "message"]))


def _artifact(a, e: dict):
    from .sched import service
    att = a.attempt or next((at["id"] for at in reversed(e["attempts"]) if any(x["name"] == a.artifact for x in at["artifacts"])), None)
    if not att:
        raise AtlasError(f"no attempt recorded the artifact '{a.artifact}'", "not_found")
    if a.save:
        r = service.save_artifact(e["id"], att, a.artifact, a.save)
        return cli.out(r, f"saved {r['bytes']} bytes to {r['saved']}")
    art = service.artifact(e["id"], att, a.artifact, a.offset, a.limit)
    cli.out(art, art["content"])


def _logs(a):
    from .sched import service
    e = service.execution(a.xid)
    if a.save and not a.artifact:
        raise AtlasError("--save needs --artifact", "usage")
    if a.artifact and (cli.JSON or a.save):
        return _artifact(a, e)
    if cli.JSON:
        return cli.out(e)
    cli.say(f"{e['id']}  {e['state']}  {e['name']}")
    for t in e["timeline"]:
        cli.say(f"  {t['at']}  {t['from'] or 'new'} -> {t['to']}" + (f"  ({t['reason']})" if t.get("reason") else ""))
    for at in e["attempts"]:
        line = (f"  attempt {at['id']}  step={at['step']} n={at['n']}  phase={at['phase']}  outcome={at['outcome'] or '-'}")
        if at.get("error"):
            line += f"  [{at.get('error_category') or 'error'}] {at['error']}"
        if at["artifacts"]:
            line += "  artifacts: " + ", ".join(x["name"] for x in at["artifacts"])
        cli.say(line)
    if a.artifact:
        _artifact(a, e)


# ------------------------------------------------------------------ scheduler

def cmd_scheduler(a):
    from .sched import service
    if a.sub == "status":
        s = service.status()
        d = s["daemon"]
        cli.out(s, f"scheduler: {'running (pid %s)' % d.get('pid') if d.get('running') else 'not running'}; "
                   f"schedules={s['schedules']} active={s['active']} queued={s['queued']} waiting={s['waiting']} unread={s['unread']}")
    elif a.sub == "doctor":
        rows = service.doctor()
        cli.out(rows, cli.table([{**r, "ok": "ok" if r["ok"] else "PROBLEM"} for r in rows], ["ok", "id", "detail"]))
        if not all(r["ok"] for r in rows):
            sys.exit(4)
    elif a.sub == "start":
        from .sched import daemon
        sys.exit(daemon.main())
    elif a.sub == "stop":
        d = service.status()["daemon"]
        pid = d.get("pid")
        if d.get("running") and pid and owned.same_process(pid, d.get("started")):
            daemon_stop(pid)
            cli.out({"stopped": pid}, f"asked the scheduler to stop (pid {pid})")
        else:
            cli.out({"stopped": None}, "the scheduler is not running")
    elif a.sub == "plan":
        from .paths import AtlasPaths
        from .sched import serviceplan
        p = AtlasPaths.from_env()
        r = serviceplan.plan(a.system or platforms.NAME, str(p.program("atlas")), str(p.root), str(p.home), os.environ.get("PATH", ""), p.command("scheduler stop"))
        cli.out(r, "\n".join([*r["notes"], *([f"\nfile: {r['file']}\n\n{r['content']}"] if r["file"] else [""]), "to turn it on:", *(f"  {x}" for x in r["enable"]), "to turn it off:", *(f"  {x}" for x in r["disable"])]))
    elif a.sub == "hold":
        for r in _hold_resources(a.klass):
            cli.out(_api().hold_resource(r, reason=a.reason, hours=a.hours), f"{r} is reserved: {a.reason}" + (f" (for {a.hours:g} h)" if a.hours else " (until you release it)"))
    elif a.sub == "release":
        for r in _hold_resources(a.klass):
            cli.out(_api().release_resource(r), f"{r} is released")
    else:  # install / uninstall
        raise AtlasError(f"this version of Atlas does not install a background service; run `{cli.hint('scheduler start')}` in a terminal and leave it open", "not_available")


def daemon_stop(pid: int) -> None:
    if not platforms.WINDOWS:
        return os.kill(pid, signal.SIGTERM)
    # There os.kill ends a process at once. A file asks instead, so that the scheduler finishes its round.
    from .paths import AtlasPaths
    atomic_write(AtlasPaths.from_env().scheduler / "daemon.stop", str(pid))


def _api():
    from . import api
    return api


# ------------------------------------------------------------------ quota

def cmd_quota(a):
    from .sched import service
    r = service.quota(refresh=a.sub == "refresh")
    cli.out(r, cli.table(r["readings"], ["provider", "pool", "remaining", "resets_at", "status"]) +
            ("" if not r.get("problem") else f"\nNote: {r['problem']}"))


# ------------------------------------------------------------------ registration

def register(add, apply_flags, ui) -> None:
    global cli
    cli = ui
    p = add("schedule", cmd_schedule, "unattended work at set times: create, approve, run, inspect")
    sp = p.add_subparsers(dest="sub", required=True)
    sp.add_parser("list")
    q = sp.add_parser("show"); q.add_argument("id")
    q = sp.add_parser("template", help="list the samples that ship with Atlas, or print one"); q.add_argument("id", nargs="?")
    q = sp.add_parser("validate", help="check a definition without saving it"); q.add_argument("file", help="YAML/JSON file or -")
    q = sp.add_parser("create"); q.add_argument("file", help="YAML/JSON file or -")
    q.add_argument("--activate", action="store_true", help="also activate the schedule after applying"); apply_flags(q)
    q = sp.add_parser("edit", help="replace a schedule's definition; the file's id must match"); q.add_argument("id"); q.add_argument("file")
    q.add_argument("--activate", action="store_true"); apply_flags(q)
    q = sp.add_parser("export", help="print the schedule's YAML file"); q.add_argument("id")
    q = sp.add_parser("import", help="create from a file; never activates"); q.add_argument("file"); apply_flags(q)
    for s in ("enable", "delete"):
        q = sp.add_parser(s); q.add_argument("id"); apply_flags(q)
    q = sp.add_parser("disable", help="remove the activation record at once"); q.add_argument("id")
    q = sp.add_parser("pause"); q.add_argument("id"); q.add_argument("--reason")
    q = sp.add_parser("resume"); q.add_argument("id")
    q = sp.add_parser("run", help="queue one run now"); q.add_argument("id")
    q.add_argument("--inputs", metavar="FILE", help="YAML/JSON file or -, for a schedule that takes inputs")
    q.add_argument("--reference", help="your own id for this request; asking again with it starts nothing new")
    q = sp.add_parser("events", help="state changes of all runs after a position, for programs"); q.add_argument("--after", type=int, default=0, help="the last `next`; -1 = only tell the current position")
    q.add_argument("--limit", type=int, default=100)
    q = sp.add_parser("cancel"); q.add_argument("xid")
    q = sp.add_parser("history", help="executions, newest first"); q.add_argument("id", nargs="?")
    q.add_argument("--state"); q.add_argument("--limit", type=int, default=20)
    q = sp.add_parser("logs", help="one execution's timeline, attempts and artifacts"); q.add_argument("xid")
    q.add_argument("--artifact", help="print this artifact's text"); q.add_argument("--attempt", help="attempt id for --artifact")
    q.add_argument("--offset", type=int, default=0); q.add_argument("--limit", type=int, default=20000, help="bytes of the artifact to show")
    q.add_argument("--save", metavar="FILE", help="copy the artifact to this new file instead of printing it")
    q = sp.add_parser("inbox", help="unread messages about your schedules")
    q.add_argument("--all", action="store_true", help="also show messages already read"); q.add_argument("--mark-read", action="store_true")
    q = sp.add_parser("approvals", help="decisions waiting for the owner")
    q.add_argument("action", nargs="?", choices=["approve", "reject"])
    q.add_argument("xid", nargs="?"); q.add_argument("--route", type=int)
    apply_flags(q)

    p = add("scheduler", cmd_scheduler, "the background scheduler process")
    ssp = p.add_subparsers(dest="sub", required=True)
    ssp.add_parser("status"); ssp.add_parser("doctor"); ssp.add_parser("start"); ssp.add_parser("stop")
    q = ssp.add_parser("hold", help="keep Atlas away from a class of work")
    q.add_argument("klass", choices=["light", "local_llm", "build", "gpu_exclusive"])
    q.add_argument("--reason", required=True); q.add_argument("--hours", type=float)
    q = ssp.add_parser("release"); q.add_argument("klass", choices=["light", "local_llm", "build", "gpu_exclusive"])
    ssp.add_parser("install"); ssp.add_parser("uninstall")
    q = ssp.add_parser("plan", help="show, without doing it, how the scheduler could start at login")
    q.add_argument("--system", choices=["macos", "linux", "windows", "foreground"], help="default: this computer's")

    p = add("quota", cmd_quota, "provider quota readings")
    qsp = p.add_subparsers(dest="sub", required=True)
    qsp.add_parser("status"); qsp.add_parser("refresh", help="read OpenUsage now, then show")
