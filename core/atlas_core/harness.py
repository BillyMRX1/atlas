"""Harness integration: detect / doctor / install / drift / uninstall / import.

Harness configuration is a *derived artifact*. Atlas adds only its own named
entries (skill symlinks, an MCP server called `atlas`, one fenced instruction
block) through ONE staged change plan per action, and records every entry it
owns in `state/ownership.json` inside that same plan (atomic with the rest,
rolled back together). Everything else in a harness config is unmanaged and is
never rewritten, removed or printed.

Status vocabulary per component: not_installed | installed | drift | conflict |
unsupported.
  * drift    = an Atlas-owned entry whose current content differs from what
               Atlas wrote (or that was removed outside Atlas)
  * conflict = an entry Atlas does not own occupies the name Atlas needs (or the
               file cannot be parsed / is protected) — never overwritten

"detected" (binary on PATH), "configured" (Atlas entries recorded) and
"verified" (a real-harness check recorded in state/verification.json) are
reported separately; this module never claims verification on its own.

Secrets: only the `atlas` entry of a harness MCP config is compared; inventory
returns server names, transports, command basenames and env KEY NAMES only.
"""
from __future__ import annotations

import copy
import json
import os
import re
import shlex
import shutil
import subprocess
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import changes, config, platforms
from . import skills as _skills
from .changes import Forbidden, Op
from .events import now_iso
from .fsutil import digest_path, read_json, read_yaml, sha256_bytes
from .paths import AtlasPaths, is_within, resolve_user_path
from .redact import redact, redact_obj
from .platforms import is_link, read_link

COMPONENTS = ("skills", "mcp", "instructions")
SERVER_NAME = "atlas"
BEGIN = "<!-- atlas:begin v1 -->"
END = "<!-- atlas:end -->"
_BEGIN_RE = re.compile(r"<!--\s*atlas:begin\b[^>]*-->")
_END_RE = re.compile(r"<!--\s*atlas:end\s*-->")
ENV_BIN = "/usr/bin/env"            # pins HOME for native harness CLIs (argv, no shell)
VERSION_TIMEOUT_S = 5
NEW_JSON_MODE = 0o600
NEW_TEXT_MODE = 0o644

# Entry shape differs from the shared `mcpServers` shape (schema has no field for it yet).
_OPENCODE_STYLE = {"opencode"}
# Extra skill directories a harness also reads (listed by import_inventory only; Atlas
# never places skills there, to avoid duplicates).
_ALSO_READS = {
    "claude": [],
    "codex": ["~/.codex/skills"],
    "antigravity": ["~/.gemini/config/skills"],
    "pi": ["~/.pi/agent/skills"],
    "opencode": ["~/.config/opencode/skills"],
}
_STATUS_RANK = {"conflict": 4, "drift": 3, "installed": 2, "not_installed": 1, "unsupported": 0}


class HarnessError(ValueError):
    code = "harness_error"


class _Malformed(ValueError):
    pass


# --------------------------------------------------------------- adapters

def _adapters(paths: AtlasPaths) -> tuple[dict[str, dict], dict[str, list[str]]]:
    good: dict[str, dict] = {}
    bad: dict[str, list[str]] = {}
    if not paths.adapters.is_dir():
        return good, bad
    for f in sorted(paths.adapters.glob("*.yaml")):
        try:
            data = read_yaml(f, {})
        except Exception as e:  # yaml error
            bad[f.stem] = [f"unreadable: {e.__class__.__name__}"]
            continue
        errs = config.schema_errors(paths, "harness-adapter", data)
        if errs:
            bad[f.stem] = errs
        elif data["id"] != f.stem:
            bad[f.stem] = [f"id '{data['id']}' does not match file name"]
        else:
            good[data["id"]] = data
    return good, bad


def _adapter(paths: AtlasPaths, hid: str) -> dict:
    good, bad = _adapters(paths)
    if hid in bad:
        raise HarnessError(f"adapter '{hid}' is invalid: " + "; ".join(bad[hid][:3]))
    if hid not in good:
        raise HarnessError(f"unknown harness '{hid}' (known: {', '.join(sorted(good))})")
    return good[hid]


def _is_candidate(a: dict) -> bool:
    return any(str(n).startswith("status: candidate") for n in a.get("notes") or [])


def _supported(a: dict, comp: str) -> bool:
    c = a.get(comp) or {}
    return bool(c.get("supported")) and c.get("method", "x") != "none"


def _p(paths: AtlasPaths, s: str) -> Path:
    return resolve_user_path(s, paths.home)


def _real_home() -> Path:
    return platforms.user_home()


# -------------------------------------------------------------- detection

def _tool_env(home: Path) -> dict:
    """The environment in which a tool takes `home` for the user's folder. Windows tools look at USERPROFILE and AppData, not at HOME."""
    env = {**os.environ, "HOME": str(home)}
    if platforms.WINDOWS and home != _real_home():
        env |= {"USERPROFILE": str(home), "APPDATA": str(home / "AppData" / "Roaming"), "LOCALAPPDATA": str(home / "AppData" / "Local")}
    return env


def _version(paths: AtlasPaths, binary: str, args: list[str]) -> tuple[str | None, str | None]:
    """Run ONLY the adapter's version args (e.g. --version), short timeout."""
    try:
        proc = subprocess.run([binary, *args], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              timeout=VERSION_TIMEOUT_S, shell=False,
                              env=_tool_env(paths.home), encoding="utf-8")
    except (OSError, subprocess.TimeoutExpired) as e:
        return None, f"version check failed ({e.__class__.__name__})"
    lines = (proc.stdout or proc.stderr or "").strip().splitlines()
    return (redact(lines[0].strip())[:120] if lines else None), None


