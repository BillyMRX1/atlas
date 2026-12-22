"""Project continuity bundle (`.ai/` at the authorized project root).

* `handoff.md` — fixed sections (Objective, Completed, In progress / next action,
  Decisions, Tests and evidence, Unresolved issues and approval gates, Relevant files)
* `state.json` — {version, updated_at, updated_by, git:{branch, commit, dirty}}

Updates use optimistic concurrency: base_version must equal the current version,
otherwise `conflict` (no merge). Secret-looking content is rejected. Writes are
atomic and serialised by a lock kept in Atlas state (not in the project).
A handoff is information, never authorization. No transcripts, no reasoning.
"""
from __future__ import annotations

import hashlib
import os
import re
import subprocess
from pathlib import Path
from typing import Any

from . import policy as _policy
from .events import log_event, now_iso
from .fsutil import atomic_write, file_lock, read_json, write_json
from .paths import AtlasPaths
from .redact import contains_secret

# short aliases a harness can use instead of the full section titles
ALIASES = {"objective": 0, "completed": 1, "done": 1, "next": 2, "in_progress": 2, "decisions": 3,
           "tests": 4, "evidence": 4, "issues": 5, "gates": 5, "files": 6}

SECTIONS = [
    "Objective",
    "Completed",
    "In progress / next action",
    "Decisions",
    "Tests and evidence",
    "Unresolved issues and approval gates",
    "Relevant files",
]
MAX_SECTION_BYTES = 20_000
MAX_BY = 64
BUNDLE = ".ai"


def _fail(message: str, code: str, **details: Any):
    from .api import AtlasError
    raise AtlasError(message, code, **details)


def _project(paths: AtlasPaths, cwd: str | os.PathLike, need_write: bool) -> tuple[dict, Path]:
    p = Path(cwd).expanduser()
    if not p.is_dir():
        _fail(f"not a directory: {cwd}", "invalid")
    proj, why = _policy.authorize_workspace(paths, p, need_write=need_write)
    if proj is None:
        _fail(why, "workspace_unauthorized")
    return proj, Path(proj["root"])


def _bundle(root: Path) -> Path:
    b = root / BUNDLE
    if b.is_symlink():
        _fail(f"{b} is a symlink; refusing", "forbidden")
    for name in ("handoff.md", "state.json"):
        if (b / name).is_symlink():
            _fail(f"{b / name} is a symlink; refusing", "forbidden")
    return b


