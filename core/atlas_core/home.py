"""The user's Atlas home: creating it, recognising it, and refusing one this code cannot handle."""
from __future__ import annotations

import os
import uuid

from .events import now_iso
from .fsutil import atomic_write, read_json, write_json
from .paths import AtlasPaths

HOME_SCHEMA = 1
MARKER = "atlas-home.json"
STARTER = {
    "config/policy.yaml": "# Your additions to the shipped limits (defaults/policy.yaml in the Atlas code). Tighter values apply at once;\n"
                          "# looser ones are ignored until you approve this file: atlas policy approve (with --home, if this is not ~/.atlas)\nschema_version: 1\nprotected_paths: []\n",
    "config/projects.yaml": "# Folders Atlas workers may use. Missing = denied. Change with: atlas projects set (with --home, if this is not ~/.atlas)\nschema_version: 1\nprojects: []\n",
    "config/providers.yaml": "# Turn on providers and describe your endpoints and models. Shipped facts: defaults/providers.yaml\nschema_version: 1\nproviders: {}\n",
    "config/verify_profiles.yaml": "# Your verification profiles, added to the shipped ones.\nschema_version: 1\nprofiles: {}\n",
    "config/qa_scenarios.yaml": "schema_version: 1\nbuilds: {}\nscenarios: {}\n",
    "mcp/registry.yaml": "# MCP servers. Secrets are references only (keychain:/file:/env:), never values.\nschema_version: 1\nservers: {}\n",
    "tools/registry.yaml": "schema_version: 1\ntools: {}\n",
}


def _fail(message: str, code: str, **details):
    from .api import AtlasError
    raise AtlasError(message, code, **details)


def info(paths: AtlasPaths) -> dict | None:
    return read_json(paths.root / MARKER)


def require(paths: AtlasPaths) -> dict:
    """Every operation except `init` starts here. There is no fallback to the code folder."""
    rec = info(paths)
    if rec is None:
        _fail(f"no Atlas home at {paths.root}; create one with `{paths.command('init')}`",
              "not_initialized")
    v = rec.get("home_schema")
    if not isinstance(v, int) or v > HOME_SCHEMA:
        _fail(f"the Atlas home at {paths.root} has format {v}, this Atlas supports up to {HOME_SCHEMA}; use a newer Atlas", "home_too_new")
    if v < HOME_SCHEMA:
        _fail(f"the Atlas home at {paths.root} has format {v} and needs upgrading to {HOME_SCHEMA}", "home_outdated")
    return rec


def init(paths: AtlasPaths) -> dict:
    """Create an empty, working home. Never overwrites: an existing home or a folder with content is refused."""
    if info(paths) is not None:
        _fail(f"{paths.root} is already an Atlas home", "exists")
    if paths.root.exists() and any(p.name != ".DS_Store" for p in paths.root.iterdir()):
        _fail(f"{paths.root} exists and is not empty; nothing was changed", "not_empty")
    paths.root.mkdir(parents=True, exist_ok=True)
    os.chmod(paths.root, 0o700)
    for rel, text in STARTER.items():
        atomic_write(paths.root / rel, text, 0o600)
    for d in (paths.agents, paths.global_skills):
        d.mkdir(parents=True, exist_ok=True)
    paths.ensure_private_dirs()
    rec = {"home_schema": HOME_SCHEMA, "home_id": uuid.uuid4().hex, "created_at": now_iso()}
    write_json(paths.root / MARKER, rec)          # last: an interrupted init is not mistaken for a home
    return {**rec, "path": str(paths.root)}