def detect(paths: AtlasPaths, harness_id: str) -> dict:
    a = _adapter(paths, harness_id)
    det = a.get("detect") or {}
    out: dict[str, Any] = {"id": harness_id, "name": a["name"], "candidate": _is_candidate(a),
                           "detected": False, "binary": None, "version": None, "config_paths": {}}
    if det.get("binary"):
        b = shutil.which(det["binary"])
        if b:
            out["binary"] = b
            out["detected"] = True
            if det.get("version_args"):
                out["version"], err = _version(paths, b, det["version_args"])
                if err:
                    out["version_error"] = err
    else:  # generic-shell: the integration is the Atlas CLI itself
        cli = paths.program("atlas")
        out["binary"] = str(cli)
        out["detected"] = cli.exists()
    for s in det.get("paths") or []:
        q = _p(paths, s)
        out["config_paths"][s] = q.exists() or is_link(q)
    return out


def known(paths: AtlasPaths) -> list[str]:
    return sorted(_adapters(paths)[0])


def summary(paths: AtlasPaths) -> dict:
    out = {}
    for d in doctor(paths):
        out[d["id"]] = {"detected": d["detected"], "version": d.get("version"), "configured": d["configured"],
                        "verified": d["verified"],
                        "components": {c: v["status"] for c, v in d["components"].items()},
                        "issues": len(d["issues"])}
    return out


# ---------------------------------------------------------- desired state

@dataclass
class Entry:
    component: str          # skills | mcp | instructions
    kind: str               # symlink | json_entry | cli_entry | block
    path: Path
    key: str                # skill name | "<json_key>.atlas" | "atlas"
    desired: Any            # symlink target | entry dict | {command,args} | block text
    harnesses: list[str]
    adapter: dict

    @property
    def eid(self) -> str:
        return f"{self.component}|{self.kind}|{self.path}|{self.key}"


def _mcp_command(paths: AtlasPaths) -> str:
    return str(paths.program("atlas-mcp"))


def _mcp_args(paths: AtlasPaths, hid: str) -> list[str]:
    """Always names the home: a harness that starts later does not have the ATLAS_HOME of the terminal that
    registered it, and would open the standard home instead."""
    return ["--caller", hid, "--home", str(paths.root)]


def _json_entry(paths: AtlasPaths, hid: str) -> dict:
    if hid in _OPENCODE_STYLE:
        return {"type": "local", "command": [_mcp_command(paths), *_mcp_args(paths, hid)], "enabled": True}
    return {"command": _mcp_command(paths), "args": _mcp_args(paths, hid)}


def _render_block(paths: AtlasPaths, hid: str) -> str:
    f = paths.adapters.parent / "bootstrap.md"
    body = f.read_text(encoding="utf-8") if f.is_file() else "## Atlas\nUse the `atlas` skill or MCP server."
    values = {"atlas_root": str(paths.launch_root), "harness": hid,
              "atlas_cli": f"{shlex.quote(str(paths.program('atlas')))} --home {shlex.quote(str(paths.root))}"}
    body = re.sub(r"\{\{(\w+)\}\}", lambda m: values.get(m[1], m[0]), body).strip("\n")      # one pass: a value is never read as a placeholder
    return f"{BEGIN}\n{body}\n{END}"


def _skill_links(paths: AtlasPaths) -> list[tuple[str, str]]:
    out = [("atlas", str(paths.launch_root / "skills" / "atlas"))]
    for s in _skills.list_skills(paths):
        if s["kind"] == "global" and s["valid"] and s["enabled"] and s["id"] != "atlas":
            out.append((s["id"], s["path"]))
    return out


def _desired(paths: AtlasPaths, adapters: dict, selection: dict[str, set[str]],
             warnings: list[str]) -> dict[str, Entry]:
    ents: dict[str, Entry] = {}
    links = None

    def add(e: Entry) -> None:
        cur = ents.get(e.eid)
        if cur is None:
            ents[e.eid] = e
        elif cur.desired != e.desired:
            warnings.append(f"{e.path}: shared by {cur.harnesses + e.harnesses} with different content; "
                            f"using {cur.harnesses[0]}'s")
        elif e.harnesses[0] not in cur.harnesses:
            cur.harnesses.append(e.harnesses[0])

    for hid in sorted(selection):
        a = adapters[hid]
        comps = selection[hid]
        if "skills" in comps and _supported(a, "skills"):
            if links is None:
                links = _skill_links(paths)
            d = _p(paths, a["skills"]["dir"])
            for name, tgt in links:
                add(Entry("skills", "symlink", d / name, name, tgt, [hid], a))
        if "mcp" in comps and _supported(a, "mcp"):
            m = a["mcp"]
            cfg = _p(paths, m["config_path"])
            key = f"{m.get('json_key', 'mcpServers')}.{SERVER_NAME}"
            if m["method"] == "cli":
                add(Entry("mcp", "cli_entry", cfg, key,
                          {"command": _mcp_command(paths), "args": _mcp_args(paths, hid)}, [hid], a))
            elif m["method"] == "json_merge":
                add(Entry("mcp", "json_entry", cfg, key, _json_entry(paths, hid), [hid], a))
        if "instructions" in comps and _supported(a, "instructions"):
            add(Entry("instructions", "block", _p(paths, a["instructions"]["path"]), SERVER_NAME,
                      _render_block(paths, hid), [hid], a))
    return ents


# --------------------------------------------------------- observed state

def _jdig(v: Any) -> str:
    return "json:" + sha256_bytes(json.dumps(v, sort_keys=True, separators=(",", ":")).encode())


def _norm_cli(e: Any) -> dict:
    if not isinstance(e, dict):
        return {"invalid": True}
    out: dict[str, Any] = {"command": e.get("command"), "args": list(e.get("args") or [])}
    t = e.get("type")
    if t not in (None, "stdio"):
        out["type"] = t
    if "url" in e:
        out["url"] = e["url"]
    return out


def _vdigest(kind: str, value: Any) -> str:
    if kind == "symlink":
        return "symlink:" + value
    if kind == "json_entry":
        return _jdig(value)
    if kind == "cli_entry":
        return _jdig(_norm_cli(value))
    return "block:" + sha256_bytes(value.encode(errors="surrogateescape"))