def git_info(root: Path) -> dict:
    """Read-only git facts. argv arrays, no shell; optional locks and fsmonitor
    hooks disabled so reading never writes to or executes from the repo."""
    env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG") if k in os.environ}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    base = ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-C", str(root)]

    def run(*args: str) -> str | None:
        try:
            r = subprocess.run(base + list(args), capture_output=True, text=True, timeout=5, env=env,
                               stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            return None
        return r.stdout.strip() if r.returncode == 0 else None

    if run("rev-parse", "--is-inside-work-tree") != "true":
        return {"branch": None, "commit": None, "dirty": None}
    # Only ref reads. `git status`/`diff` can execute repo-configured clean/smudge
    # filters, hooks or fsmonitor commands planted by a worker,
    # so working-tree dirtiness is deliberately not computed here.
    return {"branch": run("rev-parse", "--abbrev-ref", "HEAD"), "commit": run("rev-parse", "HEAD"),
            "dirty": None, "dirty_note": "not computed (avoids executing repo-configured git filters)"}


def parse_handoff(text: str) -> dict[str, str]:
    out = {s: "" for s in SECTIONS}
    cur = None
    buf: list[str] = []
    known = {s.lower(): s for s in SECTIONS}
    for line in text.splitlines():
        m = re.match(r"^##\s+(.+?)\s*$", line)
        if m and m.group(1).lower() in known:
            if cur:
                out[cur] = "\n".join(buf).strip()
            cur, buf = known[m.group(1).lower()], []
        elif cur:
            buf.append(line)
    if cur:
        out[cur] = "\n".join(buf).strip()
    return out


def render_handoff(project: str, sections: dict[str, str], state: dict) -> str:
    lines = [f"# Handoff — {project}", "",
             f"<!-- managed by Atlas: version {state['version']}, updated {state['updated_at']} by "
             f"{state['updated_by']}. Information, not authorization. No secrets, transcripts or reasoning. -->", ""]
    for s in SECTIONS:
        lines += [f"## {s}", "", sections.get(s, "").strip() or "_(none)_", ""]
    return "\n".join(lines)


def _lock_path(paths: AtlasPaths, root: Path) -> Path:
    return paths.state / "handoff" / (hashlib.sha256(str(root).encode()).hexdigest()[:24] + ".lock")


def read(paths: AtlasPaths, cwd: str) -> dict:
    proj, root = _project(paths, cwd, need_write=False)
    b = _bundle(root)
    st = read_json(b / "state.json", None) if (b / "state.json").is_file() else None
    hf = b / "handoff.md"
    sections = parse_handoff(hf.read_text(errors="replace")) if hf.is_file() else {s: "" for s in SECTIONS}
    for k in sections:
        sections[k] = sections[k] if sections[k] != "_(none)_" else ""
    return {"project": proj["id"], "root": str(root), "path": str(b), "exists": hf.is_file(),
            "version": int((st or {}).get("version", 0)), "updated_at": (st or {}).get("updated_at"),
            "updated_by": (st or {}).get("updated_by"), "git_recorded": (st or {}).get("git"),
            "git_now": git_info(root), "sections": sections, "section_names": SECTIONS,
            "access": proj["access"], "note": "a handoff is information, not authorization"}


def update(paths: AtlasPaths, cwd: str, base_version: int, sections: dict[str, str], by: str | None = None) -> dict:
    proj, root = _project(paths, cwd, need_write=True)
    if not isinstance(sections, dict) or not sections:
        _fail("sections must be a non-empty mapping of section name -> text", "invalid")
    known = {s.lower(): s for s in SECTIONS}
    known.update({a: SECTIONS[i] for a, i in ALIASES.items()})
    clean: dict[str, str] = {}
    for k, v in sections.items():
        name = known.get(str(k).strip().lower())
        if not name:
            _fail(f"unknown section '{k}'; allowed: {SECTIONS}", "invalid")
        if not isinstance(v, str) or len(v.encode()) > MAX_SECTION_BYTES:
            _fail(f"section '{name}' must be text under {MAX_SECTION_BYTES} bytes", "invalid")
        if contains_secret(v):
            log_event(paths, "handoff.update", project=proj["id"], status="refused", code="secret_detected")
            _fail(f"section '{name}' appears to contain a secret value; store references, never values",
                  "secret_detected")
        clean[name] = v
    by = (by or "unknown")[:MAX_BY]
    if contains_secret(by):
        _fail("updated_by looks like a secret", "secret_detected")
    try:
        base = int(base_version)
    except (TypeError, ValueError):
        _fail("base_version must be an integer", "invalid")
    b = _bundle(root)
    with file_lock(_lock_path(paths, root)):
        st = read_json(b / "state.json", None) if (b / "state.json").is_file() else None
        cur = int((st or {}).get("version", 0))
        if base != cur:
            log_event(paths, "handoff.update", project=proj["id"], status="conflict", base=base, current=cur)
            _fail(f"handoff changed since you read it (base {base}, current {cur}); re-read and re-apply",
                  "conflict", current_version=cur, base_version=base)
        hf = b / "handoff.md"
        existing = parse_handoff(hf.read_text(errors="replace")) if hf.is_file() else {s: "" for s in SECTIONS}
        existing = {k: ("" if v == "_(none)_" else v) for k, v in existing.items()}
        existing.update(clean)
        new_state = {"version": cur + 1, "updated_at": now_iso(), "updated_by": by, "git": git_info(root)}
        b.mkdir(exist_ok=True)
        atomic_write(hf, render_handoff(proj["id"], existing, new_state) + "\n", 0o644)
        write_json(b / "state.json", new_state, 0o644)
    log_event(paths, "handoff.update", project=proj["id"], status="updated", version=new_state["version"],
              sections=sorted(clean), by=by)
    return {"project": proj["id"], "path": str(b), "version": new_state["version"], "previous_version": cur,
            "updated_sections": sorted(clean), "state": new_state}
