"""Staged change sets: the single commit pathway for CLI, MCP and GUI.

A plan is a list of file operations, each recording the digest of its target
*at planning time* ("base"). Applying re-checks every base digest under a lock:
if anything changed since review (external edit, concurrent writer), the plan
is stale and nothing is written. Every touched path is backed up first, and a
failure part-way restores the backup. Plans that expand permissions or touch
harness configuration carry approval reasons and can only be applied through
an owner channel (interactive terminal or authenticated GUI session).
"""
from __future__ import annotations

import difflib
import hashlib
import json
import os
import secrets
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import config, platforms
from .events import log_event, now_iso
from .fsutil import atomic_write, digest_path, file_lock, read_json, write_json
from .paths import AtlasPaths, is_within
from .redact import redact, redact_lines, visible
from .errors import Refused
from .platforms import is_link, read_link

OWNER_CHANNELS = {"cli-tty", "gui"}
ALL_CHANNELS = OWNER_CHANNELS | {"cli", "mcp", "test"}


class ChangeError(Refused):
    code = "change_error"


class StaleChange(ChangeError):
    code = "stale"


class ApprovalRequired(ChangeError):
    code = "approval_required"


class Forbidden(ChangeError):
    code = "forbidden"


class RecoveryRequired(ChangeError):
    code = "recovery_required"


@dataclass
class Op:
    op: str                     # write | mkdir | symlink | delete | copytree | exec
    path: str                   # absolute target path
    base: str | None = None     # digest at planning time (None = must not exist)
    data: bytes | None = None   # write payload
    mode: int = 0o644
    target: str | None = None   # symlink target
    src: str | None = None      # copytree source
    compare: str | None = None  # copytree: folder to show the difference to, if not the target itself
    argv: list[str] | None = None  # exec (native harness CLI); never a shell
    affects: list[str] | None = None
    note: str = ""


def _allowed_roots(paths: AtlasPaths, extra_roots: list[Path]) -> list[Path]:
    return [paths.root.resolve()] + [Path(r) for r in extra_roots]


def _check_target(paths: AtlasPaths, p: Path, extra_roots: list[Path]) -> None:
    p = Path(os.path.abspath(p))
    if config.is_protected(paths, p):
        raise Forbidden(f"protected path: {p}")
    if not any(p == r or is_within(p, r) for r in _allowed_roots(paths, extra_roots)):
        raise Forbidden(f"path outside Atlas-managed locations: {p}")
    if p.parent.resolve() != p.parent:
        raise Forbidden(f"target parent resolves through a symlink: {p.parent}")


def _op_digest(o: Op) -> dict:
    d: dict[str, Any] = {"op": o.op, "path": o.path, "base": o.base, "mode": o.mode}
    if o.data is not None:
        d["data_sha256"] = hashlib.sha256(o.data).hexdigest()
    for k in ("target", "src", "compare", "argv", "affects"):
        v = getattr(o, k)
        if v is not None:
            d[k] = v
    if o.src:
        d["src_digest"] = digest_path(Path(o.src))
    if o.affects:
        d["affects_base"] = {a: o.base if a == o.path else digest_path(Path(a)) for a in o.affects}
    return d


def stage(paths: AtlasPaths, kind: str, title: str, ops: list[Op], *,
          approval_reasons: list[str] | None = None, meta: dict | None = None,
          extra_roots: list[Path] | None = None, risk: str = "low",
          reload: list[str] | None = None) -> dict:
    """Validate targets, persist the plan and its payloads, return the plan summary."""
    paths.ensure_private_dirs()
    extra = [Path(r) for r in (extra_roots or [])]
    for o in ops:
        _check_target(paths, Path(o.path), extra)
        for a in o.affects or []:
            _check_target(paths, Path(a), extra)
    pol = config.policy(paths)
    body = {
        "kind": kind, "title": title,
        "ops": [_op_digest(o) for o in ops],
        "approval_reasons": sorted(set(approval_reasons or [])),
        "extra_roots": [str(r) for r in extra],
    }
    pid = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:16]
    d = paths.changes / pid
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    payload = []
    for i, (o, digest) in enumerate(zip(ops, body["ops"], strict=True)):
        rec = dict(digest)
        if o.data is not None:
            atomic_write(d / f"payload-{i}", o.data, 0o600)
            rec["payload"] = f"payload-{i}"
        rec["note"] = o.note
        payload.append(rec)
    plan = {
        "id": pid, **body, "ops": payload, "risk": risk, "reload": reload or [],
        "meta": meta or {}, "status": "pending", "created_at": now_iso(),
        "expires_at": time.time() + 60 * int(pol["approval_expiry_minutes"]),
    }
    write_json(d / "plan.json", plan)
    log_event(paths, "change.staged", change_id=pid, change_kind=kind, title=title,
              approval_required=bool(plan["approval_reasons"]), ops=len(ops))
    return summarize(plan)


