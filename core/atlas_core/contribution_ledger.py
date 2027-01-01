"""The contribution ledger on disk: one append-only JSONL file for each project, metadata only.

What an event means is decided in `contribution`, which reads them; here is what may be written and how. Prompts, transcripts
and secrets are refused. An append holds a lock and writes one line, so recorders never interleave; a damaged line costs one event.
"""
from __future__ import annotations

import errno
import hashlib
import json
import math
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import platforms, redact

VERIFIER_KINDS = ("machine", "model", "human")
EVENT_TYPES = (
    "task_registered",
    "scope_change",
    "attempt_recorded",
    "acceptance_recorded",
    "acceptance_revoked",
    "artifact_superseded",
    "scope_declared",
    "lead_takeover",
    "correction_recorded",
    "verification_observed",
)
SECRET_KEY_RE = re.compile(r"(api[_-]?key|secret|password|token|prompt|raw_prompt|bearer)", re.IGNORECASE)
# Keys that merely LOOK sensitive but carry safe usage metadata.
_SAFE_KEYS = frozenset((
    "input_tokens", "output_tokens", "tokens_observed",
    "prompt_bytes", "payload_bytes", "context_bytes", "token_count",
))


class ContributionError(ValueError):
    """Raised for invalid events, sensitive fields, or ledger integrity problems."""

    code: str = "invalid"

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code


def ledger_path(state_dir: Path, project: str) -> Path:
    """Per-project ledger file path, keyed by a short SHA-256 of the project id."""
    digest = hashlib.sha256(project.encode("utf-8")).hexdigest()[:16]
    return Path(state_dir) / "contribution" / f"{digest}.jsonl"


def _reject_sensitive_keys(obj: Any, where: str = "entry") -> None:
    """Recursively reject dict keys that look like secrets (except known-safe token metadata)."""
    if isinstance(obj, dict):
        for key, value in obj.items():
            if isinstance(key, str) and key not in _SAFE_KEYS and SECRET_KEY_RE.search(key):
                raise ContributionError(
                    f"{where}.{key} looks like a secret or prompt content; the ledger stores metadata only",
                    code="sensitive_field",
                )
            _reject_sensitive_keys(value, f"{where}.{key}")
    elif isinstance(obj, list):
        for i, item in enumerate(obj):
            _reject_sensitive_keys(item, f"{where}[{i}]")


def _reject_sensitive_values(obj: Any, where: str = "entry") -> None:
    """Recursively reject string VALUES that match common credential patterns."""
    if isinstance(obj, str):
        if redact.holds_credential(obj):
            raise ContributionError(f"{where} contains a value that looks like a credential; the ledger stores metadata only", code="sensitive_field")
    elif isinstance(obj, dict):
        for key, value in obj.items():
            _reject_sensitive_values(value, f"{where}.{key}")
    elif isinstance(obj, list):
        for i, item in enumerate(obj):
            _reject_sensitive_values(item, f"{where}[{i}]")


