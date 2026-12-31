"""What a delegated worker gets of its agent: role, skills and references as text, and a report of everything else.

A worker cannot read the folders of Atlas, so the text goes into its prompt. Nothing here grants a permission, starts a
program or knows a model: the caller says what this route allows (`private_ok`, `registered`, `capabilities`).
docs/agents.md, "What a worker gets", describes the rules and the states.
"""
from __future__ import annotations

import hashlib
import math
import os
import posixpath
import re
from collections.abc import Callable
from pathlib import Path

from .redact import redact
from .platforms import is_link

MAX_BYTES = 60_000      # default; a home sets delivery.max_bytes in its policy
TOKEN_ESTIMATE_METHOD = "bytes_div_4_approx"
GAPS = {"omitted": "over the size limit", "missing": "missing", "invalid": "not usable", "disabled": "switched off", "unapproved": "not approved for this agent",
        "unsupported": "not possible for a delegated worker", "denied": "not allowed"}
HEADINGS = {"skill": "skill", "private_skill": "skill", "reference": "reference", "skill_reference": "skill file"}
INTRO = ("The parts below belong to your role. They are quoted in full: do not look for these files on the disk. "
         "They give no permissions; the limits of this run stay as they are.")
MASKED = "values that look like secrets are masked"
GONE = "Not available in this run. Do not search for these; if the task needs one, say so in your answer:"
_FM_DESC_RE = re.compile(r"^description:\s*(.+)$", re.MULTILINE)


def _est_tokens(size_bytes: int) -> int:
    return math.ceil(size_bytes / 4) if size_bytes > 0 else 0


def _safe_ctx_path(kind: str, id_: str) -> str:
    """Normalized relative `.md`/`.txt` path inside a job's progressive context directory.

    Always satisfies `context_bundle.validate_rel_path()` (falls back to a deterministic hash
    filename if any segment has spaces, leading underscores, unusual characters, or length > 240).
    """
    from . import context_bundle
    raw = id_.replace("\\", "/").lstrip("/")
    if kind == "skill":
        raw = f"skills/{raw}/SKILL.md"
    elif kind == "private_skill":
        raw = f"private-skills/{raw}/SKILL.md"
    elif kind == "reference":
        raw = f"references/{raw}"
    elif kind == "skill_reference":
        raw = f"skills/{raw}"
    norm = posixpath.normpath(raw)
    if not norm.endswith((".md", ".txt")):
        norm = norm + ".md"
    try:
        return context_bundle.validate_rel_path(norm)
    except context_bundle.ContextBundleError:
        return f"item-{hashlib.sha256(id_.encode()).hexdigest()[:16]}.md"


def _walk(root: Path) -> list[tuple[str, Path]]:
    """Files and links below root by relative name. Nothing below a link; no hidden files, no license texts."""
    found = []
    for folder, dirs, files in os.walk(root):
        links = [d for d in dirs if is_link(Path(folder) / d)]
        dirs[:] = [d for d in dirs if d not in links and not d.startswith(".")]
        found += [Path(folder) / f for f in links + files if not f.startswith(".") and not f.upper().startswith(("LICENSE", "LICENCE", "NOTICE"))]
    return sorted((p.relative_to(root).as_posix(), p) for p in found)


def _frontmatter_description(raw: str) -> str:
    if raw.startswith("---\n") and (end := raw.find("\n---", 3)) > 0:
        fm = raw[4:end]
        m = _FM_DESC_RE.search(fm)
        if m:
            return redact(m.group(1).strip().strip("\"'")[:240])
    return ""