def _plan_id(plan: dict) -> str:
    """Recompute the id from the stored plan, so edits to plan.json (e.g. removing
    approval reasons) are detected."""
    ops = [{k: v for k, v in o.items() if k not in ("payload", "note")} for o in plan["ops"]]
    body = {"kind": plan["kind"], "title": plan["title"], "ops": ops,
            "approval_reasons": plan["approval_reasons"], "extra_roots": plan.get("extra_roots", [])}
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:16]


def load(paths: AtlasPaths, change_id: str) -> dict:
    if not change_id.isalnum():
        raise ChangeError("invalid change id")
    plan = read_json(paths.changes / change_id / "plan.json")
    if not plan:
        raise ChangeError(f"unknown change {change_id}")
    return plan


def summarize(plan: dict) -> dict:
    return {
        "id": plan["id"], "kind": plan["kind"], "title": plan["title"], "status": plan["status"],
        "risk": plan.get("risk"), "approval_reasons": plan["approval_reasons"],
        "requires_owner_approval": bool(plan["approval_reasons"]),
        "reload": plan.get("reload", []), "created_at": plan["created_at"],
        "expires_in_s": max(0, int(plan["expires_at"] - time.time())),
        "files": [{"op": o["op"], "path": o["path"], "note": o.get("note", "")} for o in plan["ops"]],
        "meta": plan.get("meta", {}),
    }


def list_changes(paths: AtlasPaths, status: str | None = None) -> list[dict]:
    out = []
    if not paths.changes.is_dir():
        return out
    for d in paths.changes.iterdir():
        plan = read_json(d / "plan.json")
        if plan and (status is None or plan["status"] == status):
            if plan["status"] == "pending" and time.time() > plan["expires_at"]:
                plan["status"] = "expired"
            out.append(summarize(plan))
    return sorted(out, key=lambda p: p["created_at"], reverse=True)


def _as_text(b: bytes) -> str:
    """File content for a diff. What cannot be shown as text gets its checksum, so that a change is always visible."""
    if b"\x00" in b:
        return f"<binary, {len(b)} bytes, sha256 {hashlib.sha256(b).hexdigest()}>\n"
    try:
        return b.decode()
    except UnicodeDecodeError:
        return f"<not valid UTF-8, sha256 {hashlib.sha256(b).hexdigest()}>\n" + b.decode(errors="replace")


def _tree(p: Path) -> list[str]:
    return sorted(x.relative_to(p).as_posix() for x in p.rglob("*") if is_link(x) or x.is_file()) if p.is_dir() and not is_link(p) else []


def _read_text_or_none(p: Path) -> str | None:
    if is_link(p):
        return f"<symlink -> {read_link(p)}>\n"
    if p.is_file():
        return _as_text(p.read_bytes())
    if p.is_dir():
        return "<directory>\n" + "".join(f"  {f}\n" for f in _tree(p))
    return None