def _read_json_config(p: Path) -> tuple[dict | None, str | None]:
    """Parse a JSON config; missing or 0-byte file = {}. Never returns content on error."""
    if not p.exists():
        return {}, None
    if not p.is_file():
        return None, "not a regular file"
    raw = p.read_bytes()
    return _parse_json_config(raw)


def _parse_json_config(raw: bytes) -> tuple[dict | None, str | None]:
    if not raw.strip():
        return {}, None
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (ValueError, UnicodeDecodeError):
        return None, "not valid JSON (JSONC/comments are not merged)"
    if not isinstance(data, dict):
        return None, "top level is not an object"
    return data, None


def _read_config_any(p: Path) -> tuple[dict | None, str | None]:
    if p.suffix == ".toml":
        if not p.exists():
            return {}, None
        try:
            return tomllib.loads(p.read_text(encoding="utf-8")), None
        except (tomllib.TOMLDecodeError, UnicodeDecodeError):
            return None, "not valid TOML"
    return _read_json_config(p)


def _container(data: dict, jkey: str) -> tuple[dict | None, str | None]:
    c = data.get(jkey)
    if c is None:
        return {}, None
    if not isinstance(c, dict):
        return None, f"'{jkey}' is not an object"
    return c, None


def _find_block(text: str) -> tuple[int, int] | None:
    b = list(_BEGIN_RE.finditer(text))
    e = list(_END_RE.finditer(text))
    if not b and not e:
        return None
    if len(b) != 1 or len(e) != 1 or e[0].start() < b[0].end():
        raise _Malformed("malformed or duplicated atlas block markers")
    return b[0].start(), e[0].end()


def _read_text(p: Path) -> str:
    return p.read_bytes().decode("utf-8", errors="surrogateescape") if p.is_file() else ""


def _observe(kind: str, path: Path, key: str) -> tuple[bool, str | None, str | None]:
    """(present, digest of the current value, error). Reads only the Atlas entry."""
    if kind == "symlink":
        if is_link(path):
            return True, "symlink:" + read_link(path), None
        if path.exists():
            return True, "unmanaged:" + ("dir" if path.is_dir() else "file"), None
        return False, None, None
    if kind == "block":
        if path.exists() and not path.is_file():
            return False, None, "not a regular file"
        text = _read_text(path)
        try:
            span = _find_block(text)
        except _Malformed as e:
            return True, None, str(e)
        if span is None:
            return False, None, None
        return True, _vdigest("block", text[span[0]:span[1]]), None
    jkey, name = key.rsplit(".", 1)
    data, err = _read_config_any(path) if kind == "cli_entry" else _read_json_config(path)
    if err:
        return False, None, err
    cont, err = _container(data, jkey)
    if err:
        return False, None, err
    v = cont.get(name)
    if v is None:
        return False, None, None
    return True, (_vdigest("cli_entry", v) if kind == "cli_entry" else _jdig(v)), None


def _status(present: bool, cur: str | None, err: str | None, rec: dict | None,
            desired_digest: str | None) -> tuple[str, str | None]:
    if err:
        return "conflict", err
    if rec is None:
        if not present:
            return "not_installed", None
        return "conflict", "an entry Atlas does not own already uses this name; Atlas will not overwrite it"
    if not present:
        return "drift", "the Atlas entry was removed outside Atlas"
    if cur == rec.get("expected_digest") or (desired_digest is not None and cur == desired_digest):
        return "installed", None
    return "drift", "the Atlas entry was changed outside Atlas"


def _load_own(paths: AtlasPaths) -> dict:
    d = read_json(paths.ownership, None) or {}
    d.setdefault("schema_version", 1)
    d.setdefault("entries", {})
    return d


# ------------------------------------------------------- file transforms

class _Files:
    """In-memory edits of JSON/text files touched by one plan (one write op per file)."""

    def __init__(self) -> None:
        self.f: dict[Path, dict] = {}

    def get(self, p: Path, expected_base: str | None) -> dict:
        if p not in self.f:
            existed = p.is_file()
            raw = p.read_bytes() if existed else b""
            self.f[p] = {"existed": existed, "raw": raw, "base": sha256_bytes(raw) if existed else None,
                         "mode": (p.stat().st_mode & 0o777) if existed else None,
                         "text": raw.decode("utf-8", errors="surrogateescape"), "data": None,
                         "dirty": False, "delete": False, "out": None}
        fs = self.f[p]
        if fs["base"] != expected_base:
            raise HarnessError(f"{p}: changed while preparing the plan; review a fresh plan")
        return fs

    def json(self, p: Path, expected_base: str | None) -> dict:
        fs = self.get(p, expected_base)
        if fs["data"] is None:
            data, err = _parse_json_config(fs["raw"])
            if err:
                raise HarnessError(f"{p}: {err}")
            fs["data"] = data
        return fs

    def render(self, p: Path) -> bytes | None:
        """New bytes for p, or None = delete."""
        fs = self.f[p]
        if fs["delete"]:
            return None
        if fs["out"] is not None:
            return fs["out"]
        if fs["data"] is not None:
            m = re.search(r"^([ \t]+)\S", fs["text"], re.M)
            return (json.dumps(fs["data"], indent=m.group(1) if m else 2, ensure_ascii=False) + "\n").encode()
        return fs["text"].encode("utf-8", errors="surrogateescape")

    def ops(self, default_modes: dict[Path, int]) -> tuple[list[Op], dict[Path, str | None]]:
        ops, digests = [], {}
        for p, fs in self.f.items():
            if not fs["dirty"]:
                continue
            new = self.render(p)
            base = fs["base"]
            if new is None:
                if fs["existed"]:
                    ops.append(Op("delete", str(p), base=base, note="remove file Atlas created"))
                digests[p] = None
                continue
            digests[p] = sha256_bytes(new)
            if fs["existed"] and new == fs["raw"]:
                continue
            ops.append(Op("write", str(p), base=base, data=new,
                          mode=fs["mode"] if fs["mode"] is not None else default_modes.get(p, NEW_TEXT_MODE),
                          note="Atlas-managed entry"))
        return ops, digests


