"""Who owns a project's plan: the private lease, the sessions bound to it, and the refusal of everybody else.

The secret of a lease lives only in the owner's session; Atlas keeps its hash in state/continuity. `.ai/tasks.json` names the
owner for people to read, and is never trusted for a decision here. The operations that change a lease are in `continuity`.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path

from . import handoff, owned
from .errors import fail as _fail
from .events import now_iso
from .fsutil import atomic_write, read_json
from .paths import AtlasPaths
from .platforms import is_link

ENV_SESSION_VAR = "ATLAS_CONTINUITY_SESSION"
MIN_SESSION_ID_LEN = 16
MAX_SESSION_ID_LEN = 128
_SESSION_RE = re.compile(r"^[A-Za-z0-9._:-]+$")
MAX_HISTORY = 10


def lease_file(paths: AtlasPaths, root: Path) -> Path:
    key = hashlib.sha256(str(root.resolve()).encode()).hexdigest()[:24]
    d = paths.state / "continuity"
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    return d / f"{key}.json"


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def env_session_id() -> str | None:
    """Return a validated trusted session identifier from ATLAS_CONTINUITY_SESSION, or None.
    Short, blank, or malformed values are rejected."""
    raw = os.environ.get(ENV_SESSION_VAR)
    if not raw:
        return None
    val = raw.strip()
    if len(val) < MIN_SESSION_ID_LEN or len(val) > MAX_SESSION_ID_LEN or not _SESSION_RE.match(val):
        return None
    return val


def resolve_cli_session_id(caller: str | None) -> str | None:
    """Resolve a verifiable session binding id for CLI calls.
    Prefers ATLAS_CONTINUITY_SESSION; otherwise binds to (caller, ppid, parent_start_time).
    NEVER falls back to caller harness name alone."""
    env_sid = env_session_id()
    if env_sid:
        return f"env:{env_sid}"
    ppid = os.getppid()
    if ppid and ppid > 1:
        started = owned.process_started(ppid)
        if started:
            actor = (caller or "cli")[:handoff.MAX_BY]
            return f"ppid:{actor}:{ppid}:{started}"
    return None


def _session_dir(paths: AtlasPaths) -> Path:
    d = paths.state / "continuity" / "sessions"
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    return d


def _session_file(paths: AtlasPaths, root: Path, session_id: str) -> Path:
    key = hashlib.sha256(f"{root.resolve()}|{session_id}".encode("utf-8")).hexdigest()[:24]
    sf = _session_dir(paths) / f"{key}.json"
    if is_link(sf):
        _fail(f"{sf} is a symlink; refusing", "forbidden")
    return sf


def bind_session(paths: AtlasPaths, root: Path, session_id: str, *, caller: str,
                  lease_id: str, generation: int, lease_token: str, lease_until: str) -> None:
    """Persist an opaque lease binding inside private Atlas state (0o600), never in model text."""
    rec = {
        "root_sha256": token_hash(str(root.resolve())),
        "session_id_sha256": token_hash(session_id),
        "caller": caller[:handoff.MAX_BY],
        "lease_id": lease_id,
        "generation": generation,
        "lease_token": lease_token,
        "lease_until": lease_until,
        "bound_at": now_iso(),
    }
    atomic_write(_session_file(paths, root, session_id), json.dumps(rec, indent=2, sort_keys=True) + "\n", 0o600)


def lookup_session_binding(paths: AtlasPaths, root: Path, session_id: str | None) -> dict | None:
    if not session_id:
        return None
    sf = _session_file(paths, root, session_id)
    if not sf.is_file():
        return None
    rec = read_json(sf, None)
    if not isinstance(rec, dict):
        return None
    if rec.get("session_id_sha256") != token_hash(session_id):
        return None
    if rec.get("root_sha256") != token_hash(str(root.resolve())):
        return None
    return rec


def has_other_session_for_lease(paths: AtlasPaths, root: Path, lease_token_sha256: str | None) -> bool:
    if not lease_token_sha256:
        return False
    d = paths.state / "continuity" / "sessions"
    if not d.is_dir():
        return False
    root_hash = token_hash(str(root.resolve()))
    for sf in d.glob("*.json"):
        if is_link(sf):
            continue
        rec = read_json(sf, None)
        if not isinstance(rec, dict) or rec.get("root_sha256") != root_hash:
            continue
        tok = rec.get("lease_token")
        if isinstance(tok, str) and hmac.compare_digest(token_hash(tok), lease_token_sha256):
            return True
    return False


def clear_project_sessions(paths: AtlasPaths, root: Path, *, keep_token_sha256: str | None = None) -> int:
    """Remove stored session bindings for this project whose token hash != keep_token_sha256."""
    d = paths.state / "continuity" / "sessions"
    if not d.is_dir():
        return 0
    root_hash = token_hash(str(root.resolve()))
    removed = 0
    for sf in list(d.glob("*.json")):
        if is_link(sf):
            continue
        rec = read_json(sf, None)
        if not isinstance(rec, dict) or rec.get("root_sha256") != root_hash:
            continue
        tok = rec.get("lease_token")
        if keep_token_sha256 and isinstance(tok, str) and hmac.compare_digest(token_hash(tok), keep_token_sha256):
            continue
        try:
            sf.unlink()
            removed += 1
        except OSError:
            pass
    return removed


def recovery_cmd(paths: AtlasPaths, cur_ver: int, harness: str | None = None) -> str:
    to = harness or "<harness>"
    return paths.command(f"handoff resume --base-version {cur_ver} --recover owner --transfer {to}")


def check_not_redacted_token(paths: AtlasPaths, lease_token: str | None, *, base_version: int, cur_harness: str | None) -> None:
    """Immediately detect a redacted placeholder returned by a text-oriented client instead of waiting for expiry."""
    if isinstance(lease_token, str) and "[REDACTED]" in lease_token:
        cmd = recovery_cmd(paths, base_version, cur_harness)
        _fail(
            "received redacted lease placeholder '[REDACTED]' instead of a valid ownership credential. "
            "Do NOT wait for lease expiration. Use a session-bound Atlas MCP/CLI connection (e.g. via "
            "ATLAS_CONTINUITY_SESSION or a persistent MCP session), or run owner-authorized recovery: "
            f"{cmd}",
            "credential_redacted",
            ownership_status="credential_unavailable",
            current_owner=cur_harness,
            current_version=base_version,
            recovery_guidance=f"Do not wait for lease expiry; reconnect the owning session or run: {cmd}",
        )


def diagnose_ownership(paths: AtlasPaths, root: Path, priv: dict | None, doc_planner: dict | None, *,
                       caller: str | None, session_id: str | None = None,
                       bound_token: str | None = None, base_version: int = 0,
                       now: float | None = None) -> dict:
    """Read-only ownership classifier returning actionable status without exposing any secret value."""
    now = time.time() if now is None else now
    incon = ownership_inconsistency(priv, doc_planner)
    if incon:
        cmd = recovery_cmd(paths, base_version, caller)
        return {
            "ownership_status": "owner_recovery_required",
            "caller_holds_bound_lease": False,
            "can_graceful_transfer": False,
            "lease_binding": None,
            "recovery_guidance": f"Authoritative lease state diverges from .ai/tasks.json ({incon}). Run owner-authorized recovery: {cmd}",
        }
    if priv is None:
        return {
            "ownership_status": "available",
            "caller_holds_bound_lease": False,
            "can_graceful_transfer": False,
            "lease_binding": None,
            "recovery_guidance": "No active lease; call claim() to take ownership.",
        }
    if not lease_active(priv, now):
        return {
            "ownership_status": "lease_expired",
            "caller_holds_bound_lease": False,
            "can_graceful_transfer": False,
            "lease_binding": None,
            "recovery_guidance": f"Previous lease expired at {priv.get('lease_until')}; call claim() to take ownership.",
        }
    cur_harness = priv.get("owner_harness")
    if priv.get("pending_acceptance"):
        if caller and caller == cur_harness:
            guidance = f"Pending handoff is addressed to '{caller}'; call claim() to accept ownership (no token needed)."
        else:
            guidance = f"Pending handoff is addressed to '{cur_harness}'; mutations are blocked until '{cur_harness}' calls claim()."
        return {
            "ownership_status": "pending_acceptance",
            "caller_holds_bound_lease": False,
            "can_graceful_transfer": False,
            "lease_binding": None,
            "recovery_guidance": guidance,
        }
    stored_hash = priv.get("lease_token_sha256")
    # Check gateway-held in-memory bound_token first, then session file binding.
    if stored_hash and isinstance(bound_token, str) and bound_token and hmac.compare_digest(token_hash(bound_token), stored_hash):
        if not caller or caller == cur_harness:
            return {
                "ownership_status": "graceful_transfer_available",
                "caller_holds_bound_lease": True,
                "can_graceful_transfer": True,
                "lease_binding": "gateway_memory",
                "recovery_guidance": "This session holds the active lease; checkpoint, verify, accept, and graceful transfer are available without passing a token.",
            }
    binding = lookup_session_binding(paths, root, session_id) if session_id else None
    if binding is not None and stored_hash:
        btok = binding.get("lease_token")
        if isinstance(btok, str) and btok and hmac.compare_digest(token_hash(btok), stored_hash):
            if not caller or caller == cur_harness:
                return {
                    "ownership_status": "graceful_transfer_available",
                    "caller_holds_bound_lease": True,
                    "can_graceful_transfer": True,
                    "lease_binding": "session_file",
                    "recovery_guidance": "This session holds the active lease; checkpoint, verify, accept, and graceful transfer are available without passing a token.",
                }
        else:
            cmd = recovery_cmd(paths, base_version, caller)
            return {
                "ownership_status": "session_disconnected",
                "caller_holds_bound_lease": False,
                "can_graceful_transfer": False,
                "lease_binding": None,
                "recovery_guidance": f"This session's stored binding is stale (lease rotated or transferred). Do NOT wait for lease expiry; run owner-authorized recovery if interrupted: {cmd}",
            }
    if caller and cur_harness == caller:
        cmd = recovery_cmd(paths, base_version, caller)
        if has_other_session_for_lease(paths, root, stored_hash):
            return {
                "ownership_status": "session_disconnected",
                "caller_holds_bound_lease": False,
                "can_graceful_transfer": False,
                "lease_binding": None,
                "recovery_guidance": f"Active lease for '{caller}' is bound to a different session or disconnected process. Do NOT wait for lease expiry; continue in the original session or run owner-authorized recovery: {cmd}",
            }
        return {
            "ownership_status": "credential_unavailable",
            "caller_holds_bound_lease": False,
            "can_graceful_transfer": False,
            "lease_binding": None,
            "recovery_guidance": f"Active lease is owned by '{caller}' but this session has no bound ownership credential. Do NOT wait for lease expiry; use the session-bound connection or run owner-authorized recovery: {cmd}",
        }
    cmd = recovery_cmd(paths, base_version, caller)
    return {
        "ownership_status": "owner_recovery_required",
        "caller_holds_bound_lease": False,
        "can_graceful_transfer": False,
        "lease_binding": None,
        "recovery_guidance": f"Active lease is held by '{cur_harness}' until {priv.get('lease_until')}. Ask '{cur_harness}' to transfer gracefully, or if interrupted run owner-authorized recovery: {cmd}",
    }


def read_private_lease(paths: AtlasPaths, root: Path) -> dict | None:
    lf = lease_file(paths, root)
    if is_link(lf):
        _fail(f"{lf} is a symlink; refusing", "forbidden")
    if not lf.is_file():
        return None
    rec = read_json(lf, None)
    return rec if isinstance(rec, dict) else None


def public_lease(priv: dict | None) -> dict | None:
    if not priv:
        return None
    return {k: v for k, v in priv.items() if k not in ("lease_token_sha256", "history")}


def ownership_inconsistency(priv: dict | None, doc_planner: dict | None) -> str | None:
    """Detect divergence between authoritative private Atlas state and untrusted `.ai/tasks.json`."""
    dp = doc_planner if isinstance(doc_planner, dict) else {}
    if priv is None:
        if dp.get("status") == "active" or dp.get("lease_id") or int(dp.get("generation") or 0) > 0:
            return "tasks.json claims an active or prior lease, but private Atlas lease state is missing"
        return None
    for k in ("lease_id", "generation", "owner_harness", "owner_id", "status", "lease_until"):
        if k in dp and dp.get(k) != priv.get(k):
            return f"tasks.json planner.{k}={dp.get(k)!r} diverges from authoritative private state ({priv.get(k)!r})"
    if not dp:
        return "tasks.json is missing planner metadata matching authoritative private state"
    return None


def issue_lease(paths: AtlasPaths, root: Path, *, harness: str, owner_id: str | None,
                 lease_seconds: int, now: float, prev_priv: dict | None,
                 handoff_kind: str, transferred_from: str | None = None,
                 reason: str = "", reuse_token: str | None = None,
                 pending_acceptance: bool = False, accepted_at: str | None = None) -> tuple[dict, str]:
    """Write authoritative private SHA-256 lease state and return (public planner dict, plaintext token)."""
    prev_gen = int((prev_priv or {}).get("generation") or 0)
    gen = prev_gen if reuse_token else prev_gen + 1
    token = reuse_token or ("lt_" + secrets.token_hex(12))
    lid = (prev_priv or {}).get("lease_id") if reuse_token else ("ls_" + secrets.token_hex(6))
    until = datetime.fromtimestamp(now + lease_seconds, timezone.utc).isoformat(timespec="seconds")
    hist = list((prev_priv or {}).get("history") or [])
    if not reuse_token:
        hist.append({
            "generation": gen,
            "lease_id": lid,
            "owner_harness": harness[:handoff.MAX_BY],
            "owner_id": owner_id,
            "handoff_kind": handoff_kind,
            "transferred_from": transferred_from,
            "at": now_iso(),
            "reason": reason[:200],
        })
        hist = hist[-MAX_HISTORY:]
    public = {
        "owner_harness": harness[:handoff.MAX_BY],
        "owner_id": owner_id,
        "lease_id": lid,
        "generation": gen,
        "status": "active",
        "lease_until": until,
        "handoff_kind": handoff_kind,
        "pending_acceptance": bool(pending_acceptance),
        **({"accepted_at": accepted_at} if accepted_at else {}),
        **({"transferred_from": transferred_from} if transferred_from else {}),
        **({"transfer_reason": reason[:300]} if reason else {}),
    }
    private_rec = {
        **public,
        "lease_token_sha256": token_hash(token),
        "history": hist,
    }
    atomic_write(lease_file(paths, root), json.dumps(private_rec, indent=2, sort_keys=True) + "\n", 0o600)
    return public, token


def parse_ts(raw: str | None) -> float | None:
    if not raw or not isinstance(raw, str):
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def lease_active(priv: dict | None, now: float) -> bool:
    """Check whether the authoritative private lease record is active and unexpired."""
    if not priv or priv.get("status") != "active":
        return False
    until = parse_ts(priv.get("lease_until"))
    return until is not None and until > now


def require_lease_auth(paths: AtlasPaths, root: Path, doc_planner: dict | None, *,
                        lease_token: str | None, owner_id: str | None, by: str | None,
                        now: float, action: str = "modify checkpoint",
                        session_id: str | None = None, base_version: int = 0) -> tuple[dict | None, bool, str | None]:
    """Validate ownership strictly against authoritative private Atlas state (`state/continuity/`).
    Refuses tampered/inconsistent `.ai/tasks.json` metadata. Supports explicit `lease_token` OR
    trusted private `session_id` binding. Returns `(priv, holds_active_lease, resolved_token)`."""
    priv = read_private_lease(paths, root)
    incon = ownership_inconsistency(priv, doc_planner)
    if incon:
        _fail(
            f"cannot {action}: {incon}; run owner-authorized recovery to reconcile",
            "ownership_inconsistency",
            reason=incon,
            ownership_status="owner_recovery_required",
            authoritative_planner=public_lease(priv),
        )
    if not lease_active(priv, now):
        if isinstance(lease_token, str) and "[REDACTED]" in lease_token:
            check_not_redacted_token(paths, lease_token, base_version=base_version, cur_harness=(priv or {}).get("owner_harness"))
        return priv, False, None
    cur_owner = priv.get("owner_id")
    cur_harness = priv.get("owner_harness")
    check_not_redacted_token(paths, lease_token, base_version=base_version, cur_harness=cur_harness)
    # Block ALL mutating operations while a handoff is pending destination acceptance.
    if priv.get("pending_acceptance"):
        _fail(
            f"cannot {action}: handoff to '{cur_harness}' is pending acceptance; "
            f"no mutations are allowed until '{cur_harness}' calls claim()",
            "planner_conflict",
            ownership_status="pending_acceptance",
            current_owner=cur_harness,
            current_owner_id=cur_owner,
            generation=priv.get("generation"),
            lease_until=priv.get("lease_until"),
            pending_acceptance=True,
        )
    stored_hash = priv.get("lease_token_sha256")
    effective_token: str | None = lease_token if (isinstance(lease_token, str) and lease_token) else None
    stale_session = False
    if effective_token is None and session_id:
        binding = lookup_session_binding(paths, root, session_id)
        if binding is not None:
            btok = binding.get("lease_token")
            if isinstance(btok, str) and btok:
                if stored_hash and hmac.compare_digest(token_hash(btok), stored_hash):
                    effective_token = btok
                else:
                    stale_session = True
    if not stored_hash or not effective_token:
        cmd = recovery_cmd(paths, base_version, by)
        if stale_session:
            status = "session_disconnected"
            msg = (
                f"cannot {action}: this session's ownership binding is stale (lease rotated or transferred). "
                f"Do NOT wait for lease expiry; run owner-authorized recovery if interrupted: {cmd}"
            )
        elif cur_harness and by == cur_harness:
            other_sess = has_other_session_for_lease(paths, root, stored_hash)
            status = "session_disconnected" if other_sess else "credential_unavailable"
            msg = (
                f"cannot {action}: active lease for '{cur_harness}' ({priv.get('owner_id') or 'unnamed'}) "
                f"until {priv.get('lease_until')} has no valid credential bound to this session. "
                f"Do NOT wait for lease expiry; reconnect the owning session or run owner-authorized recovery: {cmd}"
            )
        else:
            status = "owner_recovery_required"
            msg = (
                f"cannot {action}: active authoritative lease ({cur_harness}/{cur_owner or 'unnamed'} until "
                f"{priv.get('lease_until')}) is held by another planner; ask '{cur_harness}' to transfer gracefully "
                f"or run owner-authorized recovery: {cmd}"
            )
        _fail(
            msg,
            "planner_conflict",
            ownership_status=status,
            current_owner=cur_harness,
            current_owner_id=cur_owner,
            generation=priv.get("generation"),
            lease_until=priv.get("lease_until"),
            recovery_guidance=f"Do not wait for lease expiry; run: {cmd}",
        )
    if not hmac.compare_digest(token_hash(effective_token), stored_hash):
        cmd = recovery_cmd(paths, base_version, by)
        _fail(
            f"cannot {action}: lease credential does not match active authoritative lease "
            f"(generation {priv.get('generation')}); stale or unauthorized planner rejected. "
            f"Do NOT wait for lease expiry; run owner-authorized recovery if interrupted: {cmd}",
            "planner_conflict",
            ownership_status="session_disconnected" if (cur_harness == by) else "owner_recovery_required",
            current_owner=cur_harness,
            current_owner_id=cur_owner,
            generation=priv.get("generation"),
            lease_until=priv.get("lease_until"),
            recovery_guidance=f"Do not wait for lease expiry; run: {cmd}",
        )
    if cur_harness and by and by != cur_harness:
        _fail(
            f"cannot {action}: caller '{by}' does not match lease owner harness '{cur_harness}'",
            "planner_conflict",
            ownership_status="owner_recovery_required",
        )
    if cur_owner and owner_id and owner_id != cur_owner:
        _fail(
            f"cannot {action}: owner_id '{owner_id}' does not match lease owner '{cur_owner}'",
            "planner_conflict",
            ownership_status="owner_recovery_required",
        )
    return priv, True, effective_token