def preview(paths: AtlasPaths, change_id: str, max_lines: int | None = 400) -> dict:
    """Unified diff with masked secrets, and a staleness check, for review. max_lines=None gives all of it."""
    plan = load(paths, change_id)
    d = paths.changes / change_id
    lines: list[str] = []
    stale = []

    def diff(before: str, after: str, p: Path) -> None:
        for ln in difflib.unified_diff(before.splitlines(True), after.splitlines(True), f"a{p}", f"b{p}"):
            lines.append(ln if ln.endswith("\n") else ln + "\n")
            if not ln.endswith("\n"):
                lines.append("\\ no newline at the end of the file\n")
    for o in plan["ops"]:
        p = Path(o["path"])
        stale.extend(_stale_targets(o))
        before, after = _read_text_or_none(p) or "", ""
        if o["op"] == "write":
            after = _as_text((d / o["payload"]).read_bytes())
            if (o.get("mode") or 0) & 0o111:
                lines.append(f"# executable file (mode {o['mode']:o}): {p}\n")
        elif o["op"] == "symlink":
            after = f"<symlink -> {o['target']}>\n"
        elif o["op"] == "copytree":
            src = Path(o["src"])
            files, old = _tree(src), Path(o.get("compare") or p)
            after = "<directory>\n" + "".join(f"  {f}\n" for f in files)
            for f in sorted({*files, *_tree(old)}):
                new = src / f
                if f in files and not is_link(new) and os.access(new, os.X_OK):
                    lines.append(f"# executable file: {p / f}\n")
                if f not in files:
                    lines.append(f"# removed file: {p / f}\n")
                diff(_read_text_or_none(old / f) or "", (_read_text_or_none(new) or "") if f in files else "", p / f)
        elif o["op"] == "mkdir":
            after = "<directory>\n"
        elif o["op"] == "exec":
            lines.append(f"# run (no shell): {' '.join(o['argv'])}\n# affects: {', '.join(o.get('affects') or [])}\n")
            continue
        diff(before, after, p)
    lines, masked = redact_lines(lines)
    if masked:
        lines.insert(0, f"# {masked} line(s) below have a masked part. Check them in {d} if you did not write them.\n")
    return {**summarize(plan), "stale_paths": stale, "stale": bool(stale), "masked_lines": masked,
            "diff": visible("".join(lines[:max_lines])), "diff_truncated": max_lines is not None and len(lines) > max_lines}


def _backup(paths: AtlasPaths, plan: dict) -> Path:
    bdir = paths.backups / f"{time.strftime('%Y%m%dT%H%M%S')}-{plan['id']}-{secrets.token_hex(4)}"
    (bdir / "files").mkdir(parents=True, exist_ok=True)
    os.chmod(bdir, 0o700)
    manifest = []
    targets = []
    for o in plan["ops"]:
        targets.append(o["path"])
        targets += o.get("affects") or []
    for i, t in enumerate(dict.fromkeys(targets)):
        p = Path(t)
        entry = {"path": t, "existed": p.exists() or is_link(p), "digest": digest_path(p), "mode": _mode(p)}
        if is_link(p):
            entry["symlink"] = read_link(p)
        elif p.is_dir():
            shutil.copytree(p, bdir / "files" / str(i), symlinks=True)
            entry["stored"] = str(i)
            entry["type"] = "dir"
        elif p.is_file():
            shutil.copy2(p, bdir / "files" / str(i))
            entry["stored"] = str(i)
            entry["type"] = "file"
        manifest.append(entry)
    write_json(bdir / "manifest.json", {"change_id": plan["id"], "title": plan["title"],
                                        "kind": plan["kind"], "created_at": now_iso(),
                                        "entries": manifest,
                                        "extra_roots": plan.get("extra_roots", [])})
    return bdir


def _remove(p: Path) -> None:
    if is_link(p) or p.is_file():
        p.unlink()
    elif p.is_dir():
        shutil.rmtree(p)


def _run_exec(o: dict) -> None:
    proc = subprocess.run(o["argv"], stdin=subprocess.DEVNULL, capture_output=True,
                          text=True, timeout=60, shell=False, encoding="utf-8")
    if proc.returncode != 0:
        raise ChangeError(f"{o['argv'][0]} exited {proc.returncode}: {redact(proc.stderr.strip())[-400:]}")


def _stale_targets(op: dict) -> list[str]:
    bases = op.get("affects_base", {}) if op["op"] == "exec" else {op["path"]: op["base"]}
    return [path for path, base in bases.items() if digest_path(Path(path)) != base]


def _journal_path(paths: AtlasPaths) -> Path:
    return paths.state / "apply-journal.json"


def _persist_journal(paths: AtlasPaths, journal: dict) -> None:
    write_json(_journal_path(paths), journal)