def _json_set(fs: dict, key: str, value: dict) -> dict:
    jkey, name = key.rsplit(".", 1)
    data = fs["data"]
    created_key = not isinstance(data.get(jkey), dict)
    if created_key:
        data[jkey] = {}
    data[jkey][name] = value
    fs["dirty"] = True
    return {"created_file": not fs["existed"], "created_key": created_key,
            "original_empty": fs["existed"] and not fs["raw"].strip()}


def _json_del(fs: dict, key: str, rec: dict) -> None:
    jkey, name = key.rsplit(".", 1)
    data = fs["data"]
    data[jkey].pop(name, None)
    if rec.get("created_key") and not data[jkey]:
        del data[jkey]
    if not data and rec.get("created_file"):
        fs["delete"] = True
    elif not data and rec.get("original_empty"):
        fs["out"] = b""
    fs["dirty"] = True


def _block_set(fs: dict, block: str) -> dict:
    t = fs["text"]
    span = _find_block(t)
    if span:
        t = t[:span[0]] + block + t[span[1]:]
    elif t == "":
        t = block + "\n"
    else:
        t = t + ("" if t.endswith("\n") else "\n") + "\n" + block + "\n"
    fs["text"] = t
    fs["dirty"] = True
    return {"created_file": not fs["existed"]}


def _block_del(fs: dict, rec: dict) -> None:
    t = fs["text"]
    span = _find_block(t)
    if span is None:
        return
    before, after = t[:span[0]], t[span[1]:]
    if after.startswith("\n"):
        after = after[1:]
    if before.endswith("\n\n"):
        before = before[:-1]
    rest = before + after
    fs["text"] = rest
    fs["dirty"] = True
    if rec.get("created_file") and rest.strip() == "":
        fs["delete"] = True


# ----------------------------------------------------------- exec helpers

def _resolve_exec_bin(paths: AtlasPaths, a: dict) -> str | None:
    """Absolute path of the harness CLI from PATH, with a hard test guard: when
    the target HOME is not the real home, only a binary living inside that
    disposable HOME may be staged (fixture plans must never call real CLIs)."""
    name = (a.get("detect") or {}).get("binary")
    b = shutil.which(name) if name else None
    if not b:
        return None
    real = Path(os.path.realpath(b))
    home = paths.home.resolve()
    if home != _real_home() and not is_within(real, home):
        raise Forbidden(f"refusing to stage '{name}' at {real}: target HOME {home} is not the real home and "
                        f"the binary lives outside it (fixture plans must use fake harness CLIs)")
    return str(Path(b).absolute())


def _argv(paths: AtlasPaths, tpl: list[str], binary: str, cmd: str, args: list[str]) -> list[str]:
    js = json.dumps({"type": "stdio", "command": cmd, "args": args}, separators=(",", ":"))
    m = {"{bin}": binary, "{name}": SERVER_NAME, "{command}": cmd, "{json}": js}
    out = [] if platforms.WINDOWS else [ENV_BIN, f"HOME={paths.home}"]      # Windows tools use USERPROFILE, which they inherit
    for t in tpl:
        if t == "{args}":
            out += args
        else:
            out.append(m.get(t, t))
    return out


# ----------------------------------------------------------------- doctor

def _verification(paths: AtlasPaths) -> dict:
    v = read_json(paths.state / "verification.json", {}) or {}
    return v if isinstance(v, dict) else {}


def _fix(paths: AtlasPaths, status: str, why: str | None, comp: str, path: Path, key: str, hid: str) -> str:
    if status == "conflict":
        if why and "protected" in why:
            return f"{path} is a protected path; Atlas will not write there"
        if why and why.startswith("not valid"):
            return f"fix or convert {path} to plain JSON, then re-run `{paths.command('install ' + hid)}`"
        return (f"rename or remove the existing '{key}' entry in {path} yourself (Atlas does not own it), "
                f"then re-run `{paths.command('install ' + hid)}`")
    if why and "removed" in why:
        return f"re-run `{paths.command('install ' + hid)}` to restore it"
    return (f"inspect {path}: revert the manual edit to the Atlas '{key}' entry and re-run "
            f"`{paths.command('sync')}`, or `{paths.command('uninstall ' + hid)}` (changed entries are left alone)")


