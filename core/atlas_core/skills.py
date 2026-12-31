"""Shared skill registry in the open Agent Skills (SKILL.md) format."""
from __future__ import annotations

import re
from pathlib import Path

import yaml

from .fsutil import read_yaml, sha256_tree
from .paths import AtlasPaths
from .redact import contains_secret
from .platforms import is_link

NAME_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$")


def parse_frontmatter(text: str) -> tuple[dict | None, str, str | None]:
    """Return (frontmatter, body, error)."""
    if not text.startswith("---"):
        return None, text, "missing YAML frontmatter"
    parts = text.split("\n---", 1)
    if len(parts) != 2:
        return None, text, "unterminated frontmatter"
    head = parts[0][3:]
    body = parts[1].lstrip("-\n")
    try:
        fm = yaml.safe_load(head) or {}
    except yaml.YAMLError as e:
        return None, body, f"invalid YAML frontmatter: {e.__class__.__name__}"
    if not isinstance(fm, dict):
        return None, body, "frontmatter must be a mapping"
    return fm, body, None


def check_skill_dir(d: Path, expected_name: str | None = None) -> dict:
    """Deterministic SKILL.md validation (Agent Skills spec essentials)."""
    errors: list[str] = []
    warnings: list[str] = []
    skill_md = d / "SKILL.md"
    fm: dict = {}
    if is_link(d):
        warnings.append("skill directory is a symlink")
    if not skill_md.is_file():
        errors.append("SKILL.md missing")
    else:
        text = skill_md.read_text(errors="replace", encoding="utf-8")
        fm_, _body, err = parse_frontmatter(text)
        if err:
            errors.append(err)
        else:
            fm = fm_ or {}
            name = fm.get("name")
            desc = fm.get("description")
            if not isinstance(name, str) or not NAME_RE.match(name):
                errors.append("frontmatter 'name' must be lowercase letters/digits/hyphens (1-64)")
            elif (expected_name or d.name) != name:
                errors.append(f"frontmatter name '{name}' does not match directory '{expected_name or d.name}'")
            if not isinstance(desc, str) or not desc.strip():
                errors.append("frontmatter 'description' required")
            elif len(desc) > 1024:
                errors.append("description longer than 1024 characters")
        if contains_secret(text):
            errors.append("SKILL.md appears to contain a secret value")
        if len(text) > 200_000:
            warnings.append("SKILL.md is very large; prefer progressive references/")
    for p in d.rglob("*") if d.is_dir() else []:
        if is_link(p):
            errors.append(f"symlink inside skill not allowed: {p.relative_to(d)}")
    return {"name": fm.get("name") or d.name, "description": fm.get("description", ""),
            "errors": errors, "warnings": warnings, "valid": not errors}


def skills_state(paths: AtlasPaths) -> dict:
    return read_yaml(paths.config / "skills.yaml", {"disabled": []}) or {"disabled": []}


def list_skills(paths: AtlasPaths) -> list[dict]:
    disabled = set(skills_state(paths).get("disabled") or [])
    out = []
    entries = []
    if paths.atlas_skill.is_dir():
        entries.append(("atlas", paths.atlas_skill))
    if paths.global_skills.is_dir():
        entries += [("global", d) for d in sorted(paths.global_skills.iterdir()) if d.is_dir() and not d.name.startswith(".")]
    seen: dict[str, str] = {}
    for kind, d in entries:
        info = check_skill_dir(d)
        prov = read_yaml(d / ".provenance.yaml", {}) or {}
        dup = info["name"] in seen
        if dup:
            info["errors"].append(f"duplicate skill name (also {seen[info['name']]})")
            info["valid"] = False
        seen.setdefault(info["name"], str(d))
        out.append({
            "id": d.name, "kind": kind, "path": str(d), "name": info["name"],
            "description": info["description"], "valid": info["valid"],
            "errors": info["errors"], "warnings": info["warnings"],
            "enabled": d.name not in disabled, "digest": sha256_tree(d),
            "provenance": prov,
        })
    return out


def skill_ids(paths: AtlasPaths, only_usable: bool = True) -> set[str]:
    return {s["id"] for s in list_skills(paths) if not only_usable or (s["valid"] and s["enabled"])}


def get_skill(paths: AtlasPaths, skill_id: str, full: bool = False) -> dict | None:
    for s in list_skills(paths):
        if s["id"] == skill_id:
            if full:
                s["content"] = (Path(s["path"]) / "SKILL.md").read_text(errors="replace", encoding="utf-8")
                s["files"] = sorted(p.relative_to(s["path"]).as_posix() for p in Path(s["path"]).rglob("*") if p.is_file())
            return s
    return None
