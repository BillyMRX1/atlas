"""Minimal, redacted, local execution/event log (NDJSON). No prompts, no outputs."""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from typing import Any

from .fsutil import file_lock
from .paths import AtlasPaths
from .redact import redact_obj


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def log_event(paths: AtlasPaths, kind: str, **fields: Any) -> dict:
    paths.logs.mkdir(parents=True, exist_ok=True)
    rec = {"ts": now_iso(), "kind": kind, **redact_obj(fields)}
    f = paths.logs / f"events-{datetime.now(timezone.utc):%Y-%m}.ndjson"
    with file_lock(paths.logs / ".lock"):
        new = not f.exists()
        with open(f, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(rec, sort_keys=True) + "\n")
        if new:
            os.chmod(f, 0o600)
    return rec


def read_events(paths: AtlasPaths, limit: int = 200, kind: str | None = None,
                status: str | None = None) -> list[dict]:
    files = sorted(paths.logs.glob("events-*.ndjson"), reverse=True)
    out: list[dict] = []
    for f in files:
        lines = f.read_text(encoding="utf-8").splitlines()
        for line in reversed(lines):
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if kind and not str(ev.get("kind", "")).startswith(kind):
                continue
            if status and ev.get("status") != status:
                continue
            out.append(ev)
            if len(out) >= limit:
                return out
    return out


def prune(paths: AtlasPaths, retention_days: int) -> int:
    cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days)
    removed = 0
    for f in paths.logs.glob("events-*.ndjson"):
        if datetime.fromtimestamp(f.stat().st_mtime, timezone.utc) < cutoff:
            f.unlink()
            removed += 1
    return removed