def doctor(paths: AtlasPaths) -> list[dict]:
    good, bad = _adapters(paths)
    own = _load_own(paths)["entries"]
    ver = _verification(paths)
    out: list[dict] = []
    mcp_bin = Path(_mcp_command(paths))
    for hid in sorted(good):
        a = good[hid]
        d = detect(paths, hid)
        warnings: list[str] = []
        issues: list[dict] = []
        desired = _desired(paths, good, {hid: set(COMPONENTS)}, warnings)
        comps: dict[str, dict] = {}
        last_change = None
        connected = any(hid in r["harnesses"] for r in own.values())
        for comp in COMPONENTS:
            if not _supported(a, comp):
                comps[comp] = {"status": "unsupported"}
                continue
            items = []
            worst = None
            any_owned_ok = False
            for e in (x for x in desired.values() if x.component == comp):
                rec = own.get(e.eid)
                if config.is_protected(paths, e.path):
                    st, why = "conflict", "protected path"
                else:
                    present, cur, err = _observe(e.kind, e.path, e.key)
                    ddig = _vdigest(e.kind, e.desired)
                    st, why = _status(present, cur, err, rec, ddig)
                    if st == "installed":
                        any_owned_ok = True
                        if cur != ddig:
                            issues.append({"component": comp, "path": str(e.path), "message":
                                           f"'{e.key}' is out of date", "fix": f"run `{paths.command('sync')}`"})
                    elif st == "not_installed" and comp == "skills" and e.key != "atlas" and connected:
                        issues.append({"component": comp, "path": str(e.path), "message":
                                       f"skill '{e.key}' not linked yet", "fix": f"run `{paths.command('sync')}`"})
                if rec:
                    last_change = max(filter(None, [last_change, rec.get("installed_at")]), default=None)
                items.append({"path": str(e.path), "key": e.key, "status": st, **({"reason": why} if why else {})})
                if st in ("conflict", "drift"):
                    issues.append({"component": comp, "path": str(e.path), "status": st,
                                   "message": f"{e.key}: {why}", "fix": _fix(paths, st, why, comp, e.path, e.key, hid)})
                    if worst is None or _STATUS_RANK[st] > _STATUS_RANK[worst]:
                        worst = st
            for eid, rec in own.items():  # owned entries no longer desired (e.g. skill disabled)
                if rec["component"] == comp and hid in rec["harnesses"] and eid not in desired:
                    issues.append({"component": comp, "path": rec["path"], "message":
                                   f"'{rec['key']}' is no longer enabled in Atlas but still linked",
                                   "fix": f"run `{paths.command('sync')}`"})
            if worst is None:
                worst = "installed" if any_owned_ok else "not_installed"
            comps[comp] = {"status": worst, "items": items}
        configured = connected
        v = ver.get(hid) if isinstance(ver.get(hid), dict) else None
        verified = v is not None
        reload_required = None
        if configured and not (verified and last_change and str(v.get("verified_at", "")) >= last_change):
            reload_required = a.get("reload")
        if not d["detected"] and hid != "generic-shell":
            issues.append({"component": "binary", "message": f"'{(a.get('detect') or {}).get('binary')}' not found on PATH",
                           "fix": "install the harness or add it to PATH (configuration can still be inspected)"})
        if configured and _supported(a, "mcp") and not mcp_bin.exists():
            issues.append({"component": "mcp", "message": f"Atlas MCP launcher missing: {mcp_bin}",
                           "fix": "reinstall Atlas"})
        if configured and _supported(a, "skills") and not (paths.atlas_skill / "SKILL.md").is_file():
            issues.append({"component": "skills", "message": "skills/atlas/SKILL.md missing",
                           "fix": "restore the Atlas integration skill"})
        for w in warnings:
            issues.append({"component": "adapter", "message": w, "fix": "check adapter files"})
        out.append({
            **d,
            "caller_env": a.get("caller_env") or [],
            "configured": configured,
            "verified": verified,
            "verification": redact_obj({k: x for k, x in v.items() if isinstance(x, (str, int, float, bool))}) if v else None,
            "components": comps,
            "reload_required": reload_required,
            "issues": issues,
            "notes": a.get("notes") or [],
        })
    for hid, errs in sorted(bad.items()):
        out.append({"id": hid, "name": hid, "detected": False, "configured": False, "verified": False,
                    "components": {c: {"status": "unsupported"} for c in COMPONENTS}, "reload_required": None,
                    "issues": [{"component": "adapter", "message": "invalid adapter: " + "; ".join(errs[:3]),
                                "fix": f"fix integrations/adapters/{hid}.yaml"}]})
    return out


# --------------------------------------------------------------- planning

def _noop(kind: str, title: str, previews: list, conflicts: list, warnings: list, msg: str) -> dict:
    return {"id": None, "status": "noop", "kind": kind, "title": title, "files": [], "approval_reasons": [],
            "requires_owner_approval": False, "reload": [], "harnesses": previews, "conflicts": conflicts,
            "warnings": warnings, "message": msg}


def _rec_view(rec: dict) -> dict:
    return {k: v for k, v in rec.items() if k not in ("installed_at", "file_digest")}