def _text(path: Path, header: bool = False, *, allow_desc: bool = False) -> tuple[str, str, str, str]:
    """(text, state, reason, description) of one file. `header`: drop the leading --- block of a SKILL.md.

    `allow_desc`: extract YAML frontmatter `description:` only when safe for metadata (never copy body text from
    private or reference files into delivery records or logs).
    """
    if is_link(path):
        return "", "invalid", "a symbolic link", ""
    if not path.is_file():
        return "", "missing", f"no {path.name}", ""
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return "", "invalid", "not UTF-8 text", ""
    desc = _frontmatter_description(raw) if (header and allow_desc) else ""
    text = raw
    if header and text.startswith("---\n") and (end := text.find("\n---", 3)) > 0:
        text = text[end + 4:].lstrip("-")
    text = text.strip()
    safe = redact(text)         # documentation often has lines that only look like a secret: mask them, do not withhold the file
    return (safe, "delivered", "" if safe == text else MASKED, desc) if text else ("", "invalid", "empty", desc)


def _skill(kind: str, sid: str, agent_dir: Path, info: dict | None) -> tuple[Path | None, str, str, str, str]:
    """(folder, main text, state, reason, description). The folder is None if nothing of this skill may be read."""
    if kind == "skill":
        if not info:
            return None, "", "missing", "no such shared skill", ""
        if not info.get("enabled"):
            return None, "", "disabled", "the shared skill is switched off", ""
        if info.get("refused"):
            return None, "", *info["refused"], ""
        if not info.get("valid"):
            return None, "", "invalid", "the shared skill is not valid", ""
        folder = Path(info["path"])
    else:
        folder = agent_dir / "skills" / sid
        if "/" in sid or ".." in sid:
            return None, "", "invalid", "not a plain folder name", ""
    if is_link(folder) or is_link(folder.parent):
        return None, "", "invalid", "a symbolic link", ""
    text, state, reason, desc = _text(folder / "SKILL.md", header=True, allow_desc=(kind == "skill"))
    return (folder if state == "delivered" else None), text, state, reason, desc


