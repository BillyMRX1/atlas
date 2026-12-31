"""Schedule definitions: YAML files, activation records, validation and staged changes.

A schedule is ``paths.schedules/<id>.yaml``. It does something only while an
activation record ``paths.state/schedules/<id>.json`` exists that was written by
an owner-approved change and matches the file exactly (its digest, and the
digest of every command the schedule uses).
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

from .. import agents, changes, config, redact, verify_loop, vsandbox, worker_policy
from ..fsutil import digest_path, dump_yaml, read_json, read_yaml, sha256_bytes
from ..paths import AtlasPaths
from . import admission, commands, planning, routing, triggers
from ..platforms import is_link

MAX_WAITING, MAX_PER_HOUR = 5, 60       # work on request, unless the definition says otherwise
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")


class DefinitionError(ValueError):
    """A schedule definition or file was rejected."""

    def __init__(self, message: str, code: str = "invalid", problems=()) -> None:
        super().__init__(message)
        self.code = code
        self.problems = list(problems)


def _checked_sid(sid: str) -> str:
    if not isinstance(sid, str) or not _ID_RE.fullmatch(sid):
        raise DefinitionError(f"invalid schedule id: {sid!r}", "invalid")
    return sid


def definition_file(paths: AtlasPaths, sid: str) -> Path:
    """The schedule's YAML file; refuses an id that is not a slug."""
    return paths.schedules / f"{_checked_sid(sid)}.yaml"


def activation_file(paths: AtlasPaths, sid: str) -> Path:
    """The schedule's activation record; refuses an id that is not a slug."""
    return paths.state / "schedules" / f"{_checked_sid(sid)}.json"


def _commands_file(paths: AtlasPaths, file: Path) -> dict:
    """One commands.yaml's entries, schema-checked; a missing file is empty."""
    data = read_yaml(file)
    if data is None:
        return {}
    errs = config.schema_errors(paths, "commands", data)
    if errs:
        raise DefinitionError(f"{file}: " + "; ".join(errs[:3]), "commands", errs)
    return data.get("commands") or {}


def _command_folder(paths: AtlasPaths, taken: set[str]) -> tuple[dict[str, dict], list[str]]:
    """Entries of config/commands.d/*.yaml and what is wrong there. One integration, one file: a file that cannot be
    used costs only its own commands, and an id that two files claim belongs to neither."""
    found: dict[str, list[tuple[str, dict]]] = {}
    wrong: list[str] = []
    folder = paths.config / "commands.d"
    for file in sorted(folder.glob("*.yaml")) if folder.is_dir() else ():
        try:
            if is_link(file):
                raise DefinitionError("is a link", "commands")
            entries = _commands_file(paths, file)
            if bad := sorted(c for c, e in entries.items() if c in taken or "builtin" in e):
                raise DefinitionError(f"command '{bad[0]}' reuses an id or uses 'builtin'", "commands")
        except Exception as e:
            wrong.append(f"commands.d/{file.name}: {e}")
            continue
        for cid, entry in entries.items():
            found.setdefault(cid, []).append((file.name, entry))
    wrong += [f"command '{c}' is in {' and '.join(n for n, _ in v)}; neither is used" for c, v in found.items() if len(v) > 1]
    return {c: v[0][1] for c, v in found.items() if len(v) == 1}, wrong


def command_problems(paths: AtlasPaths) -> list[str]:
    """Files in config/commands.d that are ignored, and why."""
    return _command_folder(paths, set(_own_commands(paths)))[1]


def load_commands(paths: AtlasPaths) -> dict[str, dict]:
    """All usable commands: shipped, config/commands.yaml and config/commands.d/."""
    own = _own_commands(paths)
    return own | _command_folder(paths, set(own))[0]


def _own_commands(paths: AtlasPaths) -> dict[str, dict]:
    """Shipped plus commands.yaml; a home entry may not reuse a shipped id or use builtin."""
    shipped = _commands_file(paths, paths.defaults / "commands.yaml")
    out = dict(shipped)
    for cid, entry in _commands_file(paths, paths.config / "commands.yaml").items():
        if cid in shipped:
            raise DefinitionError(f"command '{cid}' reuses a shipped id", "commands")
        if "builtin" in entry:
            raise DefinitionError(f"command '{cid}' may not use 'builtin'; only shipped entries may", "commands")
        out[cid] = entry
    return out