def _plan_install(paths: AtlasPaths, selection: dict[str, set[str]], kind: str, title: str) -> dict:
    good, _bad = _adapters(paths)
    own_base = digest_path(paths.ownership)
    own = _load_own(paths)
    entries = own["entries"]
    new_entries = copy.deepcopy(entries)
    warnings: list[str] = []
    conflicts: list[dict] = []
    previews = {h: {"harness": h, "name": good[h]["name"], "candidate": _is_candidate(good[h]),
                    "components": sorted(selection[h]), "items": [], "reload": good[h].get("reload")}
                for h in sorted(selection)}
    touched: set[str] = set()
    link_ops: list[Op] = []
    exec_ops: list[Op] = []
    files = _Files()
    default_modes: dict[Path, int] = {}
    file_recs: dict[Path, list[str]] = {}
    now = now_iso()

    if not Path(_mcp_command(paths)).exists() and any("mcp" in c for c in selection.values()):
        warnings.append(f"Atlas MCP launcher not present yet: {_mcp_command(paths)}")
    if not (paths.atlas_skill / "SKILL.md").is_file() and any("skills" in c for c in selection.values()):
        warnings.append("skills/atlas/SKILL.md is missing; the atlas skill link would be empty")
    for h in selection:
        if (good[h].get("detect") or {}).get("binary") and not shutil.which(good[h]["detect"]["binary"]):
            warnings.append(f"{h}: binary not detected on PATH")

    desired = _desired(paths, good, selection, warnings)

    def preview(e_harnesses, item):
        for h in e_harnesses:
            if h in previews:
                previews[h]["items"].append({**item, **({"shared_with": [x for x in e_harnesses if x != h]}
                                                         if len(e_harnesses) > 1 else {})})

    def conflict(e: Entry, why: str, status: str = "conflict"):
        c = {"harnesses": list(e.harnesses), "component": e.component, "path": str(e.path), "key": e.key,
             "status": status, "reason": why, "fix": _fix(paths, status, why, e.component, e.path, e.key, e.harnesses[0])}
        conflicts.append(c)
        preview(e.harnesses, {"component": e.component, "path": str(e.path), "key": e.key, "action": "skip",
                              "status": status, "reason": why})

    for e in desired.values():
        rec = entries.get(e.eid)
        if config.is_protected(paths, e.path):
            conflict(e, "protected path")
            continue
        if e.kind in ("json_entry", "block") and is_link(e.path):
            conflict(e, "file is a symlink; Atlas will not replace it with a regular file")
            continue
        observed_base = digest_path(e.path)
        present, cur, err = _observe(e.kind, e.path, e.key)
        ddig = _vdigest(e.kind, e.desired)
        st, why = _status(present, cur, err, rec, ddig)
        if st == "not_installed" or (st == "drift" and not present):
            action = "add"
        elif st == "installed":
            action = "change" if cur != ddig else "none"
        else:
            conflict(e, why or st, st)
            continue
        harnesses = sorted(set(e.harnesses) | set((rec or {}).get("harnesses", [])))
        new_rec = {"harnesses": harnesses, "component": e.component, "kind": e.kind, "path": str(e.path),
                   "key": e.key, "expected_digest": ddig}
        if e.kind != "block":
            new_rec["expected"] = e.desired
        if action != "none":
            if e.kind == "symlink":
                link_ops.append(Op("symlink", str(e.path), base=observed_base, target=e.desired,
                                   note=f"Atlas skill link '{e.key}'"))
                new_rec["file_digest"] = ddig
            elif e.kind == "cli_entry":
                b = _resolve_exec_bin(paths, e.adapter)
                if not b:
                    conflict(e, f"'{e.adapter['detect']['binary']}' CLI not found on PATH; its config is only "
                                f"changed through the native CLI")
                    continue
                m = e.adapter["mcp"]
                cmd, args = e.desired["command"], e.desired["args"]
                if action == "change" or present:
                    exec_ops.append(Op("exec", str(e.path), base=observed_base, argv=_argv(paths, m["remove_argv"], b, cmd, args),
                                       affects=[str(e.path)], note=f"remove outdated Atlas MCP entry ({e.harnesses[0]})"))
                exec_ops.append(Op("exec", str(e.path), base=observed_base, argv=_argv(paths, m["add_argv"], b, cmd, args),
                                   affects=[str(e.path)], note=f"add Atlas MCP server ({e.harnesses[0]})"))
            elif e.kind == "json_entry":
                fs = files.json(e.path, observed_base)
                meta = _json_set(fs, e.key, e.desired)
                if rec and action == "change":
                    meta = {k: rec.get(k, False) for k in ("created_file", "created_key", "original_empty")}
                new_rec.update(meta)
                default_modes[e.path] = NEW_JSON_MODE
                file_recs.setdefault(e.path, []).append(e.eid)
            elif e.kind == "block":
                fs = files.get(e.path, observed_base)
                meta = _block_set(fs, e.desired)
                if rec and action == "change":
                    meta = {"created_file": rec.get("created_file", False)}
                new_rec.update(meta)
                default_modes[e.path] = NEW_TEXT_MODE
                file_recs.setdefault(e.path, []).append(e.eid)
            new_rec["installed_at"] = now
            new_entries[e.eid] = new_rec
            touched.update(e.harnesses)
        else:
            if rec is None or _rec_view({**rec, **new_rec}) != _rec_view(rec):
                merged = {**(rec or {}), **new_rec}
                merged.setdefault("installed_at", now)
                new_entries[e.eid] = merged
                touched.update(set(harnesses) - set((rec or {}).get("harnesses", [])))
        preview(e.harnesses, {"component": e.component, "path": str(e.path), "key": e.key,
                              "action": action, "status": st})

    # owned skill links that are no longer desired (skill disabled/removed) → remove if unchanged
    skill_hs = {h for h, c in selection.items() if "skills" in c}
    for eid, rec in entries.items():
        if rec["component"] != "skills" or eid in desired or not (set(rec["harnesses"]) & skill_hs):
            continue
        p = Path(rec["path"])
        present, cur, err = _observe("symlink", p, rec["key"])
        if not present:
            new_entries.pop(eid, None)
            touched.update(rec["harnesses"])
            continue
        if cur != rec["expected_digest"]:
            e = Entry("skills", "symlink", p, rec["key"], None, rec["harnesses"], {})
            conflict(e, "stale Atlas skill link was changed outside Atlas; left in place", "drift")
            continue
        link_ops.append(Op("delete", str(p), base=digest_path(p), note=f"remove stale Atlas skill link '{rec['key']}'"))
        new_entries.pop(eid, None)
        touched.update(rec["harnesses"])
        preview(rec["harnesses"], {"component": "skills", "path": str(p), "key": rec["key"], "action": "remove",
                                   "status": "installed"})

    return _finish(paths, kind, title, own, own_base, new_entries, link_ops, exec_ops, files, default_modes, file_recs,
                   touched, good, list(previews.values()), conflicts, warnings,
                   meta={"selection": {h: sorted(c) for h, c in selection.items()}})


