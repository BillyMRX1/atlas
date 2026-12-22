#!/usr/bin/env python3
"""Install / remove the Atlas advisory hooks additively (reversible).

    install_hooks.py plan|apply|remove --harness claude|codex

- Only adds or removes hook groups whose command contains MARKER; every other entry
  (for example those of another tool) and every other setting is preserved untouched.
- Writes a timestamped backup under <atlas>/backups/hooks-<UTC>/ before changing a file.
- Claude Code hot-reloads settings.json, so `apply --harness claude` takes effect in running
  sessions. Codex reads hooks.json at session start and asks you to trust new hooks: apply it
  between Codex sessions, then approve the hooks when Codex prompts.
"""
from __future__ import annotations

import argparse
import difflib
import json
import os
import shlex
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

HOME = Path(os.environ.get("ATLAS_TARGET_HOME") or Path.home())
ATLAS_HOME = Path(os.environ.get("ATLAS_HOME") or HOME / ".atlas").expanduser()
if not ATLAS_HOME.is_absolute():
    sys.exit("ATLAS_HOME must be an absolute path: the hook runs in other folders")
ATLAS_HOME = ATLAS_HOME.resolve()
_CODE = Path(__file__).resolve().parents[2]
_CURRENT = Path(os.environ.get("ATLAS_RUNTIME_DIR") or HOME / ".local" / "share" / "atlas") / "current"
ROOT = _CURRENT if _CURRENT.is_symlink() and _CURRENT.resolve() == _CODE else _CODE      # stable across updates
MARKER = "atlas_efficiency.py"
PY = ROOT / ".venv" / "bin" / "python"
SCRIPT = ROOT / "integrations" / "hooks" / MARKER

TARGETS = {
    # harness: (settings file, events, timeout seconds)
    "claude": (HOME / ".claude" / "settings.json", ["UserPromptSubmit", "PostToolUse", "PreCompact"], 5),
    "codex": (HOME / ".codex" / "hooks.json", ["UserPromptSubmit", "PostToolUse"], 5),
}


def command(harness: str) -> str:
    # names the home: the harness does not have the ATLAS_HOME of this terminal
    return f"/usr/bin/env ATLAS_HOME={shlex.quote(str(ATLAS_HOME))} {shlex.quote(str(PY))} -I {shlex.quote(str(SCRIPT))} hook --harness {harness}"


def is_ours(group: dict) -> bool:
    return any(MARKER in str(h.get("command", "")) for h in group.get("hooks") or [])


def desired(doc: dict, harness: str, install: bool) -> dict:
    _, events, timeout = TARGETS[harness]
    new = json.loads(json.dumps(doc))
    hooks = new.setdefault("hooks", {})
    for ev in list(hooks):
        hooks[ev] = [g for g in hooks[ev] if not is_ours(g)]
        if not hooks[ev]:
            del hooks[ev]
    if install:
        for ev in events:
            hooks.setdefault(ev, []).append({"hooks": [{"type": "command", "command": command(harness),
                                                        "timeout": timeout}]})
    return new


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=["plan", "apply", "remove"])
    ap.add_argument("--harness", choices=sorted(TARGETS), required=True)
    a = ap.parse_args(argv)
    path = TARGETS[a.harness][0]
    raw = path.read_text() if path.exists() else "{}"
    doc = json.loads(raw)
    new = desired(doc, a.harness, install=a.action != "remove")
    before = raw if raw.endswith("\n") else raw + "\n"
    after = json.dumps(new, indent=2, ensure_ascii=False) + "\n"
    # invariant: everything that is not ours is byte-for-byte the same structure
    strip = lambda d: desired(d, a.harness, install=False)
    if json.dumps(strip(doc), sort_keys=True) != json.dumps(strip(new), sort_keys=True):
        print("refusing: non-Atlas content would change", file=sys.stderr)
        return 2
    diff = "".join(difflib.unified_diff(before.splitlines(True), after.splitlines(True), str(path), str(path)))
    if a.action == "plan" or not diff:
        print(diff or f"{path}: no change")
        return 0
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    bdir = ATLAS_HOME / "backups" / f"hooks-{stamp}"
    bdir.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.exists():
        shutil.copy2(path, bdir / f"{a.harness}-{path.name}")
    tmp = path.with_suffix(path.suffix + ".atlas-tmp")
    tmp.write_text(after if raw.endswith("\n") or not path.exists() else after[:-1])   # keep original EOF style
    if path.exists():
        os.chmod(tmp, path.stat().st_mode & 0o777)
    os.replace(tmp, path)
    print(diff)
    print(f"{a.action}: {path} (backup: {bdir})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
