"""Run-time approvals: the owner allows one exact action of one execution, once, for a limited time.

A grant is a small file that only an owner-approved change can write. It names the execution, the step and a
digest of the action. The first use is recorded in the database, so a copied or replayed file allows nothing new.
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import time
from pathlib import Path

from .. import changes
from ..changes import Op
from ..fsutil import digest_path, read_json
from ..paths import AtlasPaths
from . import records
from .store import Store
from ..platforms import is_link

_XID = re.compile(r"^x_[0-9a-f]{16}$")


def action_digest(execution: dict, step: dict, route_index: int | None) -> str:
    """Identity of what is approved: this run, this definition, this step and, for a route, this route."""
    body = {"execution": execution["id"], "definition": execution["digest"], "step": step, "route": route_index}
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


def grant_file(paths: AtlasPaths, xid: str, digest: str) -> Path:
    if not _XID.match(xid):
        raise ValueError("invalid execution id")
    return paths.scheduler / "grants" / f"{xid}-{digest[:16]}.json"


def describe(execution: dict, step: dict, route_index: int | None) -> str:
    name = execution["definition"].get("name", execution["schedule_id"])
    if route_index is None:
        return f"continue '{name}' after step '{step['id']}'"
    r = step["execution"]["routes"][route_index]
    return f"let '{name}' use {r['provider']}/{r['model']} for step '{step['id']}' of this run"


def stage(paths: AtlasPaths, execution: dict, step: dict, route_index: int | None, *, expires_at: int) -> dict:
    """Prepare the owner's decision. Nothing is allowed until the owner applies the change."""
    digest = action_digest(execution, step, route_index)
    f = grant_file(paths, execution["id"], digest)
    what = describe(execution, step, route_index)
    rec = {"schema_version": 1, "grant": secrets.token_hex(16), "execution": execution["id"], "step": step["id"],
           "route": route_index, "action_digest": digest, "expires_at": int(expires_at)}
    return changes.stage(paths, "schedule.approve", what[:1].upper() + what[1:],
                         [Op("write", str(f), base=digest_path(f), mode=0o600, data=(json.dumps(rec, sort_keys=True) + "\n").encode(),
                             note="valid once, for exactly this run and step")],
                         approval_reasons=[what], meta={"execution": execution["id"], "step": step["id"]}, risk="high")


def approved(paths: AtlasPaths, store: Store, execution: dict, step: dict, route_index: int | None, now: int | None = None) -> bool:
    """Was this exact action approved? A valid, unused grant is consumed here."""
    now = int(time.time()) if now is None else now
    digest = action_digest(execution, step, route_index)
    if records.approval_used(store._db, execution["id"], digest):
        return True
    f = grant_file(paths, execution["id"], digest)
    try:
        rec = read_json(f) if not is_link(f) else None
    except (OSError, ValueError):
        return False
    if not isinstance(rec, dict) or rec.get("execution") != execution["id"] or rec.get("action_digest") != digest:
        return False
    grant, expires = rec.get("grant"), rec.get("expires_at")
    if not isinstance(grant, str) or not re.fullmatch(r"[0-9a-f]{32}", grant) or not isinstance(expires, int) or expires <= now:
        return False
    return records.use_approval(store._db, grant, execution["id"], digest, now)