def collect(profile: dict, agent_dir: Path, shared: Callable[[str], dict | None], *, role: str = "", select: list[str] | None = None,
            max_bytes: int = MAX_BYTES, private_ok: bool = True, registered: Callable[[str], bool] = lambda tool: False,
            capabilities: dict[str, tuple[str, str]] | None = None, progressive: bool = False) -> dict:
    """The report, with the text for the prompt under `text`. `select`: what the caller chose (None: all): a skill, or one
    file of it as skill/references/file.md, which then comes without the skill's other files. Raises ValueError for anything the agent does not have.

    When `progressive=True`, optional/overflow text parts are exposed via `progressive_items` for a read-only job context
    directory instead of being lost as `omitted`. Mandatory (`required`) and explicitly `selected` parts must still fit
    inline within `max_bytes` or the run is `blocked`.

    Spare room is never filled with a random part of a skill: its extra files come all together or not at all, except those that are
    required or chosen by name."""
    agent_dir = Path(agent_dir)
    declared = [("skill", s) for s in profile.get("skills") or []] + [("private_skill", s) for s in profile.get("private_skills") or []]
    chosen = None if select is None else list(dict.fromkeys(select))
    files = {c for c in chosen or [] if "/" in c}
    picked, by_file = {c.split("/")[0] for c in chosen or []}, {c.split("/")[0] for c in files}
    if unknown := sorted(picked - {sid for _, sid in declared}):
        raise ValueError(f"the agent does not declare: {', '.join(unknown)}")
    need = {k: list((profile.get("required") or {}).get(k) or []) for k in ("skills", "references", "mcp_tools")}
    entries: list[tuple[tuple, dict, str]] = []          # (order, row, text)

    def add(order: tuple, kind: str, id_: str, text: str, state: str, reason: str = "", *, private: bool = False,
            required: bool = False, selected: bool = False, description: str = "", selection_reason: str = "", **more) -> None:
        if private and not private_ok and state != "not_selected":
            text, state, reason = "", "denied", "private parts may not go to this provider"
        entries.append((order, {"kind": kind, "id": id_, "required": required, "selected": selected, "private": private,
                                "state": state, "reason": reason, "bytes": 0, "estimated_tokens": 0, "sha256": None,
                                "delivery_method": "none", "availability": state,
                                "selection_reason": selection_reason or ("required" if required else "selected" if selected else "declared"),
                                "description": description, "read_evidence": None, **more}, text))

    def add_file(order: tuple, kind: str, id_: str, path: Path, private: bool, *, sel_reason: str = "", **more) -> None:
        required = id_ in need["references"]
        text, state, reason, desc = _text(path)
        add((1, 1, need["references"].index(id_)) if required else order, kind, id_, text, state, reason,
            private=private, required=required, description=desc,
            selection_reason="required_reference" if required else sel_reason, **more)

    add((0,), "role", str(profile.get("instructions") or "AGENT.md"), role, "delivered",
        description="Agent role instructions", selection_reason="role")
    for n, (kind, sid) in enumerate(declared):
        private, required, selected = kind == "private_skill", sid in need["skills"], sid in picked
        wanted = chosen is None or required or selected
        info = shared(sid) if kind == "skill" else None
        folder, text, state, reason, desc = _skill(kind, sid, agent_dir, info)
        version = {"fingerprint": info["fingerprint"], "newer": info["newer"]} if folder and "newer" in (info or {}) else {}
        if wanted:
            sel_reason = "required_skill" if required else "explicit_selection" if selected else "declared_skill"
            add((1, 0, need["skills"].index(sid), n) if required else (2, n), kind, sid, text, state, reason,
                private=private, required=required, selected=selected, description=desc, selection_reason=sel_reason, **version)
        else:
            add((2, n), kind, sid, "", "not_selected", "the caller chose other skills", private=private,
                description=desc, selection_reason="not_selected")
        rest = 0
        for rel, path in _walk(folder) if folder else []:
            if rel in ("SKILL.md", "README.md", "CHANGELOG.md"):
                continue
            if not (rel.startswith("references/") or rel.endswith(".md") or is_link(path)):
                rest += 1
            elif (named := f"{sid}/{rel}" in files) or f"{sid}/{rel}" in need["references"] or (wanted and sid not in by_file):
                # References of required skills rank ahead of optional skills (order (1, 3, ...))
                if named:
                    ord_key = (2, n, rel)
                elif required:
                    ord_key = (1, 3, need["skills"].index(sid), n, rel)
                else:
                    ord_key = (4, n, rel)
                add_file(ord_key, "skill_reference", f"{sid}/{rel}", path, private, selected=named,
                         sel_reason="explicit_selection" if named else "required_skill_reference" if required else "declared_skill_reference",
                         **({"approved_fingerprint": info["fingerprint"]} if folder and "fingerprint" in (info or {}) else {}))
            elif wanted:
                add((4, n, rel), "skill_reference", f"{sid}/{rel}", "", "not_selected", "the caller chose other files of this skill",
                    private=private, selection_reason="other_files_selected")
        if rest and wanted:
            add((5, n), "skill_files", sid, "", "unsupported",
                f"{rest} non-text file(s) (scripts, metadata, images, or data) not sent or auto-executed; markdown instructions unaffected",
                private=private, selection_reason="non_text_asset")
    refs = agent_dir / "references"
    for rel, path in [("references", refs)] if is_link(refs) else _walk(refs):
        add_file((3, rel), "reference", rel, path, True, sel_reason="agent_reference")

    permissions, caps = profile.get("permissions") or {}, capabilities or {}
    for key, kind in (("mcp_tools", "mcp_tool"), ("tools", "tool")):
        for n, entry in enumerate(permissions.get(key) or []):
            name, denied = str(entry.get("tool")), entry.get("access") == "deny"
            more = {"registered": bool(registered(name)), "granted": not denied, "offered": False, "invoked": False} if kind == "mcp_tool" else {}
            add((6, kind, n), kind, name, "", "denied" if denied else "unsupported", "denied by the agent's profile" if denied else "workers get no Atlas tools",
                required=kind == "mcp_tool" and name in need["mcp_tools"], access=entry.get("access"),
                selection_reason="permission_declaration", **more)
    for n, name in enumerate(profile.get("requirements") or []):
        add((7, n), "capability", name, "", *caps.get(name, ("unverified", "not checked")),
            selection_reason="capability_requirement")
    have = {(k, r["id"]) for _, r, _ in entries for k in (r["kind"], {"private_skill": "skill", "skill_reference": "reference"}.get(r["kind"]))}
    for key, kind in (("skills", "skill"), ("references", "reference"), ("mcp_tools", "mcp_tool")):
        for name in need[key]:
            if (kind, name) not in have:
                add((1, 2, name), kind, name, "", "missing", "required, but not declared by the agent", required=True,
                    selection_reason="missing_required")

    entries.sort(key=lambda e: e[0])
    together: dict[str, list[tuple[dict, int, str]]] = {}          # extra files of a skill that nobody named
    for _, r, text in entries:
        if r["kind"] == "skill_reference" and r["state"] == "delivered" and not (r["required"] or r["selected"]):
            together.setdefault(r["id"].split("/")[0], []).append((r, len(text.encode()), text))
    main = {r["id"]: r for _, r, _ in entries if r["kind"] in ("skill", "private_skill")}
    if unknown := sorted(f for f in files - {r["id"] for _, r, _ in entries} if main[f.split("/")[0]]["state"] == "delivered"):
        raise ValueError(f"no such file to read in these skills: {', '.join(unknown)}")

    # Pre-check mandatory byte total for clearer overflow diagnostics
    mandatory_bytes = sum(len(text.encode()) for _, r, text in entries if r["kind"] != "role" and r["required"] and r["state"] == "delivered")
    mandatory_overflow = mandatory_bytes > max_bytes

    used, blocks = 0, []
    seen_sha: dict[str, str] = {}
    progressive_items: list[dict] = []
    prog_paths_used: set[str] = set()

    def queue_progressive(row: dict, text: str, why: str) -> None:
        encoded = text.encode()
        digest = hashlib.sha256(encoded).hexdigest()
        rel = _safe_ctx_path(row["kind"], row["id"])
        if rel.lower() in prog_paths_used:
            stem, ext = posixpath.splitext(rel)
            rel = f"{stem}-{digest[:8]}{ext}"
        prog_paths_used.add(rel.lower())
        row.update(state="available_on_demand", availability="available_on_demand",
                   delivery_method="progressive_file", reason=why,
                   bytes=len(encoded), estimated_tokens=_est_tokens(len(encoded)),
                   sha256=digest, progressive_path=rel,
                   read_evidence={"observed": False, "source": None})
        progressive_items.append({
            "path": rel,
            "kind": row["kind"],
            "id": row["id"],
            "text": text,
            "sha256": digest,
            "bytes": len(encoded),
            "description": row.get("description", ""),
            "approved_fingerprint": row.get("fingerprint") or row.get("approved_fingerprint"),
            "required": row["required"],
        })

    for _, r, text in entries:
        if r["state"] != "delivered":
            continue
        encoded = text.encode()
        size = len(encoded)
        digest = hashlib.sha256(encoded).hexdigest()
        if r["kind"] != "role" and digest in seen_sha and not (r["required"] or r["selected"]):
            r.update(state="delivered", availability="prepared", delivery_method="inline",
                     bytes=0, estimated_tokens=0, sha256=digest, deduplicated_of=seen_sha[digest],
                     reason=f"identical content already included via {seen_sha[digest]}")
            continue
        if group := together.pop(r["id"].split("/")[0], None) if r["kind"] == "skill_reference" and not (r["required"] or r["selected"]) else None:
            total = sum(n for _, n, _ in group)
            if main[r["id"].split("/")[0]]["state"] != "delivered":
                if progressive and not (main[r["id"].split("/")[0]]["state"] == "denied"):
                    for x, _, xt in group:
                        queue_progressive(x, xt, "the skill itself was not inlined; available on demand in job context")
                else:
                    for x, _, _ in group:
                        x.update(state="omitted", availability="omitted", delivery_method="none", reason="the skill itself was not delivered")
                continue
            if used + total > max_bytes:
                if progressive:
                    for x, _, xt in group:
                        queue_progressive(x, xt, f"{len(group)} extra file(s) of this skill are {total} bytes together, {max_bytes - used} left of {max_bytes}; available on demand")
                else:
                    for x, _, _ in group:
                        x.update(state="omitted", availability="omitted", delivery_method="none",
                                 reason=f"{len(group)} extra file(s) of this skill are {total} bytes together, {max_bytes - used} left of {max_bytes}; choose the ones you need by name")
                continue
        if r["kind"] != "role":
            if used + size > max_bytes:
                if progressive and not (r["required"] or r["selected"]):
                    queue_progressive(r, text, f"{size} bytes exceeds remaining {max_bytes - used} of {max_bytes}; available on demand")
                    continue
                r.update(state="omitted", availability="omitted", delivery_method="none",
                         reason=f"{size} bytes, {max_bytes - used} left of {max_bytes}")
                continue
            used += size
            seen_sha.setdefault(digest, r["id"])
            blocks.append(f"### {HEADINGS[r['kind']]}: {r['id']}\n\n{text}\n")
        r.update(bytes=size, estimated_tokens=_est_tokens(size), sha256=digest,
                 delivery_method="inline", availability="prepared")
    rows = [r for _, r, _ in entries]
    blocked = [f"{r['kind']} {r['id']} ({'required' if r['required'] else 'chosen'}): {r['reason']}" for r in rows
               if (r["required"] or r["selected"]) and r["state"] != "delivered"]
    if mandatory_overflow and blocked:
        blocked.insert(0, f"mandatory context totals {mandatory_bytes} bytes, exceeding delivery limit of {max_bytes} bytes")
    if blocked:
        # Nothing will be dispatched when blocked; avoid claiming assembled parts were delivered.
        for r in rows:
            if r["state"] == "delivered":
                r["state"] = "prepared"
                r["availability"] = "blocked"
            elif r["state"] == "available_on_demand":
                r["availability"] = "blocked"
        progressive_items = []
    mandatory_complete = not any(r["required"] and r["state"] not in ("delivered", "prepared") for r in rows)
    non_text_omitted_count = sum(1 for r in rows if r["kind"] == "skill_files" and r["state"] == "unsupported")
    text_complete = not any(
        r["kind"] in ("role", "skill", "private_skill", "reference", "skill_reference") and r["state"] in ("omitted", "missing", "invalid", "disabled", "unapproved", "denied")
        for r in rows
    )
    gone = _groups(rows, hide=not private_ok, chosen=True)
    out = ["\n\n---\n"] if blocks or gone else []
    out += [INTRO + "\n", *blocks] if blocks else []
    out += [GONE + "\n" + "".join(f"- {line}\n" for line in gone)] if gone else []
    report = {
        "state": "blocked" if blocked else "partial" if _groups(rows) else "complete",
        "stage": "prepared", "dispatched": False, "received": None,
        "bytes": used, "max_bytes": max_bytes,
        "estimated_tokens": _est_tokens(used),
        "estimate_method": TOKEN_ESTIMATE_METHOD,
        "mandatory_complete": mandatory_complete,
        "mandatory_bytes": mandatory_bytes,
        "text_complete": text_complete,
        "non_text_omitted_count": non_text_omitted_count,
        "progressive_count": len(progressive_items),
        "progressive_bytes": sum(i["bytes"] for i in progressive_items),
        "selection": chosen, "parts": rows, "blocked": blocked, "text": "\n".join(out),
    }
    if progressive:
        report["progressive_items"] = progressive_items
    return report