def _snapshot_digest(entry: dict, bdir: Path) -> str | None:
    if "symlink" in entry:
        return "symlink:" + entry["symlink"]
    if entry.get("stored") is not None:
        return digest_path(bdir / "files" / entry["stored"])
    return None


def _mode(path: Path) -> int | None:
    try:
        return path.lstat().st_mode & 0o7777
    except FileNotFoundError:
        return None


def _fingerprint(path: Path) -> tuple[str | None, int | None]:
    return digest_path(path), _mode(path)


def _replace_target(target: Path, replacement: Path | None, saved: Path) -> None:
    """Use same-directory renames. Retain a displaced directory for restart recovery."""
    if target.is_dir() and not is_link(target):
        os.replace(target, saved)
    elif replacement is None or (platforms.WINDOWS and is_link(target)):       # Windows does not rename over a junction
        target.unlink(missing_ok=True)
    if replacement is not None:
        platforms.replace(replacement, target)


def _prepare_target(op: dict, payloads: Path, scratch: Path, *, rollback: bool) -> Path | None:
    kind = op["op"]
    if kind == "delete":
        return None
    scratch.mkdir(mode=0o700)
    new = scratch / "new"
    if kind == "write":
        contents = (payloads / op["payload"]).read_bytes()
        if hashlib.sha256(contents).hexdigest() != op["data_sha256"]:
            raise StaleChange("staged payload changed")
        atomic_write(new, contents, op["mode"])
    elif kind == "symlink":
        platforms.make_link(new, op["target"])
    elif kind == "copytree":
        shutil.copytree(op["src"], new, symlinks=rollback)
        if digest_path(new) != op["src_digest"]:
            raise StaleChange("staged directory changed")
    elif kind == "mkdir":
        new.mkdir()
    else:
        raise ChangeError(f"unknown op {kind}")
    return new


def _scratch(path: Path, journal: dict) -> Path:
    return path.with_name(f".atlas-{journal['token']}-{path.name}")


def _restore_entry(entry: dict, bdir: Path, scratch: Path, current: tuple) -> None:
    target = Path(entry["path"])
    scratch.mkdir(mode=0o700, exist_ok=True)
    new = scratch / "restore"
    _remove(new)
    if "symlink" in entry:
        platforms.make_link(new, entry["symlink"])
    elif entry.get("type") == "file":
        atomic_write(new, (bdir / "files" / entry["stored"]).read_bytes(), entry["mode"])
    elif entry.get("type") == "dir":
        shutil.copytree(bdir / "files" / entry["stored"], new, symlinks=True)
    if _fingerprint(target) != current:
        raise RecoveryRequired(f"recovery target changed: {target}; backup {bdir.name}")
    _replace_target(target, new if entry["existed"] else None, scratch / "restoring-old")


def _recover_pending(paths: AtlasPaths, journal: dict, *, native_restored: bool = False) -> dict:
    plan = journal["plan"]
    bdir = paths.backups / journal["backup"]
    manifest = read_json(bdir / "manifest.json")
    entries = {entry["path"]: entry for entry in manifest["entries"]}
    extra = [Path(r) for r in plan.get("extra_roots", [])]
    pending = []
    conflicts = []
    if journal["phase"] != "committed":
        for raw, step in journal["targets"].items():
            p = Path(raw)
            _check_target(paths, p, extra)
            current = _fingerprint(p)
            before = (entries[raw]["digest"], entries[raw]["mode"])
            after = (step["after"], step["mode"])
            if step.get("uncertain") and not (native_restored and current == before):
                conflicts.append(raw)
            elif current == before:
                continue
            elif current == after or (
                current == (None, None) and any(
                    _fingerprint(_scratch(p, journal) / saved) == expected
                    for saved, expected in (("old", before), ("restoring-old", after))
                    if (expected[0] or "").startswith("tree:")
                )
            ):
                pending.append((entries[raw], current))
            else:
                conflicts.append(raw)
        if conflicts:
            raise RecoveryRequired(
                f"recovery needs review for backup {bdir.name}; paths left untouched: " + ", ".join(conflicts)
            )
        for entry, current in reversed(pending):
            p = Path(entry["path"])
            _check_target(paths, p, extra)
            if _fingerprint(p) != current or _snapshot_digest(entry, bdir) != entry["digest"]:
                raise RecoveryRequired(f"recovery input changed: {p}; backup {bdir.name}")
            _restore_entry(entry, bdir, _scratch(p, journal), current)
        manifest.pop("after", None)
        manifest.pop("after_modes", None)
        write_json(bdir / "manifest.json", manifest)
        plan["status"] = "failed"
        plan["error"] = journal.get("error", "interrupted before commit")
        plan["backup"] = bdir.name
    write_json(paths.changes / plan["id"] / "plan.json", plan)
    for raw in journal["scratch"]:
        p = Path(raw)
        _check_target(paths, p, extra)
        _remove(_scratch(p, journal))
    _journal_path(paths).unlink()
    return {"status": "committed" if journal["phase"] == "committed" else "rolled_back",
            "id": plan["id"], "backup": bdir.name}


