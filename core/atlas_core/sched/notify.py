"""Notification texts, titles and delivery for finished or blocked runs."""
from __future__ import annotations

import subprocess

TEXT: dict[str, str] = {
    "succeeded": "finished",
    "completed_unverified": "finished, but nothing checked the result",
    "failed": "failed",
    "timed_out": "ran out of time",
    "interrupted": "was interrupted",
    "waiting_approval": "is waiting for your approval",
    "waiting_quota": "is waiting for quota",
    "skipped": "was skipped",
    "paused": "was paused after repeated failures",
    "deactivated": "was switched off because its definition changed",
}

_DEFAULT_EVENTS = {"failed", "timed_out", "interrupted", "waiting_approval", "skipped"}
_ALWAYS_WANTED = {"paused", "deactivated"}


def title(name: str, kind: str) -> str:
    """One-line notification title; unknown kind raises ValueError."""
    if kind not in TEXT:
        raise ValueError(f"unknown notification kind: {kind!r}")
    clean = "".join(c if c.isprintable() else " " for c in name)[:80]
    return f"{clean} {TEXT[kind]}"


def macos(message: str, *, run=subprocess.run) -> bool:
    """Show a macOS notification; the message is an argv item, never script text."""
    if message.startswith("-"):
        message = " " + message
    script = [
        "/usr/bin/osascript", "-e", "on run argv",
        "-e", 'display notification (item 1 of argv) with title "Atlas"',
        "-e", "end run", "--", message,
    ]
    try:
        out = run(script, capture_output=True, timeout=10, env={"PATH": "/usr/bin:/bin"})
    except Exception:
        return False
    return out.returncode == 0


def wanted(definition: dict, kind: str) -> list[str]:
    """Notification channels for this event; [] when the event is not wanted. The inbox gets every wanted one."""
    own = definition.get("notify") or {}
    if kind not in _ALWAYS_WANTED and kind not in own.get("events", _DEFAULT_EVENTS):
        return []
    return sorted({"inbox", *own.get("channels", ())})