def manifest(report: dict) -> dict:
    """Compact machine-readable context manifest without inline body text."""
    return {
        "state": report.get("state"),
        "stage": report.get("stage"),
        "dispatched": report.get("dispatched"),
        "bytes": report.get("bytes", 0),
        "max_bytes": report.get("max_bytes", MAX_BYTES),
        "estimated_tokens": report.get("estimated_tokens", _est_tokens(int(report.get("bytes", 0)))),
        "estimate_method": report.get("estimate_method", TOKEN_ESTIMATE_METHOD),
        "mandatory_complete": report.get("mandatory_complete"),
        "mandatory_bytes": report.get("mandatory_bytes", 0),
        "text_complete": report.get("text_complete"),
        "non_text_omitted_count": report.get("non_text_omitted_count", 0),
        "progressive_count": report.get("progressive_count", 0),
        "progressive_bytes": report.get("progressive_bytes", 0),
        "selection": report.get("selection"),
        "blocked": list(report.get("blocked") or []),
        "parts": [
            {k: v for k, v in p.items() if k != "text"}
            for p in report.get("parts") or []
        ],
    }


def render_manifest_md(report: dict) -> str:
    """Human-readable summary of a delivery report / context manifest."""
    lines = [
        f"Context delivery: **{report.get('state')}** "
        f"(inline {report.get('bytes', 0)} / {report.get('max_bytes', MAX_BYTES)} B, "
        f"~{report.get('estimated_tokens', 0)} est. tokens [{report.get('estimate_method', TOKEN_ESTIMATE_METHOD)}])",
        f"- Mandatory complete: `{report.get('mandatory_complete')}` ({report.get('mandatory_bytes', 0)} B)",
        f"- Text complete: `{report.get('text_complete')}` | Non-text assets excluded: `{report.get('non_text_omitted_count', 0)}`",
        f"- On-demand progressive items: `{report.get('progressive_count', 0)}` ({report.get('progressive_bytes', 0)} B)",
        "",
        "| Kind | ID | Req | Sel | Method | State | Bytes | Reason |",
        "|---|---|---|---|---|---|---:|---|",
    ]
    for p in report.get("parts") or []:
        lines.append(
            f"| {p.get('kind')} | {p.get('id')} | {'yes' if p.get('required') else 'no'} | "
            f"{'yes' if p.get('selected') else 'no'} | {p.get('delivery_method', 'none')} | "
            f"{p.get('state')} | {p.get('bytes', 0)} | {p.get('reason', '')} |"
        )
    if report.get("blocked"):
        lines += ["", "**Blocked:**", *[f"- {b}" for b in report["blocked"]]]
    return "\n".join(lines) + "\n"