def recover(paths: AtlasPaths, *, native_restored: bool = False) -> dict:
    """Resume a recorded transaction. Ambiguous fingerprints require manual review."""
    with file_lock(paths.state / "apply.lock"):
        journal = read_json(_journal_path(paths))
        if journal is None:
            return {"status": "nothing_to_recover"}
        return _recover_pending(paths, journal, native_restored=native_restored)


def _apply_steps(paths: AtlasPaths, plan: dict, journal: dict, expected: dict, modes: dict) -> None:
    extra = [Path(r) for r in plan.get("extra_roots", [])]
    payloads = paths.changes / plan["id"]
    for op in plan["ops"]:
        p = Path(op["path"])
        targets = list(op.get("affects_base", {})) if op["op"] == "exec" else [str(p)]
        for raw in targets:
            _check_target(paths, Path(raw), extra)
            if _fingerprint(Path(raw)) != (expected[raw], modes[raw]):
                raise StaleChange(f"changed during apply: {raw}")
        if op["op"] == "exec":
            previous = {raw: journal["targets"].get(raw) for raw in targets}
            for raw in targets:
                journal["targets"][raw] = {"after": expected[raw], "mode": modes[raw], "uncertain": True}
            _persist_journal(paths, journal)
            try:
                _run_exec(op)
            except ChangeError:
                for raw in targets:
                    if _fingerprint(Path(raw)) == (expected[raw], modes[raw]):
                        if previous[raw] is None:
                            journal["targets"].pop(raw)
                        else:
                            journal["targets"][raw] = previous[raw]
                _persist_journal(paths, journal)
                raise
            for raw in targets:
                after, mode = _fingerprint(Path(raw))
                # A native program and an external writer are outside Atlas's lock.
                # Their modifications cannot reliably be separated by a fingerprint.
                if (after, mode) != (expected[raw], modes[raw]):
                    journal["targets"][raw] = {"after": after, "mode": mode, "uncertain": True}
                elif previous[raw] is None:
                    journal["targets"].pop(raw)
                else:
                    journal["targets"][raw] = previous[raw]
                expected[raw] = after
                modes[raw] = mode
        else:
            p.parent.mkdir(parents=True, exist_ok=True)
            journal["scratch"].append(str(p))
            _persist_journal(paths, journal)
            scratch = _scratch(p, journal)
            replacement = _prepare_target(op, payloads, scratch, rollback=plan["kind"] == "rollback")
            if op["op"] == "mkdir" and p.is_dir() and not is_link(p):
                continue
            scratch.mkdir(mode=0o700, exist_ok=True)
            after, mode = _fingerprint(replacement) if replacement is not None else (None, None)
            _check_target(paths, p, extra)
            if _fingerprint(p) != (expected[str(p)], modes[str(p)]):
                raise StaleChange(f"changed during apply: {p}")
            journal["targets"][str(p)] = {"after": after, "mode": mode}
            _persist_journal(paths, journal)
            current = _fingerprint(p)
            if current != (expected[str(p)], modes[str(p)]):
                if current == (after, mode):
                    journal["targets"][str(p)]["uncertain"] = True
                    _persist_journal(paths, journal)
                raise StaleChange(f"changed during apply: {p}")
            _replace_target(p, replacement, scratch / "old")
            expected[str(p)] = after
            modes[str(p)] = mode
        _persist_journal(paths, journal)