def command_digest(entry: dict) -> str:
    """sha256 of the entry's sorted compact JSON."""
    return hashlib.sha256(json.dumps(entry, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def with_anchor(data: dict, activated_at: datetime) -> dict:
    """The trigger ready for triggers.py; an interval without an anchor gets one at activated_at."""
    trigger = dict(data.get("trigger") or {})
    if trigger.get("type") == "interval" and "anchor" not in trigger:
        zone = ZoneInfo(trigger.get("timezone", triggers.DEFAULT_TZ))
        trigger["anchor"] = activated_at.astimezone(zone).strftime("%Y-%m-%dT%H:%M:%S")
    return trigger


def _real_date(value) -> bool:
    """True for a string that is a real date or date-time."""
    try:
        return isinstance(value, str) and bool(datetime.fromisoformat(value))
    except ValueError:
        return False


def writes(step: dict) -> bool:
    """True when a step changes files: an agent with write true, or agent_verified."""
    kind = step.get("kind")
    return kind == "agent_verified" or (kind == "agent" and step.get("write") is True)


def _only_reads_locally(step: dict, providers: dict) -> bool:
    """An agent without write access on local models cannot change or cost anything, so repeating it is harmless."""
    routes = (step.get("execution") or {}).get("routes") or []
    return step.get("kind") == "agent" and not step.get("write") and all(
        (providers.get(r.get("provider")) or {}).get("locality") == "local" for r in routes)


def _agent_step_problems(paths, data, step, providers, projects) -> list[str]:
    """Agent steps: agent exists and is invokable, routes valid and authorized, write needs."""
    sid, agent = step.get("id"), step.get("agent")
    prefix = f"step '{sid}': "
    out: list[str] = []
    try:
        info = agents.get_agent(paths, agent or "")
    except Exception as e:
        out.append(prefix + str(e))
        info = None
    if info is not None and not info.get("invokable"):
        out.append(prefix + f"agent '{agent}' is not invokable ({info.get('reason') or 'unknown reason'})")
    execution = step.get("execution") or {}
    if providers is not None:
        for err in routing.execution_errors(execution, providers):
            out.append(prefix + err)
        for route in execution.get("routes") or []:
            pid = route.get("provider")
            prov = providers.get(pid) if isinstance(pid, str) else None
            if prov is not None and (why := admission.unattended_refusal(admission.scheduler_settings(paths), pid, prov)):
                out.append(prefix + why)
            if prov is None or not prov.get("delegation_authorized", False):
                out.append(prefix + f"provider '{pid}' is not authorized for delegated runs")
    if writes(step):
        if projects is not None:
            proj = projects.get(data.get("project"))
            if proj is None or proj.get("access") != "write":
                out.append(prefix + f"writing needs project '{data.get('project')}' with access 'write'")
        perm = ((info.get("profile") or {}) if info else {}).get("permissions") or {}
        if perm.get("filesystem") != "workspace_write":
            out.append(prefix + f"agent '{agent}' lacks permissions.filesystem 'workspace_write'")
    return out


def _command_step_problems(paths: AtlasPaths, step: dict, cmds: dict, project: str, projects: dict | None, inputs: dict) -> list[str]:
    """Command steps: the id is registered, every parameter fits its entry and the sandbox exists."""
    prefix, entry = f"step '{step['id']}': ", cmds.get(step["command"])
    if entry is None:
        return [prefix + f"command '{step['command']}' is not registered in commands.yaml or commands.d"]
    fixed, asked, spec = {}, {}, entry.get("params") or {}
    for name, value in (step.get("params") or {}).items():
        (asked if isinstance(value, dict) else fixed)[name] = value
    try:
        out = commands.param_problems({"params": {k: v for k, v in spec.items() if k not in asked}}, fixed)
        for name, ref in asked.items():
            source = inputs.get(ref["input"])
            if name not in spec:
                out.append(f"unknown parameter '{name}'")
            elif source is None:
                out.append(f"parameter '{name}' uses the input '{ref['input']}', which is not declared")
            elif source["type"] != spec[name]["type"]:
                out.append(f"parameter '{name}' is a {spec[name]['type']}, but the input '{ref['input']}' is a {source['type']}")
            elif spec[name].get("required") and not source.get("required") and "default" not in source:
                out.append(f"parameter '{name}' is required, so the input '{ref['input']}' needs required: true or a default")
    except re.error:
        out = [f"command '{step['command']}' has a parameter pattern that is not a valid expression"]
    if not entry.get("builtin"):
        try:
            writes_project = any(a.startswith("write to '") for a in command_access(paths, entry))
            if writes_project and (projects or {}).get(project, {}).get("access") != "write":
                out.append(f"command '{step['command']}' writes in the project, which needs access 'write' for '{project}'")
        except vsandbox.SandboxUnavailable as e:
            out.append(str(e))
    return [prefix + x for x in out]


def command_access(paths: AtlasPaths, entry: dict) -> list[str]:
    """Everything a command may reach beyond reading its project and writing its own output folder."""
    cap = vsandbox.effective(vsandbox.load_capabilities(paths.sandbox), entry)
    return [*cap["needs_grant"], *(f"write to '{w}' in the project" for w in cap["project_writes"] if cap["workspace"] != "copy")]


def _verify_problems(paths, data, profile_id, prefix) -> list[str]:
    """One verify profile reference, resolved the way verify_loop resolves it at run time."""
    try:
        verify_loop.get_profile(paths.config, profile_id, data.get("project"), paths.defaults)
        return []
    except Exception as e:
        return [prefix + str(e)]


def _request_problems(data: dict) -> list[str]:
    """Settings that belong to work on request, or that it cannot use, and the files a run promises."""
    out, manual = [], data["trigger"]["type"] == "manual"
    out += [f"'{k}' needs trigger type manual" for k in ("inputs", "requests") if k in data and not manual]
    out += [f"'{k}' has no effect with trigger type manual" for k in ("missed", "overlap") if k in data and manual]
    for name, spec in (data.get("inputs") or {}).items():
        try:
            if "default" in spec and (bad := commands.param_problems({"params": {name: spec}}, {name: spec["default"]})):
                out.append(f"input '{name}': the default is not allowed ({bad[0]})")
            re.compile(spec.get("pattern") or "")
        except re.error:
            out.append(f"input '{name}' has a pattern that is not a valid expression")
    kinds = {s.get("id"): s.get("kind") for s in data["work"]}
    for o in data.get("outputs") or []:
        if kinds.get(o["step"]) != "command":
            out.append(f"output '{o['file']}' must name a command step, not '{o['step']}'")
    return out


def with_inputs(paths: AtlasPaths, data: dict, given: dict | None) -> dict:
    """The definition for one request: every input checked and put in its place. Values never become more than one
    argument of a registered command, and the command's own rules are checked again."""
    spec = data.get("inputs") or {}
    if not isinstance(given or {}, dict) or not all(isinstance(k, str) for k in given or {}):
        raise DefinitionError("inputs must be a mapping of names to values", "invalid_input")
    if bad := commands.param_problems({"params": spec}, given):
        raise DefinitionError("; ".join(bad).replace("parameter '", "input '"), "invalid_input", bad)
    if redact.contains_secret(json.dumps(given or {})):
        raise DefinitionError("an input looks like a secret; inputs are stored and shown in plain text", "invalid_input")
    values = {k: s["default"] for k, s in spec.items() if "default" in s} | (given or {})
    work, cmds = [], load_commands(paths)
    for step in data["work"]:
        if step.get("params"):
            step = {**step, "params": {k: values[v["input"]] if isinstance(v, dict) else v for k, v in step["params"].items()
                                       if not isinstance(v, dict) or v["input"] in values}}
            if step["command"] in cmds and (bad := commands.param_problems(cmds[step["command"]], step["params"])):
                raise DefinitionError("; ".join(bad), "invalid_input", bad)
        work.append(step)
    return {**data, "work": work, "_inputs": values}


def problems(paths: AtlasPaths, data) -> list[str]:
    """Every reason why a definition cannot be used, in plain sentences; [] when fine."""
    if not isinstance(data, dict):
        return ["a schedule definition must be a mapping"]
    errs = config.schema_errors(paths, "schedule", data)
    if errs:
        return list(errs)
    out: list[str] = []
    try:
        triggers.validate(with_anchor(data, datetime.now(timezone.utc)))
    except Exception as e:
        out.append(f"trigger: {e}")
    out += _request_problems(data)
    if "expires_at" in data and not _real_date(data["expires_at"]):
        out.append("expires_at must be a real date or date-time")
    if redact.contains_secret(dump_yaml(data)):
        out.append("looks like it contains a secret; schedules are stored and shown in plain text")
    try:
        projects: dict | None = {p["id"]: p for p in config.projects(paths)}
    except Exception as e:
        projects = None
        out.append(f"projects.yaml: {e}")
    if projects is not None:
        proj = projects.get(data.get("project"))
        if proj is None:
            out.append(f"project '{data.get('project')}' is not registered in config/projects.yaml")
        elif proj.get("access") == "never":
            out.append(f"project '{data.get('project')}' has access 'never'")
    try:
        providers: dict | None = config.providers(paths)
    except Exception as e:
        providers = None
        out.append(f"providers.yaml: {e}")
    steps = data.get("work") or []
    cmds: dict | None = None
    if any(s.get("kind") == "command" for s in steps):
        try:
            cmds = load_commands(paths)
        except DefinitionError as e:
            out.append(str(e))
    earlier: set = set()
    for step in steps:
        sid, kind = step.get("id"), step.get("kind")
        prefix = f"step '{sid}': "
        if sid in earlier:
            out.append(f"duplicate step id '{sid}'")
        for need in step.get("needs") or []:
            if need not in earlier:
                out.append(prefix + f"needs '{need}' is not an earlier step")
        if kind in ("agent", "agent_verified"):
            out.extend(_agent_step_problems(paths, data, step, providers, projects))
        elif kind == "command" and cmds is not None:
            out.extend(_command_step_problems(paths, step, cmds, data["project"], projects, data.get("inputs") or {}))
        if kind in ("verify", "agent_verified"):
            out.extend(_verify_problems(paths, data, step.get("profile"), prefix))
        vp = (step.get("success") or {}).get("verify_profile")
        if vp and writes(step):
            out.append(prefix + "use kind agent_verified to change files and check them: it keeps the project locked in between")
        if vp:
            out.extend(_verify_problems(paths, data, vp, prefix))
        earlier.add(sid)
    if (data.get("session") or {}).get("policy") == "resume":
        out.append("resuming sessions is not supported yet")
    idempotent = bool((data.get("retry") or {}).get("idempotent"))
    overlap = data.get("overlap")
    if overlap == "cancel_previous" and not idempotent:
        out.append("overlap 'cancel_previous' needs retry.idempotent: true")
    if overlap == "allow" and any(writes(s) or s.get("kind") in ("command", "approval") for s in steps):
        out.append("overlap 'allow' needs no writing, command or approval step")
    for step in steps:
        r = planning.merged_retry(data, step)
        if r.get("max_attempts", 1) > 1 and not r.get("idempotent") and not _only_reads_locally(step, providers or {}):
            out.append(f"step '{step.get('id')}': retries need idempotent: true, because repeating this step may repeat its effects")
    return out


def approval_reasons(paths: AtlasPaths, data) -> list[str]:
    """What the owner must know before approving a schedule, in plain sentences."""
    trigger = data.get("trigger") or {}
    try:
        when = triggers.describe(with_anchor(data, datetime.now(timezone.utc)))
    except Exception:
        when = trigger.get("expression") or trigger.get("at") or str(trigger.get("type"))
    if trigger.get("type") == "manual":
        ask = data.get("requests") or {}
        out = [f"runs whenever you or any program running as you asks for it: at most {ask.get('max_waiting', MAX_WAITING)} waiting and {ask.get('max_per_hour', MAX_PER_HOUR)} an hour"]
        out += [f"the requester chooses '{k}' ({v['type']}{', ' + v['description'] if v.get('description') else ''})" for k, v in (data.get("inputs") or {}).items()]
    else:
        out = [f"runs unattended: {when}"]
    steps = data.get("work") or []
    try:
        providers = config.providers(paths)
    except Exception:
        providers = {}
    cmds = load_commands(paths) if any(s.get("kind") == "command" for s in steps) else {}
    for step in steps:
        sid, kind = step.get("id"), step.get("kind")
        prefix = f"step '{sid}'"
        if writes(step):
            out.append(f"{prefix} lets agent '{step.get('agent')}' change files in project '{data.get('project')}'")
        if kind in ("agent", "agent_verified"):
            for route in (step.get("execution") or {}).get("routes") or []:
                prov = providers.get(route.get("provider"))
                if prov is not None and prov.get("locality") == "cloud":
                    line = f"{prefix} may use your {route.get('provider')} subscription (model {route.get('model')})"
                    out.append(line + (", only after asking you each time" if route.get("requires_approval") else ""))
            task = " ".join(str(step.get("task")).split())
            out.append(f"{prefix} tells agent '{step.get('agent')}': \"{task[:200]}\"" + (f" and {len(task) - 200} more characters" if len(task) > 200 else ""))
        if kind == "command":
            cid = step.get("command")
            entry = cmds.get(cid) or {}
            out.append(f"{prefix} runs command '{cid}': {entry.get('effects') or entry.get('description') or ''}")
            if entry.get("argv") and (more := command_access(paths, entry)):
                out.append(f"command '{cid}' gets extra access: {'; '.join(more)}")
    if (data.get("retry") or {}).get("idempotent") or any((s.get("retry") or {}).get("idempotent") for s in steps):
        out.append("you state that repeating this work is harmless (idempotent)")
    return out


@dataclass(frozen=True)
class Definition:
    """One schedule file with its activation status."""

    id: str
    data: dict
    digest: str
    active: bool
    why: str
    activated_at: int | None


def _changed_command(paths: AtlasPaths, data: dict, recorded: dict) -> str | None:
    """First command id whose current digest differs from the activation record's."""
    used = [s.get("command") for s in data.get("work") or []
            if s.get("kind") == "command" and s.get("command")]
    if not used:
        return None
    cmds = load_commands(paths)
    for cid in used:
        entry = cmds.get(cid)
        if recorded.get(cid) != (command_digest(entry) if entry else None):
            return cid
    return None


def _read(paths: AtlasPaths, sid: str) -> tuple[dict, bytes]:
    """Content and bytes of one schedule file, read once so that they always belong together."""
    try:
        raw = definition_file(paths, sid).read_bytes()
    except FileNotFoundError:
        raise DefinitionError(f"no schedule '{sid}'", "not_found") from None
    try:
        data = yaml.safe_load(raw)
    except yaml.YAMLError as e:
        raise DefinitionError(f"schedule '{sid}' is not readable YAML", "invalid") from e
    if not isinstance(data, dict):
        raise DefinitionError(f"schedule '{sid}' is not a mapping", "invalid")
    if data.get("id") != sid:
        raise DefinitionError(f"schedule '{sid}': its id does not match the file name", "invalid")
    return data, raw


def load(paths: AtlasPaths, sid: str) -> Definition:
    """One definition with its activation status, or a DefinitionError."""
    data, raw = _read(paths, sid)
    digest = sha256_bytes(raw)
    record = read_json(activation_file(paths, sid))
    active, why, at = False, "not activated", None
    if isinstance(record, dict):
        at = record.get("activated_at") if isinstance(record.get("activated_at"), int) else None
        if is_link(definition_file(paths, sid)):
            why = "the file is a link"
        elif record.get("digest") != digest or at is None:
            why = "the file was changed after it was approved"
        else:
            changed = _changed_command(paths, data, record.get("commands") or {})
            if changed is None:
                active, why = True, ""
            else:
                why = f"command '{changed}' was changed after it was approved"
    return Definition(sid, data, digest, active, why, at)


def load_all(paths: AtlasPaths) -> tuple[list[Definition], list[dict]]:
    """All schedule files sorted by name, plus unreadable ones as {'id', 'error'}."""
    defs, broken = [], []
    if paths.schedules.is_dir():
        for file in sorted(paths.schedules.glob("*.yaml")):
            try:
                defs.append(load(paths, file.stem))
            except Exception as e:
                broken.append({"id": file.stem, "error": str(e)})
    return defs, broken


def _activation_record(paths: AtlasPaths, data: dict, payload: bytes) -> bytes:
    """The JSON bytes of the activation record for one schedule text."""
    cmds = load_commands(paths)
    used = {s["command"]: command_digest(cmds[s["command"]]) for s in data.get("work") or []
            if s.get("kind") == "command" and s.get("command") in cmds}
    record = {"schema_version": 1, "id": data["id"], "digest": sha256_bytes(payload),
              "activated_at": int(time.time()), "commands": used}
    return json.dumps(record, indent=2, sort_keys=True).encode()


def stage_save(paths: AtlasPaths, data, *, activate: bool) -> dict:
    """Stage saving a schedule; with activate, also its activation record (high risk)."""
    worker_policy.check_not_worker()
    probs = problems(paths, data)
    if probs:
        raise DefinitionError("the schedule cannot be used: " + "; ".join(probs[:5]), "invalid", probs)
    sid = data["id"]
    payload = dump_yaml(data).encode()
    file, record = definition_file(paths, sid), activation_file(paths, sid)
    ops = [changes.Op("write", str(file), base=digest_path(file), data=payload, mode=0o600,
                      note=f"schedule definition '{sid}'")]
    if activate:
        ops.append(changes.Op("write", str(record), base=digest_path(record),
                              data=_activation_record(paths, data, payload), mode=0o600,
                              note=f"activate schedule '{sid}'"))
    reasons = approval_reasons(paths, data) if activate else []
    if digest_path(file) not in (None, sha256_bytes(payload)):        # without this, any MCP session could replace your schedule
        reasons.append(f"replaces the existing schedule '{sid}'")
    if not activate and (record.exists() or is_link(record)):
        reasons.append(f"switches the active schedule '{sid}' off")
        ops.append(changes.Op("delete", str(record), base=digest_path(record),
                              note=f"deactivate schedule '{sid}'"))
    return changes.stage(paths, "schedule.save", f"Save schedule '{sid}'", ops,
                         approval_reasons=reasons, meta={"schedule": sid}, risk="high" if activate else "low")


def stage_enable(paths: AtlasPaths, sid: str) -> dict:
    """Stage activation of the file as it is on disk: only the activation record is written."""
    worker_policy.check_not_worker()
    data, raw = _read(paths, sid)
    probs = problems(paths, data)
    if probs:
        raise DefinitionError("the schedule cannot be used: " + "; ".join(probs[:5]), "invalid", probs)
    record = activation_file(paths, sid)
    ops = [changes.Op("write", str(record), base=digest_path(record),
                      data=_activation_record(paths, data, raw), mode=0o600,
                      note=f"activate schedule '{sid}'")]
    return changes.stage(paths, "schedule.save", f"Enable schedule '{sid}'", ops,
                         approval_reasons=approval_reasons(paths, data), meta={"schedule": sid}, risk="high")


def stage_delete(paths: AtlasPaths, sid: str) -> dict:
    """Stage deleting the schedule and its activation record."""
    worker_policy.check_not_worker()
    ops = []
    for p in (definition_file(paths, sid), activation_file(paths, sid)):
        if p.exists() or is_link(p):
            ops.append(changes.Op("delete", str(p), base=digest_path(p), note=f"remove '{p.name}'"))
    if not ops:
        raise DefinitionError(f"no schedule '{sid}'", "not_found")
    return changes.stage(paths, "schedule.save", f"Delete schedule '{sid}'", ops, approval_reasons=[f"deletes the schedule '{sid}'"],
                         meta={"schedule": sid}, risk="low")


def disable(paths: AtlasPaths, sid: str) -> bool:
    """Remove the activation record at once; True when there was one."""
    worker_policy.check_not_worker()
    record = activation_file(paths, sid)
    if not (record.exists() or is_link(record)):
        return False
    record.unlink(missing_ok=True)
    return True