def _finish(paths: AtlasPaths, kind: str, title: str, own: dict, own_base: str | None, new_entries: dict, link_ops: list[Op],
            exec_ops: list[Op], files: _Files, default_modes: dict, file_recs: dict, touched: set,
            good: dict, previews: list, conflicts: list, warnings: list, meta: dict) -> dict:
    file_ops, digests = files.ops(default_modes)
    for p, eids in file_recs.items():
        for eid in eids:
            if eid in new_entries:
                new_entries[eid]["file_digest"] = digests.get(p)
    ops = link_ops + file_ops + exec_ops
    if new_entries != own["entries"]:
        new_own = {"schema_version": 1, "entries": dict(sorted(new_entries.items()))}
        ops.append(Op("write", str(paths.ownership), base=own_base,
                      data=(json.dumps(new_own, indent=2, sort_keys=True) + "\n").encode(), mode=0o600,
                      note="Atlas ownership manifest"))
    if not ops:
        return _noop(kind, title, previews, conflicts, warnings,
                     "nothing to do" + (" (conflicts need attention)" if conflicts else ""))
    extra = sorted({o.path for o in ops if o.path != str(paths.ownership)} |
                   {a for o in ops for a in (o.affects or [])})
    reasons = [f"modify {h} configuration" for h in sorted(touched)] or ["update Atlas harness ownership records"]
    if kind == "harness.uninstall":
        reasons.append("remove Atlas entries from harness configuration")
    reload = [f"{good[h]['name']}: {good[h].get('reload')}" for h in sorted(touched) if good.get(h, {}).get("reload")]
    plan = changes.stage(paths, kind, title, ops, approval_reasons=reasons,
                         meta={**meta, "harnesses": sorted(touched), "conflicts": conflicts, "warnings": warnings},
                         extra_roots=[Path(x) for x in extra], risk="medium", reload=reload)
    return {**plan, "harnesses": previews, "conflicts": conflicts, "warnings": warnings}


def _selection(paths: AtlasPaths, good: dict, harness_ids: list[str] | None,
               components: list[str] | None) -> dict[str, set[str]]:
    comps = set(components or COMPONENTS)
    unknown = comps - set(COMPONENTS)
    if unknown:
        raise HarnessError(f"unknown component(s): {', '.join(sorted(unknown))}")
    if harness_ids is None:
        ids = [h for h, a in good.items() if h != "generic-shell" and not _is_candidate(a)
               and (a.get("detect") or {}).get("binary") and shutil.which(a["detect"]["binary"])]
    else:
        ids = list(dict.fromkeys(harness_ids))
        for h in ids:
            _adapter(paths, h)
    return {h: set(comps) for h in ids}


def plan_install(paths: AtlasPaths, harness_ids: list[str] | None = None,
                 components: list[str] | None = None) -> dict:
    """Stage ONE plan adding Atlas's entries to the selected harnesses (default:
    detected, non-candidate harnesses). Unmanaged entries are never touched."""
    good, _ = _adapters(paths)
    sel = _selection(paths, good, harness_ids, components)
    title = "Install Atlas into " + (", ".join(sorted(sel)) or "no harness")
    if not sel:
        return _noop("harness.install", title, [], [], [], "no harness detected; pass harness ids explicitly")
    return _plan_install(paths, sel, "harness.install", title)


def plan_sync(paths: AtlasPaths) -> dict:
    """Re-plan install for every harness/component Atlas already owns entries in
    (picks up new/disabled global skills, moved Atlas root, updated bootstrap)."""
    good, _ = _adapters(paths)
    sel: dict[str, set[str]] = {}
    for rec in _load_own(paths)["entries"].values():
        for h in rec["harnesses"]:
            if h in good:
                sel.setdefault(h, set()).add(rec["component"])
    if not sel:
        return _noop("harness.sync", "Sync Atlas harness entries", [], [], [], "no harness is configured")
    return _plan_install(paths, sel, "harness.sync", "Sync Atlas into " + ", ".join(sorted(sel)))


def plan_uninstall(paths: AtlasPaths, harness_ids: list[str] | None = None) -> dict:
    """Stage removal of Atlas-owned entries that still match what Atlas wrote.
    Changed entries are reported as conflicts and left alone."""
    good, _ = _adapters(paths)
    own_base = digest_path(paths.ownership)
    own = _load_own(paths)
    entries = own["entries"]
    if harness_ids is None:
        sel = sorted({h for r in entries.values() for h in r["harnesses"]})
    else:
        sel = list(dict.fromkeys(harness_ids))
        for h in sel:
            if h not in good and not any(h in r["harnesses"] for r in entries.values()):
                raise HarnessError(f"unknown harness '{h}'")
    title = "Uninstall Atlas from " + (", ".join(sel) or "no harness")
    new_entries = copy.deepcopy(entries)
    previews = {h: {"harness": h, "name": good.get(h, {}).get("name", h), "items": [],
                    "reload": good.get(h, {}).get("reload")} for h in sel}
    conflicts: list[dict] = []
    warnings: list[str] = []
    touched: set[str] = set()
    link_ops: list[Op] = []
    exec_ops: list[Op] = []
    files = _Files()
    file_recs: dict[Path, list[str]] = {}

    def item(hs, it):
        for h in hs:
            if h in previews:
                previews[h]["items"].append(it)

    for eid, rec in sorted(entries.items()):
        hs = set(rec["harnesses"])
        mine = hs & set(sel)
        if not mine:
            continue
        p, key, k = Path(rec["path"]), rec["key"], rec["kind"]
        remaining = sorted(hs - mine)
        touched.update(mine)
        if remaining:  # shared target still used by another configured harness
            new_entries[eid] = {**rec, "harnesses": remaining}
            item(mine, {"component": rec["component"], "path": str(p), "key": key, "action": "keep",
                        "reason": f"still used by {', '.join(remaining)}"})
            continue
        observed_base = digest_path(p)
        present, cur, err = _observe(k, p, key)
        if not present and not err:
            new_entries.pop(eid)
            item(mine, {"component": rec["component"], "path": str(p), "key": key, "action": "forget",
                        "reason": "already absent"})
            continue
        if err or cur != rec.get("expected_digest") or config.is_protected(paths, p):
            why = err or "changed outside Atlas since install; left in place"
            st = "conflict" if err else "drift"
            conflicts.append({"harnesses": sorted(hs), "component": rec["component"], "path": str(p), "key": key,
                              "status": st, "reason": why, "fix": f"inspect {p} and remove the '{key}' entry by hand "
                                                                   f"if it should go"})
            item(mine, {"component": rec["component"], "path": str(p), "key": key, "action": "skip",
                        "status": st, "reason": why})
            continue
        if k == "symlink":
            link_ops.append(Op("delete", str(p), base=observed_base, note=f"remove Atlas skill link '{key}'"))
        elif k == "cli_entry":
            a = good.get(sorted(hs)[0])
            b = _resolve_exec_bin(paths, a) if a else None
            if not b:
                why = "harness CLI not found on PATH; cannot remove through the native CLI"
                conflicts.append({"harnesses": sorted(hs), "component": "mcp", "path": str(p), "key": key,
                                  "status": "conflict", "reason": why, "fix": "install the CLI or remove the entry by hand"})
                item(mine, {"component": "mcp", "path": str(p), "key": key, "action": "skip", "reason": why})
                continue
            exp = rec.get("expected") or {}
            exec_ops.append(Op("exec", str(p), base=observed_base, argv=_argv(paths, a["mcp"]["remove_argv"], b, exp.get("command", ""),
                                                          exp.get("args", [])),
                               affects=[str(p)], note="remove Atlas MCP server"))
        elif k == "json_entry":
            if is_link(p):
                conflicts.append({"harnesses": sorted(hs), "component": "mcp", "path": str(p), "key": key,
                                  "status": "conflict", "reason": "file is a symlink", "fix": "remove by hand"})
                continue
            _json_del(files.json(p, observed_base), key, rec)
            file_recs.setdefault(p, []).append(eid)
        elif k == "block":
            if is_link(p):
                conflicts.append({"harnesses": sorted(hs), "component": "instructions", "path": str(p), "key": key,
                                  "status": "conflict", "reason": "file is a symlink", "fix": "remove by hand"})
                continue
            _block_del(files.get(p, observed_base), rec)
            file_recs.setdefault(p, []).append(eid)
        new_entries.pop(eid)
        item(mine, {"component": rec["component"], "path": str(p), "key": key, "action": "remove"})
    return _finish(paths, "harness.uninstall", title, own, own_base, new_entries, link_ops, exec_ops, files, {}, {},
                   touched, good, list(previews.values()), conflicts, warnings, meta={"uninstall": sel})