def apply(paths: AtlasPaths, change_id: str, *, channel: str, reviewed_id: str | None = None) -> dict:
    """Apply a staged plan. `reviewed_id` binds approval to the exact plan reviewed."""
    if channel not in ALL_CHANNELS:
        raise ChangeError(f"unknown channel {channel}")
    if channel in OWNER_CHANNELS and (os.environ.get("ATLAS_DELEGATION_DEPTH") or "0") != "0":
        raise Forbidden("a delegated worker cannot act as the owner")
    with file_lock(paths.state / "apply.lock"):
        if _journal_path(paths).exists():
            raise RecoveryRequired(f"run {paths.command('changes recover')} before applying another change")
        plan = load(paths, change_id)
        if plan["status"] != "pending":
            raise ChangeError(f"change {change_id} is {plan['status']}")
        if time.time() > plan["expires_at"]:
            plan["status"] = "expired"
            write_json(paths.changes / change_id / "plan.json", plan)
            raise StaleChange("approval window expired; re-stage and review again")
        if _plan_id(plan) != change_id:
            raise Forbidden("plan file was modified after staging (id mismatch); re-stage it")
        if reviewed_id is not None and reviewed_id != change_id:
            raise StaleChange("reviewed plan id does not match")
        if plan["approval_reasons"] and channel not in OWNER_CHANNELS:
            raise ApprovalRequired(
                "owner approval required (" + "; ".join(plan["approval_reasons"]) +
                f"). Review and apply in a terminal: {paths.command('changes apply ' + change_id)}  — or in the GUI.")
        extra = [Path(r) for r in plan.get("extra_roots", [])]
        d = paths.changes / change_id
        # re-validate targets and staleness against the reviewed digests
        stale = []
        for o in plan["ops"]:
            _check_target(paths, Path(o["path"]), extra)
            for target in o.get("affects", []):
                _check_target(paths, Path(target), extra)
            stale.extend(_stale_targets(o))
            if o["op"] == "copytree" and digest_path(Path(o["src"])) != o.get("src_digest"):
                stale.append(o["src"])
            if o["op"] == "write" and hashlib.sha256((d / o["payload"]).read_bytes()).hexdigest() != o["data_sha256"]:
                stale.append(o["path"] + " (payload)")
        if stale:
            plan["status"] = "stale"
            write_json(d / "plan.json", plan)
            log_event(paths, "change.stale", change_id=change_id, stale_paths=stale)
            raise StaleChange("files changed since this plan was reviewed: " + ", ".join(stale))
        bdir = _backup(paths, plan)
        man = read_json(bdir / "manifest.json")
        expected = {}
        for op in plan["ops"]:
            expected.update(op.get("affects_base", {}) if op["op"] == "exec" else {op["path"]: op["base"]})
        for entry in man["entries"]:
            if entry["path"] in expected and (
                entry["digest"] != expected[entry["path"]] or _snapshot_digest(entry, bdir) != entry["digest"]
            ):
                raise StaleChange(f"target changed while preparing backup: {entry['path']}")
        modes = {entry["path"]: entry["mode"] for entry in man["entries"] if entry["path"] in expected}
        journal = {"phase": "applying", "backup": bdir.name, "plan": plan, "token": secrets.token_hex(8),
                   "scratch": [], "targets": {}}
        _persist_journal(paths, journal)
        try:
            _apply_steps(paths, plan, journal, expected, modes)
            for raw, digest in expected.items():
                if _fingerprint(Path(raw)) != (digest, modes[raw]):
                    raise StaleChange(f"changed before commit: {raw}")
            plan.update(status="applied", applied_at=now_iso(), applied_via=channel,
                        backup=bdir.name, result_digests=expected)
            man["after"] = expected
            man["after_modes"] = modes
            write_json(bdir / "manifest.json", man)
            journal["phase"] = "committed"
            _persist_journal(paths, journal)
        except Exception as e:
            # Read the last published marker. Failure to publish a commit is reversible.
            journal = read_json(_journal_path(paths))
            journal["error"] = redact(str(e))[:500]
            _persist_journal(paths, journal)
            _recover_pending(paths, journal)
            log_event(paths, "change.failed", change_id=change_id, error=journal["error"], restored=True)
            raise ChangeError(f"apply failed and was rolled back: {journal['error']}") from e
        _recover_pending(paths, journal)
        _post_apply(paths, plan)
    log_event(paths, "change.applied", change_id=change_id, change_kind=plan["kind"],
              title=plan["title"], channel=channel, backup=bdir.name, status="succeeded")
    return {**summarize(plan), "backup": bdir.name}