def _groups(rows: list[dict], *, hide: bool = False, chosen: bool = False) -> list[str]:
    """One line per kind and state of what the worker does not get. `hide`: only count private parts. `chosen`: also name the
    skills that the caller left out. A denied tool and a capability are no gap."""
    groups: dict[tuple, list[dict]] = {}
    for r in rows:
        if r["kind"] != "capability" and r.get("access") != "deny" and (r["state"] in GAPS or (chosen and r["state"] == "not_selected")):
            groups.setdefault((r["kind"], r["state"], hide and r["private"]), []).append(r)
    lines = []
    for (kind, state, hidden), g in groups.items():
        what = f"{len(g)} private part(s)" if hidden else kind.replace("_", " ") + " " + ", ".join(r["id"] for r in g[:5]) + (f" and {len(g) - 5} more" if len(g) > 5 else "")
        lines.append(f"{what}: {GAPS.get(state, 'not chosen for this task')}" + (f" ({g[0]['reason']})" if len(g) == 1 and not hidden and state in GAPS else ""))
    return lines


def notes(report: dict) -> list[str]:
    """What did not arrive, for the job's notes."""
    masked = [f"{r['kind'].replace('_', ' ')} {r['id']}: {MASKED}" for r in report["parts"] if r["reason"] == MASKED]
    newer = [r["id"] for r in report["parts"] if r.get("newer") and r["state"] == "delivered"]
    return ["not delivered: " + line for line in _groups(report["parts"])] + masked + (
        [f"the approved version was used, a different one is installed: {', '.join(newer)}"] if newer else [])
