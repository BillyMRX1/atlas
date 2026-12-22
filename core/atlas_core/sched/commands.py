"""Registered commands: argument building and sandboxed execution. A schedule names a command, never a command line."""
from __future__ import annotations

import re
from pathlib import Path

from .. import coordination, policy, vsandbox
from ..paths import AtlasPaths
from ..redact import redact

PLAIN = r"[A-Za-z0-9_.:/ -]{0,200}"
_PLACE = re.compile(r"\{([a-z][a-z0-9_]{0,30})\}")


class CommandError(ValueError):
    """The command must not run."""

    def __init__(self, message: str, code: str = "invalid"):
        super().__init__(message)
        self.code = code


def param_problems(entry: dict, params: dict | None) -> list[str]:
    """Why these parameters are not acceptable for this command."""
    spec, params, out = entry.get("params") or {}, params or {}, []
    out += [f"unknown parameter '{k}'" for k in sorted(set(params) - set(spec))]
    for name, p in spec.items():
        if name not in params:
            if p.get("required") and "default" not in p:
                out.append(f"parameter '{name}' is required")
            continue
        v, kind = params[name], p["type"]
        if kind == "integer":
            if not isinstance(v, int) or isinstance(v, bool):
                out.append(f"parameter '{name}' must be a whole number")
            elif v < p.get("minimum", v) or v > p.get("maximum", v):
                out.append(f"parameter '{name}' is outside {p.get('minimum')} to {p.get('maximum')}")
        elif kind == "boolean":
            if not isinstance(v, bool):
                out.append(f"parameter '{name}' must be true or false")
        elif not isinstance(v, str) or v.startswith("-") or not re.fullmatch(p.get("pattern") or PLAIN, v) or re.search(r"[\x00-\x1f]", v):
            out.append(f"parameter '{name}' is not an allowed value")
    return out


def build_argv(entry: dict, params: dict | None, output: Path) -> list[str]:
    """The exact argument list. Every value stays inside the one argument it was written in."""
    if bad := param_problems(entry, params):
        raise CommandError("; ".join(bad))
    values = {k: p["default"] for k, p in (entry.get("params") or {}).items() if "default" in p} | (params or {})
    text = {k: ("true" if v else "false") if isinstance(v, bool) else str(v) for k, v in values.items()} | {"output": str(output)}

    def fill(m: re.Match) -> str:
        if m[1] not in text:
            raise CommandError(f"the command uses '{{{m[1]}}}', which has no value")
        return text[m[1]]
    return [_PLACE.sub(fill, a) for a in entry["argv"]]


def run(paths: AtlasPaths, entry: dict, params: dict | None, *, root: Path, cwd: Path, output: Path, timeout: float) -> dict:
    """Run a registered command in the verification sandbox. The approval that activated the schedule was bound to
    this exact entry, so capabilities the entry asks for are the ones the owner saw."""
    argv = build_argv(entry, params, output)
    try:
        cap = vsandbox.effective(vsandbox.load_capabilities(paths.sandbox), entry)
    except vsandbox.SandboxUnavailable as e:
        return {"outcome": "failed", "category": e.code, "error": str(e)}
    lock = None
    if cap["project_writes"] and cap["workspace"] != "copy":
        allowed, why = policy.authorize_workspace(paths, root, need_write=True)
        if allowed is None:
            return {"outcome": "failed", "category": "workspace_unauthorized", "error": why}
        if (lock := coordination.lock_project(root, label="scheduled command", owner=str(paths.root))) is None:
            return {"outcome": "failed", "category": "project_busy", "error": "another run is writing in this project"}
    copy, inside = None, policy.closed_inside(paths, root)
    try:
        if cap["workspace"] == "copy":
            copy = vsandbox.disposable_copy(str(root), inside)
        base = copy or root
        r = vsandbox.run(argv, cap=cap, project_root=str(base), evidence_dir=output, cwd=str(base / cwd.relative_to(root)), timeout=timeout,
                         inside=None if copy else inside)
    except vsandbox.SandboxUnavailable as e:
        return {"outcome": "failed", "category": e.code, "error": str(e)}
    finally:
        coordination.unlock_project(lock)
        if copy:
            vsandbox.remove_tree(copy.parent)
    for name, text in (("stdout.txt", r.stdout), ("stderr.txt", r.stderr)):
        if text:
            vsandbox.safe_write(output, name, redact(text))
    if r.stopped:
        return {"outcome": "timed_out" if r.stopped == "timeout" else "failed", "category": "timeout" if r.stopped == "timeout" else r.stopped,
                "error": f"stopped: {r.stopped} limit", "exit_code": None}
    if r.returncode != 0:
        return {"outcome": "failed", "category": "nonzero_exit", "error": redact(r.stderr.strip()[-300:]) or f"exit code {r.returncode}", "exit_code": r.returncode}
    return {"outcome": "succeeded", "exit_code": 0, "verification": {"check": "exit code 0 of a registered command"}}