def _post_apply(paths: AtlasPaths, plan: dict) -> None:
    """Housekeeping declared by the planner; confined to private staging."""
    for p in (plan.get("meta") or {}).get("cleanup_staging") or []:
        if isinstance(p, dict):   # remove only if unchanged since planning (keep newer edits)
            if digest_path(Path(p["path"])) not in (p.get("digest"), "tree:" + str(p.get("digest"))):
                continue
            p = p["path"]
        t = Path(p).resolve()
        if is_within(t, paths.staging.resolve()) and t != paths.staging.resolve():
            _remove(t) if (t.exists() or is_link(t)) else None


def discard(paths: AtlasPaths, change_id: str) -> None:
    plan = load(paths, change_id)
    if plan["status"] == "pending":
        plan["status"] = "discarded"
        write_json(paths.changes / change_id / "plan.json", plan)


def list_backups(paths: AtlasPaths) -> list[dict]:
    out = []
    if not paths.backups.is_dir():
        return out
    for b in sorted(paths.backups.iterdir(), reverse=True):
        man = read_json(b / "manifest.json") if b.is_dir() else None      # loose files are not Atlas backups
        if man:
            out.append({"id": b.name, "change_id": man.get("change_id"), "title": man.get("title"),
                        "kind": man.get("kind"), "created_at": man.get("created_at"),
                        "paths": [e["path"] for e in man["entries"]]})
    return out


def plan_restore(paths: AtlasPaths, backup_id: str) -> dict:
    """Stage a rollback to a backup. Conflicts: if a path changed after the
    backed-up change was applied (external edit), it is NOT overwritten; the plan
    lists it as a conflict and requires owner approval."""
    if "/" in backup_id or backup_id.startswith("."):
        raise ChangeError("invalid backup id")
    bdir = paths.backups / backup_id
    man = read_json(bdir / "manifest.json")
    if not man:
        raise ChangeError(f"unknown backup {backup_id}")
    if "after" not in man:
        raise RecoveryRequired(f"backup has no committed change; use {paths.command('changes recover')} for an interrupted apply")
    after = man.get("after", {})
    after_modes = man.get("after_modes", {})
    ops: list[Op] = []
    conflicts = []
    for e in man["entries"]:
        p = Path(e["path"])
        cur = digest_path(p)
        if e["path"] not in after or after[e["path"]] != cur or (
            e["path"] in after_modes and after_modes[e["path"]] != _mode(p)
        ):
            conflicts.append(e["path"])
            continue
        if not e["existed"]:
            if p.exists() or is_link(p):
                ops.append(Op("delete", str(p), base=cur, note="created by change; remove"))
        elif "symlink" in e:
            ops.append(Op("symlink", str(p), base=cur, target=e["symlink"], note="restore symlink"))
        elif e.get("type") == "file":
            ops.append(Op("write", str(p), base=cur, data=(bdir / "files" / e["stored"]).read_bytes(),
                          mode=e.get("mode", 0o644), note="restore file"))
        elif e.get("type") == "dir":
            ops.append(Op("copytree", str(p), base=cur, src=str(bdir / "files" / e["stored"]), note="restore directory"))
    reasons = ["rollback"]
    if conflicts:
        if any(entry["path"] == str(paths.ownership) for entry in man["entries"]):
            return {
                "id": None, "kind": "rollback", "title": f"Rollback {backup_id}", "status": "conflict",
                "files": [], "meta": {"backup": backup_id, "conflicts": conflicts},
                "message": "Harness ownership and managed settings must be restored together.",
            }
        reasons.append("conflicts skipped (changed after apply): " + ", ".join(conflicts))
    plan = stage(paths, "rollback", f"Rollback {backup_id}", ops, approval_reasons=reasons,
                 meta={"backup": backup_id, "conflicts": conflicts},
                 extra_roots=[Path(r) for r in man.get("extra_roots", [])], risk="medium")
    return plan
