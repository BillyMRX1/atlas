"""Optional example agents and skills (starter/). Read-only here; adding one copies it into the user's home through
the ordinary draft, validation and approval steps, and from then on Atlas never updates or replaces the copy."""
from __future__ import annotations

from . import agents, skills
from .agents import AgentError
from .fsutil import read_yaml
from .paths import AtlasPaths


def entries(paths: AtlasPaths) -> list[dict]:
    base, out = paths.source / "starter", []
    for f in sorted((base / "agents").glob("*/profile.yaml")):
        out.append({"id": f.parent.name, "kind": "agent", "description": read_yaml(f, {}).get("description", ""),
                    "installed": (paths.agents / f.parent.name).exists(), "path": str(f.parent)})
    for f in sorted((base / "skills").glob("*/SKILL.md")):
        info = skills.check_skill_dir(f.parent, expected_name=f.parent.name)
        out.append({"id": f.parent.name, "kind": "skill", "description": info.get("description", ""),
                    "installed": (paths.global_skills / f.parent.name).exists(), "path": str(f.parent)})
    return out


def pick(paths: AtlasPaths, item_id: str) -> dict:
    e = next((e for e in entries(paths) if e["id"] == item_id), None)
    if e is None:
        raise AgentError(f"no starter item '{item_id}'; see `{paths.command('starter list')}`")
    if e["installed"]:
        raise AgentError(f"'{item_id}' is already in your home; Atlas does not replace it")
    return e


def files(entry: dict) -> dict[str, str]:
    from pathlib import Path
    d = Path(entry["path"])
    return {f.relative_to(d).as_posix(): f.read_text(encoding="utf-8") for f in sorted(d.rglob("*")) if f.is_file()}


__all__ = ["agents", "entries", "files", "pick"]
