"""The shared skills an agent was approved with. A worker gets exactly that content, whatever happens to the installed skill later.

The lifecycle record of an agent (state/agents/<slug>.json) holds one fingerprint per shared skill; the approved files are kept by
fingerprint in state/versions/skills. An agent's own skills and references are inside its folder and covered by its approved digest.
A key names its kind ("skill:<id>"), so that another kind of shared part can be added without a new format. Nothing here grants a permission.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from . import changes, config, skills
from .changes import Op
from .events import now_iso
from .fsutil import digest_path, sha256_tree
from .paths import AtlasPaths
from .platforms import is_link

KEY = "approved_dependencies"
HEX64 = re.compile(r"^[0-9a-f]{64}$")
NOT_CONTENT = (".provenance.yaml", ".DS_Store")        # where a skill came from, and what Finder leaves behind


class DependencyError(ValueError):
    code = "invalid"


def fingerprint(folder: Path) -> str | None:
    if is_link(folder) or not folder.is_dir():
        return None
    return sha256_tree(folder, skip=NOT_CONTENT)


def stored(paths: AtlasPaths, sid: str, digest: str) -> Path:
    return paths.versions / "skills" / sid / digest


def intact(paths: AtlasPaths, sid: str, digest: str) -> bool:
    """The kept copy is there, is no link, and has the content that its name says."""
    if not isinstance(digest, str) or not HEX64.fullmatch(digest):
        return False
    folder = stored(paths, sid, digest)
    return (not is_link(folder) and not is_link(folder.parent) and not is_link(folder.parent.parent)
            and fingerprint(folder) == digest)


def approved(paths: AtlasPaths, rec: dict | None, row: dict | None) -> dict | None:
    """The row of an installed skill (skills.list_skills) as this agent may use it: `path` leads to the approved copy, or
    `refused` says why there is none. Removing or switching off a skill still withdraws it from every agent."""
    if not row or not row["enabled"] or config.policy(paths)["delivery"]["shared_skills"] == "live":
        return row
    want = ((rec or {}).get(KEY) or {}).get(f"skill:{row['id']}")
    if not want:
        return {**row, "refused": ("unapproved", "this agent was approved without a fingerprint of it")}
    if not intact(paths, row["id"], want):
        return {**row, "refused": ("invalid", "the approved copy is missing or was changed")}
    return {**row, "path": str(stored(paths, row["id"], want)), "valid": True, "fingerprint": want, "newer": fingerprint(Path(row["path"])) != want}


def status(paths: AtlasPaths, agents: list[dict], only: str | None = None) -> list[dict]:
    """One row per agent and declared shared skill. `agents`: rows of agents.list_agents with their lifecycle record under `rec`."""
    installed = {s["id"]: s for s in skills.list_skills(paths)}
    out = []
    for a in agents:
        for sid in a["profile"].get("skills") or []:
            if only and sid != only:
                continue
            live, want = installed.get(sid), (a["rec"].get(KEY) or {}).get(f"skill:{sid}")
            now = fingerprint(Path(live["path"])) if live else None
            damaged = bool(want) and not intact(paths, sid, want)
            state = "removed" if not live else "damaged" if damaged else "unapproved" if not want else "approved" if now == want else "changed"
            earlier = [h["dependencies"].get(f"skill:{sid}") for h in a["rec"].get("history") or [] if h.get("dependencies")]
            out.append({"agent": a["slug"], "skill": sid, "state": state, "enabled": bool(live and live["enabled"]), "approved": want, "installed": now,
                        "earlier": [d for d in dict.fromkeys(earlier) if d and d != want]})
    return out


def describe(old: Path | None, new: Path) -> str:
    """What a reader of the approval should know at once; the full difference is in the preview."""
    def files(d: Path | None) -> dict:
        return {p.relative_to(d).as_posix(): digest_path(p) for p in d.rglob("*") if p.is_file() and p.name not in NOT_CONTENT} if d and d.is_dir() else {}

    def tools(d: Path | None) -> str:
        f = d / "SKILL.md" if d else None
        return str((skills.parse_frontmatter(f.read_text(errors="replace", encoding="utf-8"))[0] or {}).get("allowed-tools") or "") if f and f.is_file() else ""
    a, b = files(old), files(new)
    touched = sorted(f for f in b if a.get(f) != b[f])
    said = [f"{len(b)} file(s)"] if not a else [f"{n} file(s) {what}" for n, what in (
        (sum(f in a for f in touched), "changed"), (sum(f not in a for f in touched), "added"), (len(a.keys() - b.keys()), "removed")) if n]
    if other := [f for f in touched if not f.endswith((".md", ".txt"))]:
        said.append(f"scripts or data among them: {', '.join(other[:5])}" + (f" and {len(other) - 5} more" if len(other) > 5 else ""))
    if tools(new) != tools(old):
        said.append(f"it now asks a harness for these tools: {tools(new) or 'none'}")
    return "; ".join(said) or "same content"


def pin(paths: AtlasPaths, declared: list[str], rec: dict | None, *, renew: list[str] | None = None, to: str | None = None) -> tuple[dict, list[Op], list[str]]:
    """(fingerprints, operations that keep the files, one sentence per new content). A skill keeps its approved content unless it is
    named in `renew`; one without approved content gets the installed one. `to`: a fingerprint, or its beginning, that was approved before."""
    old, installed = (rec or {}).get(KEY) or {}, {s["id"]: s for s in skills.list_skills(paths)}
    pins, ops, news = {}, [], []
    for sid in declared:
        key, before = f"skill:{sid}", old.get(f"skill:{sid}")
        kept = stored(paths, sid, before) if before else None
        if before and sid not in (renew or []):
            pins[key] = before
            continue
        if to:
            found = [d for d in (paths.versions / "skills" / sid).glob("*") if len(to) >= 8 and d.name.startswith(to) and intact(paths, sid, d.name)]
            if len(found) != 1:
                raise DependencyError(f"no single approved version of '{sid}' begins with '{to}' (8 characters or more); see `{paths.command('agents dependencies')}`")
            source = found[0]
        elif (row := installed.get(sid)) and row["valid"]:
            source = Path(row["path"])
        else:
            raise DependencyError(f"shared skill '{sid}' is not installed or not valid")
        if is_link(source):
            raise DependencyError(f"shared skill '{sid}' is a symbolic link and cannot be pinned")
        digest = fingerprint(source)
        if not digest or not HEX64.fullmatch(digest):
            raise DependencyError(f"could not fingerprint shared skill '{sid}'")
        pins[key] = digest
        if digest != before or not intact(paths, sid, digest):
            at = stored(paths, sid, digest)
            ops.append(Op("copytree", str(at), base=digest_path(at), src=str(source), compare=str(kept) if kept and kept != at else None, note=f"approved content of shared skill {sid}"))
            news.append(f"shared skill '{sid}' ({digest[:12]}): {describe(kept if kept != at else None, source)}")
    return pins, ops, news


def plan_pin(paths: AtlasPaths, agents: list[dict], *, only: str | None = None, to: str | None = None, origin: str = "cli") -> dict:
    """Stage new approved content for these agents: the installed one, or an earlier approved one (`to`, with `only`). Always needs the owner."""
    if to and not only:
        raise DependencyError("an earlier version is chosen for one skill: name it")
    ops, reasons, changed = {}, [], []
    for a in agents:
        slug, rec, declared = a["slug"], a["rec"], a["profile"].get("skills") or []
        if a.get("status") in ("modified", "unsupported", "unregistered", "missing"):
            raise DependencyError(f"agent '{slug}' has status '{a.get('status')}' and cannot be pinned; revalidate via a draft first")
        if only and only not in declared:
            raise DependencyError(f"agent '{slug}' does not declare the shared skill '{only}'")
        keep = [s for s in declared if only and s != only and f"skill:{s}" not in (rec.get(KEY) or {})]       # not asked for: stays as it is
        pins, more, news = pin(paths, [s for s in declared if s not in keep], rec, renew=[only] if only else declared, to=to)
        if pins == (rec.get(KEY) or {}) and not news:
            continue
        f = paths.lifecycle / f"{slug}.json"
        entry = {"version": rec.get("version"), "at": now_iso(), "action": "dependencies", "origin": origin, "dependencies": pins}
        new = {**json.loads(f.read_text(encoding="utf-8")), KEY: pins, "history": (rec.get("history") or []) + [entry]}
        ops.update({o.path: o for o in more if o.path not in ops})
        ops[str(f)] = Op("write", str(f), base=digest_path(f), data=(json.dumps(new, indent=2, sort_keys=True) + "\n").encode(), mode=0o600, note="lifecycle: approved shared skills")
        reasons += [f"agent '{slug}': {n}" for n in news] or [f"agent '{slug}': forget shared skills it no longer declares"]
        changed.append(slug)
    if not changed:
        raise DependencyError("nothing to approve: these agents already have this content")
    return changes.stage(paths, "agent.dependencies", f"Approve shared skills for {len(changed)} agent(s)", list(ops.values()),
                         approval_reasons=reasons, meta={"agents": changed}, risk="medium")