def append_event(state_dir: Path, project: str, event: dict[str, Any]) -> dict[str, Any]:
    """Validate one event, append it as a compact JSONL line, and return the written record.

    The append holds an exclusive flock (when available) around a single atomic write, so
    concurrent ledger recorders never interleave or corrupt a line.
    """
    if not isinstance(event, dict):
        raise ContributionError("event must be an object", code="invalid")
    event_type = event.get("event_type")
    if event_type not in EVENT_TYPES:
        raise ContributionError(
            f"invalid event_type {event_type!r}; expected one of {EVENT_TYPES}", code="invalid"
        )
    task_id = event.get("task_id")
    if not isinstance(task_id, str) or not task_id.strip():
        raise ContributionError("event.task_id must be a non-empty string", code="invalid")
    _reject_sensitive_keys(event)
    _reject_sensitive_values(event)

    for key, low, high in (("accepted_fraction", 0.0, 1.0), ("local_share", 0.0, 1.0), ("rework_weight", 0.0, math.inf)):
        value = event.get(key)
        if value is not None and fraction_like(value, low, high) is None:
            raise ContributionError(f"{key} must be a finite number between {low:g} and {high:g}", code="invalid")

    verifier_kind = event.get("verifier_kind")
    if verifier_kind is not None and verifier_kind not in VERIFIER_KINDS:
        raise ContributionError(
            f"invalid verifier_kind {verifier_kind!r}; expected one of {VERIFIER_KINDS}", code="invalid"
        )
    for key in ("tests_executed", "checks_skipped"):
        value = event.get(key)
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 0):
            raise ContributionError(f"{key} must be a whole number of at least 0", code="invalid")

    record = dict(event)
    record.setdefault("recorded_at", datetime.now(timezone.utc).isoformat(timespec="seconds"))

    path = ledger_path(state_dir, project)
    if not platforms.is_link(path.parent):
        path.parent.mkdir(parents=True, exist_ok=True)
    if platforms.is_link(path.parent):
        raise ContributionError("unsafe ledger directory", code="symlink")
    platforms.make_private(path.parent)
    if platforms.is_link(path):
        raise ContributionError(f"{path} is a symlink; refusing", code="symlink")
    data = (json.dumps(record, separators=(",", ":"), ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
    try:
        fd = platforms.open_nofollow(path, os.O_APPEND | os.O_CREAT | os.O_RDWR, 0o600)
    except OSError as exc:
        if getattr(exc, "errno", None) in (errno.ELOOP, errno.EEXIST):
            raise ContributionError(f"{path} is a symlink; refusing", code="symlink") from exc
        raise
    try:
        with platforms.locked(fd):
            # A writer that died mid-line left no newline. End its line, so that only that event is lost and not this one too.
            size = os.fstat(fd).st_size
            if size:
                os.lseek(fd, size - 1, os.SEEK_SET)
                if os.read(fd, 1) != b"\n":
                    data = b"\n" + data
            while data:  # os.write may be partial; keep writing the same locked record
                data = data[os.write(fd, data):]
    finally:
        os.close(fd)
    platforms.make_private(path)
    return record


def _read_ledger(
    state_dir: Path, project: str, *, revision: str | None = None, strict: bool = True
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Read ledger lines once. Returns ``(events, warnings)``; raises on corruption when strict."""
    path = ledger_path(state_dir, project)
    if platforms.is_link(path) or platforms.is_link(path.parent):
        raise ContributionError(f"{path} is a symlink; refusing", code="symlink")
    if not path.exists():
        return [], []
    events: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    for lineno, raw in enumerate(path.read_bytes().split(b"\n"), start=1):  # bytes: a torn line may end inside a character
        if not raw.strip():
            continue
        try:
            rec = json.loads(raw.decode("utf-8"))
        except ValueError as exc:
            if strict:
                raise ContributionError(f"{path}:{lineno}: corrupt ledger line: {exc}", code="corrupt_entry") from exc
            warnings.append({"line": lineno, "code": "corrupt_entry", "message": str(exc)})
            continue
        if not isinstance(rec, dict):
            if strict:
                raise ContributionError(f"{path}:{lineno}: ledger entry must be an object", code="corrupt_entry")
            warnings.append({"line": lineno, "code": "corrupt_entry", "message": "ledger entry must be an object"})
            continue
        if revision is not None and rec.get("revision") != revision:
            continue
        events.append(rec)
    return events, warnings


def load_events(state_dir: Path, project: str, *, revision: str | None = None, strict: bool = True) -> list[dict[str, Any]]:
    """Read the ledger (or [] if absent). Symlinked ledgers are refused; blank lines are skipped.

    With ``strict=True`` (default, backward compatible) a malformed line raises
    ``ContributionError(code="corrupt_entry")``. With ``strict=False`` malformed lines are
    skipped; use :func:`load_events_resilient` to also receive the warnings.
    """
    events, _ = _read_ledger(state_dir, project, revision=revision, strict=strict)
    return events


def load_events_resilient(
    state_dir: Path, project: str, *, revision: str | None = None
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Like :func:`load_events` but never raises on corrupt lines.

    Returns ``(events, warnings)`` where each warning is
    ``{"line": lineno, "code": "corrupt_entry", "message": ...}``. Symlinks still raise.
    """
    return _read_ledger(state_dir, project, revision=revision, strict=False)


def finite(value: Any) -> float | None:
    """Coerce to float, rejecting bools and non-numeric values (unknown stays unknown)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def fraction_like(value: Any, low: float = 0.0, high: float = 1.0) -> float | None:
    """A finite number inside [low, high]; anything else is invalid, never clamped into range."""
    num = finite(value)
    return num if num is not None and math.isfinite(num) and low <= num <= high else None


def observe(state_dir: Path, job: dict) -> dict:
    """Record an observed process, never infer acceptance from its exit."""
    delivery = job.get("delivery") or {}
    parent = job.get("contribution_parent")
    attribution = job.get("attribution") or {}
    event: dict[str, Any] = {
        "event_type": "attempt_recorded", "task_id": parent or job["job_id"], **attribution,
        "parent_task": parent, "job_id": job["job_id"],
        "attempt_id": job.get("attempt_id") or job["job_id"],
        "agent": job.get("agent"),
        "provider": job.get("provider"), "model": job.get("observed_model"),
        # Older job records do not say where the model ran; an account mode that is not "local" does not prove a cloud model.
        "local": job["local"] if "local" in job else True if job.get("provider") == "pi-local" or job.get("account_mode") == "local" else
                 False if job.get("provider") in ("codex", "claude", "antigravity") else None,
        "process_status": job.get("status"),
        "failure_category": job.get("error_category"),
        "execution_s": job.get("duration_s"), "queue_s": job.get("queued_s"),
        "context_delivery_state": delivery.get("state"), "text_complete": delivery.get("text_complete"),
    }
    if isinstance(job.get("generated_artifacts"), list):
        event["generated_artifacts"] = [x for x in job["generated_artifacts"] if isinstance(x, str)]
    for key in ("input_tokens", "output_tokens"):
        value = job.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            event[key] = value
    cost = job.get("cost_usd")
    if isinstance(cost, (int, float)) and not isinstance(cost, bool):
        event["cost_usd"] = cost
    return append_event(state_dir, job["project"], event)


def registration(state_dir: Path, project: str, assignment: str) -> dict:
    """Bind to the first estimate before dispatch. Never store a caller-supplied prompt here."""
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", assignment):
        raise ContributionError("invalid assignment", code="invalid")
    for event in load_events(state_dir, project):
        if event.get("event_type") == "task_registered" and event.get("task_id") == assignment:
            return {"task_id": assignment, "revision": event.get("revision")}
    raise ContributionError("register this contribution task before launching it", code="invalid")