# -------------------------------------------------------------- inventory

def _describe_server(name: str, e: Any, opencode: bool) -> dict:
    if not isinstance(e, dict):
        return {"name": name, "error": "entry is not an object"}
    cmd = e.get("command")
    if isinstance(cmd, list):
        cmd = cmd[0] if cmd else None
    t = e.get("type")
    if opencode:
        transport = {"local": "stdio", "remote": "http"}.get(t, t or "unknown")
    else:
        transport = t or ("http" if "url" in e else "stdio" if cmd else "unknown")
    env = e.get("environment" if opencode else "env")
    if not isinstance(env, dict):
        env = e.get("env") if isinstance(e.get("env"), dict) else {}
    out = {"name": name, "transport": transport,
           "command": os.path.basename(cmd) if isinstance(cmd, str) else None,
           "env_keys": sorted(str(k) for k in env),
           "enabled": e.get("enabled", True) if isinstance(e.get("enabled", True), bool) else None}
    if isinstance(e.get("url"), str):
        out["url_host"] = urlsplit(e["url"]).hostname
    if isinstance(e.get("headers"), dict):
        out["header_names"] = sorted(str(k) for k in e["headers"])
    return out


def import_inventory(paths: AtlasPaths, harness_id: str) -> dict:
    """Read-only listing of a harness's existing skills and MCP servers so the
    owner can choose what to import. Never returns secret values, env values,
    args or full URLs."""
    a = _adapter(paths, harness_id)
    own = _load_own(paths)["entries"]
    owned_paths = {r["path"] for r in own.values()}
    out: dict[str, Any] = {"harness": harness_id, "name": a["name"], "skills": [], "mcp_servers": [],
                           "notes": []}
    dirs = ([a["skills"]["dir"]] if _supported(a, "skills") else []) + _ALSO_READS.get(harness_id, [])

    def add_skill(c: Path, d: str, group: str | None = None):
        managed = str(c) in owned_paths
        info = _skills.check_skill_dir(c, expected_name=c.name) if not managed else {"valid": True, "errors": [],
                                                                                       "description": ""}
        out["skills"].append({"name": c.name, "path": str(c), "dir": d, "group": group,
                              "valid": info["valid"], "errors": info["errors"][:5],
                              "description": redact(str(info.get("description") or ""))[:200],
                              "symlink": is_link(c), "managed_by_atlas": managed,
                              "protected": config.is_protected(paths, c),
                              "importable": info["valid"] and not managed})

    for ds in dict.fromkeys(dirs):
        d = _p(paths, ds)
        if not d.is_dir():
            continue
        for c in sorted(d.iterdir()):
            if c.name.startswith(".") or not c.is_dir():
                continue
            if not (c / "SKILL.md").is_file() and not is_link(c):
                for cc in sorted(c.iterdir()):  # one nested level (e.g. another installer's group dir)
                    if cc.is_dir() and not cc.name.startswith(".") and (cc / "SKILL.md").is_file():
                        add_skill(cc, ds, group=c.name)
                continue
            add_skill(c, ds)
    if _supported(a, "mcp"):
        m = a["mcp"]
        cfg = _p(paths, m["config_path"])
        out["mcp_config"] = str(cfg)
        data, err = _read_config_any(cfg)
        if err:
            out["mcp_error"] = err
        else:
            cont, err = _container(data, m.get("json_key", "mcpServers"))
            if err:
                out["mcp_error"] = err
            else:
                for name, e in sorted(cont.items()):
                    s = _describe_server(str(name), e, harness_id in _OPENCODE_STYLE)
                    s["managed_by_atlas"] = name == SERVER_NAME and any(
                        r["component"] == "mcp" and r["path"] == str(cfg) for r in own.values())
                    out["mcp_servers"].append(s)
        if harness_id == "claude":
            out["notes"].append("only user-scope servers (top-level mcpServers) are listed; project/local scopes are not")
    out["notes"].append(f"skills are imported with `{paths.command('skills import <path>')}` (staged, copied, provenance recorded)")
    return out
