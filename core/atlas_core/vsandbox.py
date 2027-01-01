"""Kernel sandbox for verification: anything a worker could have influenced runs in here.

The worker itself is confined, but tests, build scripts and fixtures it wrote run later, when
Atlas verifies the work. This module runs every such command under a macOS Seatbelt profile that
denies by default, generated from a reusable capability profile
(sandbox/verification_profiles.yaml):

* reads: system files, the named toolchains, the project, the run's own folders. Nothing else.
* writes: the run's private folder, the evidence folder and the project folders the profile names.
* a minimal environment with a private HOME; no inherited variables.
* no network, devices, window server, Apple events, launchd jobs, keychain or preferences,
  unless a capability says so, and then only with an owner grant for that exact configuration.
* limits on time, CPU, memory, file size and output; the whole process tree is stopped at the end.

No grant, an unknown profile or an unusable toolchain means the step is blocked, never run open.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import stat
import subprocess
import tempfile
import time
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import yaml

from .owned import Keeper, Marked as _Members, SandboxUnavailable, new_mark
from .errors import fail
from .fence import Fence
from .paths import canonical, is_within, opened_path
from . import bubble, owned, platforms, staging, winfence
from .platforms import is_link

SANDBOX_EXEC = platforms.SANDBOX_EXEC
BROKERS = ("unity_licensing",)
MACOS = platforms.NAME == "macos"
RUN_TMP = tempfile.gettempdir() if platforms.WINDOWS else ("/private/tmp" if MACOS else "/tmp")          # short on purpose: tools put Unix sockets here, whose paths are limited to 104 bytes
METAL_COMPILER = "com.apple.MTLCompilerService"
UNITY_TEAM = "9QW8UQUTAA"
NETWORKS = ("none", "ports", "loopback", "outbound")
DEVICES = ("none", "adb", "simulator")
LIST_KEYS = ("executables", "toolchains", "read", "project_writes", "mach", "own_mach_services", "shared_writes", "socket_prefixes", "list_folders", "xpc")
KEYS = {*LIST_KEYS, "description", "tested", "extends", "needs_grant", "project_executables", "network", "devices",
        "gui", "env", "limits", "loopback_ports", "launchers", "workspace", "list_parents", "broker", "gpu"}
# How the Linux sandbox treats every key: refused, without meaning, or kept. The three sets are exactly KEYS, without overlap.
LINUX_REFUSES = frozenset({"gui", "gpu", "broker", "socket_prefixes", "list_folders", "list_parents", "shared_writes"})
LINUX_WITHOUT_MEANING = frozenset({"mach", "xpc", "own_mach_services"})      # services of macOS
LINUX_KEEPS = frozenset({"executables", "toolchains", "read", "project_writes", "description", "tested", "extends", "needs_grant",
                         "project_executables", "network", "devices", "env", "limits", "loopback_ports", "launchers", "workspace"})
# "network" is kept: "none" and "ports" are given by the sandbox; `_fenced` refuses "loopback" and "outbound" as it does now.
LIMITS = {"timeout_s": 900, "cpu_s": 1800, "memory_mb": 8192, "file_mb": 1024, "output_mb": 8}
SYSTEM_READ = ("/usr", "/bin", "/sbin", "/System", "/private/etc", "/private/var/db/timezone", "/private/var/db/dyld",
               "/private/var/select", "/dev/fd")
SYSTEM_READ_FILES = ("/", "/dev/null", "/dev/zero", "/dev/random", "/dev/urandom", "/dev/autofs_nowait", "/dev/dtracehelper")
# Tools whose only use here would be reaching outside the sandbox. The kernel rules already stop them.
NEVER_EXEC = tuple(f"/usr/bin/{n}" for n in ("open", "osascript", "security", "ssh", "scp", "sftp", "sudo", "su", "login", "at",
                   "crontab", "sandbox-exec", "defaults", "pbcopy", "pbpaste", "automator", "screencapture", "tmutil")
                   ) + ("/bin/launchctl",)
MACH_BASE = ("com.apple.system.opendirectoryd.libinfo", "com.apple.system.logger", "com.apple.system.notification_center")
MACH_GUI = ("com.apple.windowserver.active", "com.apple.CoreServices.coreservicesd", "com.apple.fonts",
            "com.apple.CARenderServer", "com.apple.SystemConfiguration.configd")
SECRET_FILES = r"/(\.netrc|\.npmrc|\.pypirc|credentials(\.json|\.toml)?|auth\.json|\.env(\..*)?|id_(rsa|dsa|ecdsa|ed25519)|.*\.(p12|keychain|keychain-db))$"
# Seatbelt cannot exclude a port from a "localhost:*" rule (verified: the exclusion is ignored), so full
# loopback is refused while one of these runs. adb controls attached devices without authentication.
SENSITIVE_PORTS = {5037: "adb server"}


# ------------------------------------------------------------------ profiles

def load_capabilities(sandbox_dir: Path) -> dict:
    f = sandbox_dir / "verification_profiles.yaml"
    try:
        data = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
    except FileNotFoundError:
        return {}
    if data.get("schema_version") != 1:
        raise SandboxUnavailable(f"{f}: unsupported schema_version")
    return data.get("profiles") or {}


def _names(values) -> list[str]:
    return ["true" if v is True else "false" if v is False else v for v in values]      # YAML reads true/false as booleans


def capability(caps: dict, name: str, _seen: tuple = ()) -> dict:
    if name not in caps or name in _seen:
        raise SandboxUnavailable(f"unknown verification sandbox '{name}' (available: {sorted(caps)})")
    own = dict(caps[name])
    base = capability(caps, own["extends"], (*_seen, name)) if own.get("extends") else {}
    out = {**base, **own, "name": name}
    out["limits"] = {**LIMITS, **(base.get("limits") or {}), **(own.get("limits") or {})}
    for k in LIST_KEYS:
        out[k] = _names(out.get(k) or [])
    out.setdefault("network", "none")
    out["loopback_ports"] = list(out.get("loopback_ports") or [])
    out.setdefault("devices", "none")
    out.setdefault("workspace", "project")
    out["gui"], out["project_executables"] = bool(out.get("gui")), bool(out.get("project_executables"))
    out["env"], out["launchers"] = dict(out.get("env") or {}), dict(out.get("launchers") or {})
    out["needs_grant"] = list(own.get("needs_grant") or [])
    if unknown := set(out) - KEYS - {"name"}:
        raise SandboxUnavailable(f"sandbox '{name}' has unknown settings {sorted(unknown)}")
    out["list_parents"], out["gpu"] = bool(out.get("list_parents")), bool(out.get("gpu") or out.get("gui"))
    if out.get("broker") not in (None, *BROKERS):
        raise SandboxUnavailable(f"sandbox '{name}' names an unknown broker")
    if out["workspace"] not in ("project", "copy"):
        raise SandboxUnavailable(f"sandbox '{name}' has an invalid workspace value")
    if out["network"] not in NETWORKS or out["devices"] not in DEVICES:
        raise SandboxUnavailable(f"sandbox '{name}' has an invalid network or devices value")
    return out


def effective(caps: dict, profile: dict) -> dict:
    """Capability profile for one verify profile: `restrict` narrows, `extend` widens and needs a grant."""
    name = profile.get("sandbox")
    if not name:
        raise SandboxUnavailable("this verification profile names no sandbox (`sandbox:`); it cannot run until one is chosen",
                                 "approval_required", missing=["sandbox profile"])
    cap = capability(caps, name)
    r, e = profile.get("restrict") or {}, profile.get("extend") or {}
    if bad := (set(r) - {"executables", "project_writes", "limits", "network", "loopback_ports"}) | (
            set(e) - {"executables", "toolchains", "read", "project_writes", "network", "devices", "gui", "loopback_ports", "project_executables", "gpu"}):
        raise SandboxUnavailable(f"unsupported restrict/extend settings {sorted(bad)}")
    for k in ("executables", "project_writes"):
        if k in r:
            if extra := set(r[k]) - set(cap[k]):
                raise SandboxUnavailable(f"restrict.{k} would add {sorted(extra)}; use extend")
            cap[k] = list(r[k])
    for k, v in (r.get("limits") or {}).items():
        if k not in LIMITS or v > cap["limits"][k]:
            raise SandboxUnavailable(f"restrict.limits.{k} must be a known limit no larger than the profile's")
        cap["limits"][k] = v
    if "loopback_ports" in r:
        if set(r["loopback_ports"]) - set(cap["loopback_ports"]):
            raise SandboxUnavailable("restrict.loopback_ports would add ports; use extend")
        cap["loopback_ports"] = list(r["loopback_ports"])
    for v in e.get("loopback_ports") or []:
        cap["loopback_ports"] = [*cap["loopback_ports"], v]
        cap["needs_grant"].append(f"local port {v}")
    if "network" in r:
        if r["network"] not in NETWORKS or NETWORKS.index(r["network"]) > NETWORKS.index(cap["network"]):
            raise SandboxUnavailable("restrict.network would widen access; use extend")
        cap["network"] = r["network"]
    for k in ("executables", "toolchains", "read", "project_writes"):
        for v in e.get(k) or []:
            cap[k] = [*cap[k], v]
            cap["needs_grant"].append(f"{k}: {v if isinstance(v, str) else json.dumps(v, sort_keys=True)}")
    for k, order in (("network", NETWORKS), ("devices", DEVICES)):
        if k in e:
            if e[k] not in order:
                raise SandboxUnavailable(f"extend.{k} must be one of {order}")
            cap[k] = e[k]
    cap["gui"] = cap["gui"] or bool(e.get("gui"))
    if e.get("project_executables") and not cap["project_executables"]:
        cap["project_executables"] = True
        cap["needs_grant"].append("run programs that are in the project")
    if e.get("gpu"):                    # Metal without a window. OpenGL needs the window server, which stays closed
        cap["gpu"], cap["xpc"] = True, list(dict.fromkeys([*cap["xpc"], METAL_COMPILER]))
        cap["needs_grant"].append("the graphics card (Metal, no windows)")
    if len(cap["loopback_ports"]) > 64 or not all(isinstance(x, int) and 1024 <= x <= 65535 for x in cap["loopback_ports"]):
        raise SandboxUnavailable("loopback_ports must be at most 64 ports from 1024 to 65535")
    for flag, label in ((cap["network"] == "loopback", "every service on this Mac (loopback network)"),
                        *((True, f"write to shared folder {w}") for w in cap["shared_writes"]),
                        *((True, f"see the names of files in {w}") for w in cap["list_folders"]),
                        *((True, f"local sockets named {w}*") for w in cap["socket_prefixes"]),
                        (cap["network"] == "outbound", "the internet (outbound network)"), (cap["devices"] != "none", f"{cap['devices']} devices"),
                        (cap["list_parents"], "see the names of files beside the project's parent folders"),
                        (bool(cap.get("broker")), f"a trusted helper outside the sandbox ({cap.get('broker')})"),
                        (cap["gui"], "window server")):
        if flag and label not in cap["needs_grant"]:
            cap["needs_grant"].append(label)
    if cap["gui"]:
        raise SandboxUnavailable("window access is not available: a program with a window can move the owner's mouse and type into other "
                                 "apps, sandboxed or not (verified). Visual checks need a separate display session",
                                 "approval_required", missing=["isolated display session"])
    if cap["devices"] != "none":
        raise SandboxUnavailable("device and emulator access is not implemented for verification; use registered QA scenarios",
                                 "approval_required", missing=[f"{cap['devices']} devices"])
    return cap


def digest(profile: dict, cap: dict, project_root: str) -> str:
    """Identity of exactly what a grant covers: commands, capabilities and project."""
    body = {"steps": profile.get("steps"), "unity_bin": profile.get("unity_bin"), "project": str(canonical(project_root)),
            "toolchains": [str(r) for r in _roots([*cap["toolchains"], *cap["read"]])],      # what `which:` resolves to today
            "capability": {k: v for k, v in cap.items() if k not in ("description", "tested")}}
    return hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()


def require_grant(profile: dict, cap: dict, project_root: str, granted: str | None) -> None:
    if cap["needs_grant"] and granted != digest(profile, cap, project_root):
        raise SandboxUnavailable("this verification needs capabilities the owner has not approved for this exact configuration: "
                                 + ", ".join(cap["needs_grant"]), "approval_required", missing=cap["needs_grant"])


# ------------------------------------------------------------------ seatbelt

def _expand(p: str) -> str:
    return str(Path.home()) + p[1:] if p == "~" or p.startswith("~/") else p


def _roots(entries: list, tmp_ok: bool = False) -> list[Path]:
    out = []
    for e in entries:
        if isinstance(e, dict):
            found = shutil.which(str(e.get("which")))
            if not found:
                raise SandboxUnavailable(f"toolchain '{e.get('which')}' is not installed")
            p = canonical(found)
            up = int(e.get("up", 0))
            if platforms.WINDOWS and up > 0 and p.parent.name not in ("bin", "Scripts"):
                up -= 1                              # python.exe lies directly in its folder there
            for _ in range(up):
                p = p.parent
        else:
            p = canonical(_expand(e))
        home = canonical(Path.home())
        if p == home or p in home.parents or len(p.parts) < (4 if tmp_ok else 3):
            raise SandboxUnavailable(f"toolchain root {p} is too broad")
        if p.exists() or tmp_ok:
            out.append(p)
    return out


def disposable_copy(project_root: str, inside: dict | None = None) -> Path:
    """Clone the project (APFS copy-on-write, links kept as links, no .git) so a tool may write anywhere in it
    while the real project stays untouched. Folders closed by `inside` are never copied. The caller removes the parent folder."""
    src = canonical(project_root)
    shut = [canonical(x) for x in (inside or {}).get("closed", ())]
    dst = Path(tempfile.mkdtemp(prefix="avc-", dir=RUN_TMP)).resolve() / src.name

    def fill(a: Path, b: Path, top: bool) -> None:
        b.mkdir()
        for child in sorted(a.iterdir()):
            if child in shut or (top and child.name.casefold() in (".git", ".plastic")):
                continue
            if not is_link(child) and any(is_within(x, child) for x in shut):
                fill(child, b / child.name, False)
                continue
            flags = ("-cRpP",) if MACOS else ("-a",)          # -c is macOS copy-on-write; Linux cp has no such option, and one argument, never splatted
            r = subprocess.run(["/bin/cp", *flags, "--", str(child), str(b) + "/"], capture_output=True, text=True, timeout=900, encoding="utf-8")
            if r.returncode != 0:
                raise SandboxUnavailable(f"could not copy the project for verification: {r.stderr.strip()[:200]}")
    try:
        fill(src, dst, True)
    except BaseException:
        remove_tree(dst.parent)
        raise
    return dst


def remove_tree(folder: Path) -> None:
    """Delete a folder of ours, also when it holds write-protected folders (module caches are). Rights change only inside it, and never through a link."""
    def retry(func, path, _exc):
        try:
            if os.path.normcase(path) != os.path.normcase(folder):
                os.chmod(os.path.dirname(path), 0o700)
            if os.path.isdir(path) and not platforms.is_link(path):
                os.chmod(path, 0o700)
                shutil.rmtree(path, ignore_errors=True)
            else:
                if platforms.WINDOWS and not platforms.is_link(path):        # there a write-protected file cannot be deleted
                    os.chmod(path, 0o600)
                func(path)
        except OSError:
            pass
    shutil.rmtree(folder, onexc=retry)


def folders_between(root: Path, inner) -> list[Path]:
    """The folders of `root` that contain one of `inner`, `root` itself included."""
    root = canonical(root)
    out = {q: None for x in inner for q in canonical(x).parents if is_within(canonical(x), root) and is_within(q, root)}
    return list(out)


def _project_write(root: Path, rel: str) -> Path:
    q = PurePosixPath(rel)
    if q.is_absolute() or not q.parts or any(x in ("..", ".") or x.casefold() in (".git", ".gitmodules", ".plastic") for x in q.parts):
        raise SandboxUnavailable(f"invalid project write folder '{rel}'")
    return root / rel       # literal: if a worker made it a symlink, the kernel checks the real target and refuses


def _listening_ports() -> set[int]:
    try:
        out = subprocess.run(["/usr/sbin/lsof", "-nP", "-iTCP", "-sTCP:LISTEN", "-Fn"], capture_output=True, text=True, timeout=10, encoding="utf-8").stdout
    except (OSError, subprocess.SubprocessError) as e:
        raise SandboxUnavailable("cannot list local services, so local network access cannot be checked") from e
    return {int(m) for m in re.findall(r"^n.*:(\d+)$", out, re.M)}


def build_profile(cap: dict, project: Path, scratch: Path, evidence: Path, token: str, inside: dict | None = None) -> tuple[str, list[str]]:
    params: list[str] = []

    def P(path) -> str:
        params.append(str(path))
        return f'(param "P{len(params) - 1}")'
    read = [f"(subpath {P(x)})" for x in (*SYSTEM_READ, *_roots([*cap["toolchains"], *cap["read"]]), project, scratch, evidence)]
    read += [f"(literal {P(x)})" for x in (*SYSTEM_READ_FILES, *cap["list_folders"], *(project.parents if cap["list_parents"] else ()))]      # a folder literal shows names only
    runnable = [f"(subpath {P(x)})" for x in ("/usr", "/bin", "/sbin", "/System", *_roots(cap["toolchains"]), scratch,
                                              *([project] if cap["project_executables"] else []))]
    write = [f"(subpath {P(x)})" for x in (scratch, evidence, *(_project_write(project, r) for r in cap["project_writes"]),
                                           *([project] if cap["workspace"] == "copy" else []),
                                           *(_roots(cap["shared_writes"], tmp_ok=True)))]
    write += [f"(literal {P(x)})" for x in ("/dev/null", "/dev/zero", "/dev/dtracehelper")] + [f"(subpath {P('/dev/fd')})"]
    mach = [token, *MACH_BASE, *cap["mach"], *(MACH_GUI if cap["gui"] else ())]
    rules = ["(version 1)", "(deny default)", f"(allow process-exec* {' '.join(runnable)})",
             f"(deny process-exec* {' '.join(f'(literal {P(x)})' for x in NEVER_EXEC)})",
             "(allow process-fork)", f"(allow network* (subpath {P(scratch)}))",      # Unix sockets between its own processes
             "(allow signal (target same-sandbox))", "(allow process-info* (target same-sandbox))",
             "(allow sysctl-read)", "(allow system-info)", "(allow file-read-metadata)", "(allow ipc-posix-sem)",
             f"(allow file-read* file-map-executable {' '.join(read)})", f"(allow file-write* {' '.join(write)})",
             "(allow mach-lookup " + " ".join(f'(global-name "{m}")' for m in mach) + ")",
             f'(deny file-read-data (require-all (regex #"{SECRET_FILES}") (require-not (subpath {P(project)})) '
             f"(require-not (subpath {P(scratch)}))))",
             '(deny file-write* (regex #"/\\.([gG][iI][tT]|[pP][lL][aA][sS][tT][iI][cC])(/|$)"))',
             f"(allow file-write* (subpath {P(scratch)}))"          # its own throwaway folder may hold test repositories
             ]
    closed, read_only = ((inside or {}).get(k, ()) for k in ("closed", "read_only"))
    if closed:              # last match wins: closed even though they lie inside the project
        shut = " ".join(f"(subpath {P(canonical(x))})" for x in closed)
        rules += [f"(deny file-read-data file-read-xattr file-map-executable file-write* process-exec* {shut})",
                  f"(allow file-read-data file-write* (subpath {P(evidence)}))"]      # the evidence folder is in the Atlas home
    if read_only:
        rules.append("(deny file-write* " + " ".join(f"(subpath {P(canonical(x))})" for x in read_only) + ")")
    if held := folders_between(project, [*closed, *read_only]):       # renaming one would move a closed folder out of its rule
        rules.append("(deny file-write-unlink " + " ".join(f"(literal {P(x)})" for x in held) + ")")
    for prefix in cap["own_mach_services"]:       # names the program registers for its own children
        if not re.fullmatch(r"[A-Za-z0-9.-]{8,120}", prefix):
            raise SandboxUnavailable(f"invalid own_mach_services entry '{prefix}'")
        rx = '(global-name-regex #"^' + prefix.replace(".", "\\.") + '")'
        rules.append(f"(allow mach-register mach-lookup {rx})")
    if cap["xpc"]:
        if not all(re.fullmatch(r"com\.apple\.[A-Za-z0-9.]{3,80}", x) for x in cap["xpc"]):
            raise SandboxUnavailable("xpc may only name Apple services")
        rules.append("(allow mach-lookup " + " ".join(f'(xpc-service-name "{x}")' for x in cap["xpc"]) + ")")
    for prefix in cap["socket_prefixes"]:
        if not re.fullmatch(r"/private/tmp/[A-Za-z0-9.-]{4,60}", prefix):
            raise SandboxUnavailable(f"invalid socket_prefixes entry '{prefix}'")
        rx = prefix.replace(".", "\\.")             # not re.escape: Seatbelt does not accept an escaped "-"
        rules.append(f'(allow network* file-write* file-read* (regex #"^{rx}[^/]*$"))')
    if cap["gpu"]:
        rules += ["(allow iokit-open)", "(allow ipc-posix-shm*)"]
    if cap["network"] == "ports" and cap["loopback_ports"]:
        if busy := sorted(set(cap["loopback_ports"]) & _listening_ports()):
            raise SandboxUnavailable(f"local port(s) {busy} are already used by another program; stop it or choose other ports")
        for p in cap["loopback_ports"]:
            rules.append(f'(allow network-bind network-inbound (local ip "localhost:{p}"))')
            rules.append(f'(allow network-outbound (remote ip "localhost:{p}"))')
    elif cap["network"] == "loopback":
        if hit := sorted(set(SENSITIVE_PORTS) & _listening_ports()):
            raise SandboxUnavailable("full loopback access is refused while a sensitive local service is running: "
                                     + ", ".join(f"{SENSITIVE_PORTS[p]} (port {p})" for p in hit))
        rules += ['(allow network-bind network-inbound (local ip "localhost:*"))', '(allow network-outbound (remote ip "localhost:*"))']
    elif cap["network"] == "outbound":
        rules += ['(allow network-outbound (remote ip "*:443"))', '(allow network-outbound (literal "/private/var/run/mDNSResponder"))']
    return "\n".join(rules), params


# A Windows container may not open the device nul, which pytest and subprocess.DEVNULL need. Python loads this at its
# start and takes empty files of the run's own folder instead. It also lets pathlib say no where it may not look. It gives the program nothing that it could not do itself.
NO_NUL = '''import os
try:
    os.close(os.open("nul", os.O_RDWR))
except OSError:
    import subprocess, tempfile
    os.devnull = os.path.join(tempfile.gettempdir(), "nul.txt")
    open(os.devnull, "a").close()

    def _get_devnull(self):
        if not hasattr(self, "_devnull"):
            fd, name = tempfile.mkstemp(prefix="nul-")
            os.close(fd)
            self._devnull = os.open(name, os.O_RDWR | getattr(os, "O_TEMPORARY", 0))
        return self._devnull
    subprocess.Popen._get_devnull = _get_devnull
# a container may not look at the folders above its own; "is there a file?" is then answered with no, as Python 3.14 does
for name in ("pathlib", "pathlib._abc"):
    try:
        module = __import__(name, fromlist=["x"])
        module._IGNORED_WINERRORS = (*module._IGNORED_WINERRORS, 5)
    except (ImportError, AttributeError):
        pass
'''


# Loaded first into every Node of a Windows container; what the program can reach is decided by the container, never here.
# 1. Node asks for the real name of a path by looking at every parent folder, and a container may not see those. Pi's edit
#    and write tools stop at that error; this leaves a path as it is where the system forbids the look.
# 2. A Windows AppContainer may open neither Node's named pipes for a child's output nor the null device. So a pipe becomes
#    a file that the child writes and the caller reads as a stream, and ignored output a file that nobody reads. A running
#    child gets no input, and what a fork needs stays refused.
NODE_FIRST = """'use strict';
const fs = require('fs'), path = require('path'), os = require('os'), stream = require('stream');
const kept = (e, p) => { if (e && (e.code === 'EPERM' || e.code === 'EACCES')) { fs.lstatSync(p); return path.resolve(String(p)); } throw e; };
const sync = fs.realpathSync, later = fs.promises.realpath;
fs.realpathSync = Object.assign((p, o) => { try { return sync(p, o); } catch (e) { return kept(e, p); } }, { native: (p, o) => fs.realpathSync(p, o) });
fs.promises.realpath = async (p, o) => { try { return await later(p, o); } catch (e) { return kept(e, p); } };
fs.realpath = Object.assign((p, o, done) => { const cb = done || o; fs.promises.realpath(p).then((r) => cb(null, r), cb); }, { native: (p, o, done) => fs.realpath(p, o, done) });
const cp = require('child_process');
const refusal = (file) => Object.assign(new Error(`the Windows sandbox of Atlas starts no program through a pipe: ${file}`),
  { code: 'EACCES', errno: -4092, syscall: `spawn ${file}`, path: file });
// 'ignore' is the null device, and a container may not open that either: it gets a file nobody reads.
const isPipe = (x) => x === 'pipe' || x === 'overlapped';
// What the caller asked for: the stdio list (undefined or null in the first three are 'pipe'), whether any of the first
// three is a pipe, and whether fork cannot work here ('ipc' anywhere, or a pipe at place 3 or higher).
const norm = (stdio) => {
  let list;
  if (stdio === undefined || stdio === null) list = ['pipe', 'pipe', 'pipe'];
  else if (typeof stdio === 'string') list = [stdio, stdio, stdio];
  else if (Array.isArray(stdio)) list = stdio.slice();
  else return null;
  while (list.length < 3) list.push(undefined);      // undefined or null in the first three is 'pipe', as in Node
  let refuse = false, any = false;
  for (let i = 0; i < list.length; i++) {
    if (i < 3 && (list[i] === null || list[i] === undefined)) list[i] = 'pipe';
    const x = list[i];
    if (x === 'ipc' || (i > 2 && isPipe(x))) refuse = true;
    if (i < 3 && (isPipe(x) || x === 'ignore')) any = true;
  }
  return { list, refuse, any };
};
let dir = null, seq = 0;
const makeFile = () => {
  if (dir === null) {
    dir = fs.mkdtempSync(path.join(os.tmpdir(), 'pipes-'));
    process.on('exit', () => { try { fs.rmSync(dir, { recursive: true, force: true }); } catch (e) { } });
  }
  return path.join(dir, 'p' + (++seq));
};
const CHUNK = 65536;
// A Readable that follows a file the child writes into: about every 20 ms while the child runs, the rest after it ended.
const follow = (file, child) => {
  const s = new stream.Readable({ read() { if (fd !== null) poll(); } });
  let fd = null, pos = 0, gone = false, endedStream = false, timer = null;
  const finish = () => {
    if (endedStream) return;
    endedStream = true;
    if (timer !== null) { clearTimeout(timer); timer = null; }
    if (fd !== null) { try { fs.closeSync(fd); } catch (e) { } fd = null; }
    try { fs.unlinkSync(file); } catch (e) { }
    s.push(null);
  };
  const poll = () => {
    if (fd === null) return;
    for (;;) {
      const buf = Buffer.allocUnsafe(CHUNK);
      let n;
      try { n = fs.readSync(fd, buf, 0, CHUNK, pos); } catch (e) { finish(); return; }
      if (n === 0) break;
      pos += n;
      if (!s.push(buf.subarray(0, n))) return;      // backpressure: the next read() starts it again
    }
    if (gone) { finish(); return; }
    if (timer === null) { timer = setTimeout(() => { timer = null; poll(); }, 20); }
  };
  const ended = () => {
    gone = true;
    if (s.listenerCount('data') === 0 && s.listenerCount('readable') === 0 && !s.readableFlowing) s.resume();
    poll();
  };
  try { fd = fs.openSync(file, 'r'); } catch (e) { setImmediate(() => s.push(null)); return s; }
  s._end = finish;
  child.on('exit', ended);
  child.on('error', ended);
  return s;
};
// The child gets no input: end() without data works, a write with data fails.
const stdinOf = (child) => {
  const s = new stream.Writable({
    write(chunk, enc, cb) { const e = new Error('the Windows sandbox of Atlas gives a running program no input'); e.code = 'EPIPE'; cb(e); },
    final(cb) { cb(); }
  });
  const stop = () => { if (!s.writableEnded && !s.destroyed) { try { s.end(); } catch (e) { } } };
  child.on('exit', stop);
  child.on('error', stop);
  return s;
};
// Node's own 'close' comes too early: hold it until every stream we gave has ended, then emit it exactly once.
const holdClose = (child, streams) => {
  const emit = child.emit.bind(child);
  const done = new Set();
  let held = null, fired = false;
  child.emit = function (ev, ...args) {
    if (ev === 'close' && !fired) {
      if (done.size >= streams.length) { fired = true; return emit('close', ...args); }
      held = args;
      return false;
    }
    return emit(ev, ...args);
  };
  const release = (s) => {
    if (done.has(s)) return;
    done.add(s);
    if (fired || held === null || done.size < streams.length) return;
    const args = held; held = null; fired = true;
    emit('close', ...args);
  };
  for (const s of streams) {
    s.on('close', () => release(s));
    s.on('end', () => release(s));
  }
};
const spawn = cp.ChildProcess.prototype.spawn;
cp.ChildProcess.prototype.spawn = function (o) {
  const n = norm(o && o.stdio);
  if (n === null) return spawn.call(this, o);
  if (n.refuse) throw refusal(o && o.file);
  if (!n.any) return spawn.call(this, o);
  const opts = { ...(o || {}) }, streams = [], fds = [], thrown = [];
  opts.stdio = n.list.slice();
  for (let i = 0; i < 3; i++) {
    const given = n.list[i];
    if (!isPipe(given) && given !== 'ignore') continue;
    const file = makeFile();
    if (given === 'ignore') {
      fs.closeSync(fs.openSync(file, 'w'));
      const fd = fs.openSync(file, i === 0 ? 'r' : 'w');
      fds.push(fd); opts.stdio[i] = fd; thrown.push(file);
    } else if (i === 0) {
      fs.closeSync(fs.openSync(file, 'w'));
      const fd = fs.openSync(file, 'r');
      fds.push(fd); opts.stdio[i] = fd; thrown.push(file);
      streams[0] = stdinOf(this);
    } else {
      const fd = fs.openSync(file, 'w');
      fds.push(fd); opts.stdio[i] = fd;
      streams[i] = follow(file, this);
    }
  }
  let r;
  try {
    r = spawn.call(this, opts);
  } catch (e) {
    for (const st of streams) if (st && st._end) st._end();
    throw e;
  } finally {
    for (const fd of fds) { try { fs.closeSync(fd); } catch (e) { } }      // the child holds its own copy of the handles
  }
  this.stdin = streams[0] || this.stdin;
  this.stdout = streams[1] || this.stdout;
  this.stderr = streams[2] || this.stderr;
  const arr = n.list.slice();
  for (let i = 0; i < arr.length; i++) arr[i] = streams[i] || null;
  this.stdio = arr;
  this.once('exit', () => { for (const f of thrown) { try { fs.unlinkSync(f); } catch (e) { } } });
  holdClose(this, streams.slice(1).filter(Boolean));
  return r;
};
const syncSpawn = cp.spawnSync;
// file, args?, options?: the pipes become files; options.input fills the file of place 0 before the child starts.
const runSync = (file, args, options) => {
  let a = args, o = options || {};
  if (a !== null && typeof a === 'object' && !Array.isArray(a) && !ArrayBuffer.isView(a)) { o = a; a = undefined; }
  const n = norm(o.stdio);
  if (n === null) return syncSpawn(file, a, o);
  if (n.refuse) return { pid: 0, output: null, stdout: null, stderr: null, status: null, signal: null, error: refusal(file) };
  if (!n.any) return syncSpawn(file, a, o);
  const enc = typeof o.encoding === 'string' && o.encoding !== 'buffer' ? o.encoding : null;
  const list = n.list.slice(), made = [null, null, null], seen = [false, false, false], fds = [];
  for (let i = 0; i < 3; i++) {
    const read = isPipe(list[i]);
    if (!read && list[i] !== 'ignore') continue;
    made[i] = makeFile(); seen[i] = read;
    if (i === 0) {
      fs.writeFileSync(made[i], !read || o.input === undefined || o.input === null ? '' : o.input);
      const fd = fs.openSync(made[i], 'r');
      fds.push(fd); list[i] = fd;
    } else {
      const fd = fs.openSync(made[i], 'w');
      fds.push(fd); list[i] = fd;
    }
  }
  let r;
  try {
    r = syncSpawn(file, a, { ...o, stdio: list });
  } finally {
    for (const fd of fds) { try { fs.closeSync(fd); } catch (e) { } }
  }
  if (r.error) {
    for (const f of made) if (f !== null) { try { fs.unlinkSync(f); } catch (e) { } }
    return { ...r, output: [null, null, null], stdout: null, stderr: null };
  }
  const grab = (i) => {
    let buf;
    try { buf = fs.readFileSync(made[i]); } catch (e) { buf = Buffer.alloc(0); }
    try { fs.unlinkSync(made[i]); } catch (e) { }
    return !seen[i] ? null : enc ? buf.toString(enc) : buf;
  };
  const out = [null, made[1] === null ? null : grab(1), made[2] === null ? null : grab(2)];
  if (made[0] !== null) { try { fs.unlinkSync(made[0]); } catch (e) { } }
  return { ...r, output: out, stdout: out[1], stderr: out[2] };
};
cp.spawnSync = (file, args, options) => runSync(file, args, options);
const text = (x) => (x === null || x === undefined ? '' : Buffer.isBuffer(x) ? x.toString('utf8') : String(x));
const failed = (file, args, r) => {
  const e = new Error('Command failed: ' + file + (Array.isArray(args) && args.length ? ' ' + args.join(' ') : '') + '\\n' + text(r.stderr));
  Object.assign(e, { status: r.status, signal: r.signal, stdout: r.stdout, stderr: r.stderr, output: r.output, pid: r.pid });
  return e;
};
cp.execFileSync = (file, args, options) => {
  let a = args, o = options || {};
  if (a !== null && typeof a === 'object' && !Array.isArray(a) && !ArrayBuffer.isView(a)) { o = a; a = undefined; }
  const held = o.stdio === undefined;
  const r = runSync(file, a, o);
  if (held && r.stderr) process.stderr.write(r.stderr);
  if (r.error) throw r.error;
  if (r.status !== 0) throw failed(file, a, r);
  return r.stdout;
};
cp.execSync = (command, options) => {
  const o = { ...(options && typeof options === 'object' ? options : {}), shell: (options && options.shell) || true };
  const held = o.stdio === undefined;
  const r = runSync(command, [], o);
  if (held && r.stderr) process.stderr.write(r.stderr);
  if (r.error) throw r.error;
  if (r.status !== 0) throw failed(command, [], r);
  return r.stdout;
};
require('module').syncBuiltinESMExports();
"""


def _environment(cap: dict, scratch: Path) -> dict[str, str]:
    bins = []
    for entry in cap["toolchains"]:
        for r in _roots([entry]):
            sub = [entry["bin"]] if isinstance(entry, dict) and entry.get("bin") else []
            bins += [str(b) for b in (*(r / x for x in sub), r / "bin", r) if b.is_dir()]
    if platforms.WINDOWS:
        root = os.environ.get("SystemRoot")
        system = [f"{root}\\System32", root] if root else []
        env = {"PATH": os.pathsep.join(dict.fromkeys([*bins, *system])), "HOME": str(scratch / "home"),
               "TMPDIR": str(scratch / "tmp"), "USERPROFILE": str(scratch / "home"), "TEMP": str(scratch / "tmp"),
               "TMP": str(scratch / "tmp"), "LANG": "en_US.UTF-8", "USER": "atlas-verify", "LOGNAME": "atlas-verify"}
        env.update({k: os.environ[k] for k in ("SystemRoot", "ComSpec", "PATHEXT") if os.environ.get(k)})
    else:
        env = {"PATH": os.pathsep.join(dict.fromkeys([*bins, "/usr/bin", "/bin", "/usr/sbin", "/sbin"])), "HOME": str(scratch / "home"),
               "TMPDIR": str(scratch / "tmp"), "LANG": "en_US.UTF-8", "USER": "atlas-verify", "LOGNAME": "atlas-verify"}
    if platforms.WINDOWS:
        (scratch / "python").mkdir(exist_ok=True)
        (scratch / "python" / "sitecustomize.py").write_text(NO_NUL, encoding="utf-8")
        (scratch / "python" / "first.cjs").write_text(NODE_FIRST, encoding="utf-8")
    for k, v in cap["env"].items():
        env[k] = str(_roots([v])[0]) if isinstance(v, dict) else _expand(str(v))
    if platforms.WINDOWS:
        env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(scratch / "python"), env.get("PYTHONPATH")]))
        env["NODE_OPTIONS"] = " ".join(filter(None, [f'--require "{(scratch / "python" / "first.cjs").as_posix()}"', env.get("NODE_OPTIONS")]))
    return env


def _may_run(cap: dict, name: str) -> bool:
    """Whether the profile allows this program name. On Windows a name is compared without its ending .exe and
    without letter case, because that is how the system finds it."""
    if not platforms.WINDOWS:
        return name in cap["executables"]
    def bare(x: str) -> str:
        x = x.casefold()
        return x[:-4] if x.endswith(".exe") else x
    return bare(name) in {bare(x) for x in cap["executables"]}


def _resolve_argv0(cap: dict, argv0: str, cwd: Path, project: Path, env: dict) -> str:
    name = os.path.basename(argv0)
    if "/" in argv0 or (platforms.WINDOWS and "\\" in argv0):
        path = canonical(cwd / argv0)
        literal = Path(os.path.normpath(cwd / argv0))
        if is_within(literal, project):
            if not cap["project_executables"]:
                raise SandboxUnavailable(f"'{name}' is a project file and this sandbox does not run project executables")
            return str(literal)                   # keep a venv's own path; the kernel decides what it may reach
        allowed = () if platforms.WINDOWS else (Path("/usr"), Path("/bin"))      # Windows has no /usr and /bin folders
        if not _may_run(cap, name) or not any(is_within(path, r) for r in (*allowed, *_roots(cap["toolchains"]))):
            raise SandboxUnavailable(f"'{argv0}' is not an executable this sandbox allows")
        # an environment outside the project finds its packages by the path it was started with; the kernel checks both
        return str(literal) if any(is_within(literal, r) for r in _roots(cap["toolchains"])) else str(path)
    if not _may_run(cap, name):
        raise SandboxUnavailable(f"'{name}' is not an executable this sandbox allows ({cap['executables']})")
    found = shutil.which(name, path=env["PATH"])
    if not found:
        raise SandboxUnavailable(f"'{name}' was not found in the sandbox toolchains")
    return found


def _staged_writes(cap: dict, project: Path, inside: dict | None, area: Path) -> list[tuple[Path, Path, Path, list[Path]]]:
    """Every declared write folder of the project, copied into the private `area`, its manifest beside it. The check
    writes on the copies at the place of the folders; Atlas brings the changes back after the run. The `area` and the
    manifests never reach the sandbox. Folders the path passes through are created when missing and remembered, so a
    failed run leaves none behind."""
    closed = [canonical(x) for x in (inside or {}).get("closed", ())]
    read_only = [canonical(x) for x in (inside or {}).get("read_only", ())]
    staged, made = [], []
    try:
        for i, rel in enumerate(cap["project_writes"]):
            folder = _project_write(project, rel)
            here, cur = [], project
            try:
                for part in folder.relative_to(project).parts:
                    cur = cur / part
                    if os.path.lexists(cur):
                        if is_link(cur) or not cur.is_dir():
                            raise SandboxUnavailable(f"project write folder '{rel}' passes through {cur}, which is not a real folder")
                    else:
                        os.mkdir(cur)
                        here.append(cur)
                        made.append(cur)
                copy, manifest = area / f"w{i}", area / f"w{i}.json"
                staging.make(folder, copy, manifest, closed=closed, read_only=read_only)
            except OSError as e:
                raise SandboxUnavailable(f"a write folder could not be copied: {e.strerror}: {e.filename}") from e
            staged.append((folder, copy, manifest, here))
    except BaseException:
        for q in reversed(made):
            with contextlib.suppress(OSError):
                os.rmdir(q)
        raise
    return staged


def _in_area() -> bool:
    """Whether this run goes through the Windows fence (`winfence`), whose launcher gives rights only inside one
    folder, the area, so everything the check may see is staged into it first."""
    return platforms.WINDOWS or platforms.sandbox()["mechanism"] == "AppContainer"


def _cannot(cap: dict) -> None:
    """Every capability this sandbox cannot keep is a refusal, named. Both fences ask before they build anything."""
    denied = []
    if cap["network"] in ("loopback", "outbound"):
        denied.append("network")
    for key in sorted(LINUX_REFUSES):
        if cap.get(key):
            denied.append(key)
    if denied:
        raise SandboxUnavailable("this system's sandbox cannot give a check: " + ", ".join(denied))


def _secret_files(roots) -> list[Path]:
    """The secret files below these roots, as they are seen from inside: a name that does not say what it holds,
    so no filter may mask its use."""
    hidden = re.compile(SECRET_FILES, re.IGNORECASE if platforms.WINDOWS else 0)       # Windows opens a name in any letter case
    out = []
    for root in roots:
        for dirpath, _dirs, files in os.walk(root, followlinks=False):
            for name in files:
                q = Path(dirpath) / name
                if hidden.search(q.as_posix()):             # the pattern is written with /
                    out.append(q)
    return out


def _largest(*folders: Path) -> int:
    """The size of the largest file below these folders, never through a link: how big one file of the run grew."""
    biggest = 0
    for folder in folders:
        for dirpath, dirs, files in os.walk(folder, followlinks=False):
            dirs[:] = [d for d in dirs if not is_link(Path(dirpath) / d)]
            for name in files:
                q = Path(dirpath) / name
                if not is_link(q):
                    try:
                        biggest = max(biggest, q.lstat().st_size)
                    except OSError:
                        pass
    return biggest


def _venvs(copy: Path, places: dict[str, str]) -> None:
    """A Python environment in the project names its Python by a path outside of it (pyvenv.cfg). In the copy the name
    becomes the place where that Python lies in the area; without this its python.exe starts nothing."""
    for folder in (copy, *(d for d in copy.iterdir() if d.is_dir() and not is_link(d))):
        file = folder / "pyvenv.cfg"
        if is_link(file) or not file.is_file():
            continue
        lines = file.read_text(encoding="utf-8", errors="surrogateescape").splitlines()
        for i, line in enumerate(lines):
            key, sep, value = line.partition("=")
            if sep and key.strip() in ("home", "executable", "base-prefix", "base-exec-prefix", "base-executable"):
                lines[i] = f"{key.strip()} = {winfence.inside(places, value.strip())}"
        file.write_text("\n".join(lines) + "\n", encoding="utf-8", errors="surrogateescape")


def _area(cap: dict, project: Path, where: Path, evidence: Path, token: str, inside: dict | None,
          area: Path) -> tuple[Fence, Path, list]:
    """The same capability profile as a Fence for the Windows launcher, which gives rights only inside one folder:
    everything the check may see is staged into the empty private `area` first. Returns the fence, the scratch
    folder and the pairs (manifest, only) that `staging.apply` brings back after the run."""
    _cannot(cap)
    writes = [(_project_write(project, rel), area / "p" / rel) for rel in cap["project_writes"]]      # an invalid rel refuses before anything is copied
    scratch = area / "s"
    scratch.mkdir()
    for d in ("home", "tmp"):
        (scratch / d).mkdir()
    closed = [canonical(x) for x in (inside or {}).get("closed", ())]
    read_only = [canonical(x) for x in (inside or {}).get("read_only", ())]
    staging.make(project, area / "p", area / "p.json", closed=closed, read_only=read_only)
    staging.make(evidence, area / "e", area / "e.json")
    for folder, _place in writes:                    # the declared write folders exist in the copy, never through a link
        cur = area / "p"
        for part in folder.relative_to(project).parts:
            cur = cur / part
            if os.path.lexists(cur):
                if is_link(cur) or not cur.is_dir():
                    raise SandboxUnavailable(f"project write folder '{folder.relative_to(project)}' passes through {cur}, which is not a real folder")
            else:
                os.mkdir(cur)
    toolchains = _roots([*cap["toolchains"], *cap["read"]])
    shown = {project: area / "p", evidence: area / "e"}
    writable = {evidence}
    for folder, place in writes:
        shown[folder] = place                        # the check writes on the copy, at the place of the folder
        writable.add(folder)
    if cap["workspace"] == "copy":
        writable.add(project)
    programs = None if cap["project_executables"] else (*_roots(cap["toolchains"]), scratch)
    fence = Fence(mark=token, cwd=where, read=tuple(toolchains), write=(scratch,), shown_as=shown,
                  writable_views=frozenset(writable), closed=tuple([*closed, *_secret_files(toolchains)]),
                  read_only=tuple(read_only), programs=programs)
    pairs = [(area / "e.json", None)]
    if cap["project_writes"] and cap["workspace"] != "copy":          # what a check writes in a copy of its own is thrown away
        pairs.append((area / "p.json", cap["project_writes"]))
    return fence, scratch, pairs


def _fenced(cap: dict, project: Path, where: Path, scratch: Path, evidence: Path, token: str, inside: dict | None,
            staged: list) -> Fence:
    """The same capability profile as a Fence, for the Linux sandbox. Every key bubblewrap cannot keep is a refusal."""
    _cannot(cap)
    toolchains = _roots([*cap["toolchains"], *cap["read"]])
    closed = [canonical(x) for x in (inside or {}).get("closed", ())]
    closed += _secret_files(toolchains)          # secret files below the toolchains, before the project joins them
    read = [x for x in toolchains if not is_within(x, Path("/usr"))]
    if cap["workspace"] != "copy":
        read.append(project)
    write = [scratch, evidence] + ([project] if cap["workspace"] == "copy" else [])
    shown, writable = {}, set()
    for folder, copy, _manifest, _made in staged:
        shown[folder] = copy                   # the check writes on the copy, at the place of the folder
        writable.add(folder)
    programs = None if cap["project_executables"] else (*_roots(cap["toolchains"]), scratch)
    return Fence(mark=token, cwd=where, read=tuple(read), write=tuple(write), shown_as=shown,
                 writable_views=frozenset(writable), closed=tuple(closed),
                 read_only=tuple(canonical(x) for x in (inside or {}).get("read_only", ())), programs=programs)


# ------------------------------------------------------------------ running

@contextlib.contextmanager
def unity_licensing(argv: list[str]):
    """Serve Unity licences to a sandboxed editor without showing it the licence files.

    Unity's own signed licensing client runs outside the sandbox, as a separate process started by
    Atlas from the read-only editor installation, and answers on a socket with a random name. Project
    code in the editor can talk to that client, so it can ask what Unity itself may ask; it cannot read the
    licence files, the owner's home or the client's memory. Yields extra editor arguments and the socket."""
    app = next((p for p in canonical(argv[0]).parents if p.name == "Unity.app"), None)
    client = app / "Contents/Helpers/UnityLicensingClient.app" if app else None
    if client is None or not is_within(client, Path("/Applications/Unity/Hub/Editor")):
        raise SandboxUnavailable("Unity licensing is only available for editors installed by Unity Hub")
    sig = subprocess.run(["/usr/bin/codesign", "--verify", "--strict", "-R", f'=anchor apple generic and certificate leaf[subject.OU] = "{UNITY_TEAM}"',
                          str(client)], capture_output=True, text=True, timeout=60, encoding="utf-8")
    if sig.returncode != 0:
        raise SandboxUnavailable(f"the Unity licensing client is not validly signed by Unity: {sig.stderr.strip()[:200]}")
    name = "atlas-" + secrets.token_hex(12)
    sock = Path(f"/private/tmp/Unity-{name}.sock")
    env = {k: os.environ[k] for k in ("HOME", "USER", "LOGNAME", "TMPDIR", "LANG") if k in os.environ} | {"PATH": "/usr/bin:/bin"}
    proc = subprocess.Popen([str(client / "Contents/MacOS/Unity.Licensing.Client"), "--namedPipe", f"Unity-{name}"], cwd="/", env=env,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        deadline = time.monotonic() + 30
        while not sock.exists():
            if proc.poll() is not None or time.monotonic() > deadline:
                raise SandboxUnavailable("the Unity licensing client did not start")
            time.sleep(0.1)
        # no window server in the sandbox, so Unity must not look for a display
        yield ["-licensingIpc", name, "-nographics"], f"/private/tmp/Unity-{name}"
    finally:
        owned.stop_child(proc, ((signal.SIGTERM, 10), (signal.SIGKILL, 10)))
        for s in Path("/private/tmp").glob(f"Unity-{name}*"):
            s.unlink(missing_ok=True)


def _limits(lim: dict):
    import resource
    def apply() -> None:
        for what, value in ((resource.RLIMIT_CPU, lim["cpu_s"]), (resource.RLIMIT_FSIZE, lim["file_mb"] << 20), (resource.RLIMIT_CORE, 0)):
            resource.setrlimit(what, (value, value))
    return apply


def run(argv: list[str], *, cap: dict, **kw):
    """Run one command in the sandbox, with the trusted helper its profile names, if any."""
    if cap.get("broker") != "unity_licensing":
        return _run(argv, cap=cap, **kw)
    with unity_licensing(argv) as (extra, sock):
        return _run([argv[0], *extra, *argv[1:]], cap={**cap, "socket_prefixes": [*cap["socket_prefixes"], sock]}, **kw)


def _run(argv: list[str], *, cap: dict, project_root: str, evidence_dir: Path, cwd: str | None = None, timeout: float | None = None,
         inside: dict | None = None):
    """Run one command in the sandbox. Returns returncode/stdout/stderr plus `stopped`
    (None, 'timeout', 'memory', 'output' or 'cleanup'). Raises SandboxUnavailable instead of running open."""
    if why := platforms.sandbox_refusal():
        raise SandboxUnavailable(why)
    project, evidence = canonical(project_root), canonical(evidence_dir)
    where = canonical(cwd or project)
    if not is_within(where, project):
        raise SandboxUnavailable(f"working folder {where} is outside the project")
    lim = cap["limits"]
    limit_s = min(float(timeout or lim["timeout_s"]), float(lim["timeout_s"]))
    scratch = area = staged = pairs = None
    try:
        token = new_mark("verify")
        members = _Members(token)
        fence = None
        if _in_area():                      # Windows: one area holds everything the check may see, staged into it first
            area = Path(tempfile.mkdtemp(prefix="av-", dir=RUN_TMP)).resolve()
            fence, scratch, pairs = _area(cap, project, where, evidence, token, inside, area)
        else:
            scratch = Path(tempfile.mkdtemp(prefix="av-", dir=RUN_TMP)).resolve()
            for d in ("home", "tmp"):
                (scratch / d).mkdir()
            if platforms.sandbox()["mechanism"] == "bubblewrap":
                if cap["workspace"] != "copy" and cap["project_writes"]:
                    area = Path(tempfile.mkdtemp(prefix="avs-", dir=RUN_TMP))
                    staged = _staged_writes(cap, project, inside, area)
                fence = _fenced(cap, project, where, scratch, evidence, token, inside, staged or [])
            else:
                sbpl, params = build_profile(cap, project, scratch, evidence, token, inside)
        env = _environment(cap, scratch)
        if argv[0] in cap["launchers"]:          # start a tool directly when its own wrapper would write to the SDK
            argv = [re.sub(r"\{([A-Z_]+)\}", lambda m: env[m.group(1)], a) for a in cap["launchers"][argv[0]]] + list(argv[1:])
        target = [_resolve_argv0(cap, argv[0], where, project, env), *(a.replace("{scratch}", str(scratch)) for a in argv[1:])]
        box = None
        if pairs is not None:
            box = winfence.prepare(fence, target, env, area, memory_mb=lim["memory_mb"], cpu_s=lim["cpu_s"])
            _venvs(area / "p", box.places)
            cmd, place = box.argv, box.cwd
        elif fence is not None:
            cmd, place = bubble.command(fence, target), str(where)
        else:
            cmd = [SANDBOX_EXEC, "-p", sbpl]
            for i, v in enumerate(params):
                cmd += ["-D", f"P{i}={v}"]
            cmd += target
            place = str(where)
        stopped = None
        with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
            keeper = Keeper(mark=token)          # ends the run if this process is killed
            if box is not None:
                proc = subprocess.Popen(cmd, cwd=place, env=box.env, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                        close_fds=True, **platforms.apart())
            else:
                proc = subprocess.Popen(cmd, cwd=place, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                        start_new_session=True, close_fds=True, preexec_fn=_limits(lim))
            deadline = time.monotonic() + limit_s
            size_seen = 0.0
            try:
                while proc.poll() is None:
                    rss_kb = members.rss_kb()
                    if time.monotonic() >= deadline:
                        stopped = "timeout"
                    elif rss_kb > lim["memory_mb"] * 1024:
                        stopped = "memory"
                    elif os.fstat(out.fileno()).st_size + os.fstat(err.fileno()).st_size > lim["output_mb"] << 20:
                        stopped = "output"
                    elif pairs is not None and time.monotonic() >= size_seen:
                        size_seen = time.monotonic() + 2
                        if _largest(area / "s", area / "e", area / "p") > lim["file_mb"] << 20:
                            stopped = "output"
                    if stopped:
                        break
                    try:
                        proc.wait(timeout=0.2)
                    except subprocess.TimeoutExpired:
                        pass
            finally:
                ended = proc.poll() is not None
                if pairs is not None and not ended:
                    owned.kill_group(proc.pid, reap=proc.poll, mark=token)      # the job ends everything of the run
                elif pairs is not None:
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        proc.wait(timeout=10)                 # the program ended by itself: the launcher has its time to end
                leftovers, gone = members.kill()
                if not ended and pairs is None:
                    try:
                        proc.kill()          # sandbox-exec itself, if it had not applied the profile yet
                    except ProcessLookupError:
                        pass
                rc = proc.wait()
                keeper.dismiss() if gone else keeper.end()
            if not gone:
                stopped = "cleanup"          # something of this run may still be alive: never report success
            if stopped is None and os.fstat(out.fileno()).st_size + os.fstat(err.fileno()).st_size > lim["output_mb"] << 20:
                stopped = "output"          # finished between two checks
            if stopped is None and pairs is not None and _largest(area / "s", area / "e", area / "p") > lim["file_mb"] << 20:
                stopped = "output"          # Windows has no limit for one file: it is looked at once more at the end
            texts = []
            for f in (out, err):
                f.seek(0)
                texts.append(f.read(lim["output_mb"] << 20).decode("utf-8", "replace"))
        if fence is not None and fence.programs is not None and rc == 126 and texts[1].startswith("onlyrun: cannot limit programs"):
            raise SandboxUnavailable(texts[1].splitlines()[0])          # the limit itself failed: never report the run as a check
        if pairs is not None and rc == 126 and texts[1].startswith("cage: cannot confine"):
            raise SandboxUnavailable(texts[1].splitlines()[0])          # the launcher could not confine: never report the run as a check
        if pairs is not None and gone:
            for manifest, only in (pairs if stopped is None else pairs[:1]):
                staging.apply(manifest, only=only)      # a stopped run brings back only the evidence; conflicts are ignored, apply never overwrites
        if staged and gone and stopped is None:
            for _folder, _copy, manifest, _made in staged:
                staging.apply(manifest)          # conflicts are ignored for these folders: they hold build results, and apply never overwrites
        return SimpleNamespace(returncode=None if stopped else rc, stdout=texts[0], stderr=texts[1], stopped=stopped,
                               leftover_processes=leftovers)
    finally:
        made = [q for _folder, _copy, _manifest, m in staged or () for q in m]
        for q in reversed(made):                 # one list over all entries together, so a parent made first is removed after its children
            with contextlib.suppress(OSError):
                os.rmdir(q)                  # folders that did not exist before the run and are still empty
        if area is not None:
            remove_tree(area)                 # on Windows the scratch and both copies lie inside it
        if scratch is not None and not (area is not None and is_within(scratch, area)):
            remove_tree(scratch)


def safe_write(folder: Path, name: str, text: str) -> Path:
    """Write a file, as Atlas, into a folder sandboxed code could also write to. Whatever it left under
    that name is removed, never followed or reused; the new file must be created by this call."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,120}", name):
        raise OSError(f"invalid file name {name!r}")
    if platforms.WINDOWS:            # the program wrote in a copy and has ended: nothing of it is here to swap a name meanwhile
        if is_link(folder):
            raise OSError(f"{folder} is a link")
        with contextlib.suppress(FileNotFoundError):
            os.unlink(folder / name)
        fd = platforms.open_nofollow(folder / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
        with os.fdopen(fd, "w", encoding="utf-8", errors="replace") as fh:
            fh.write(text)
        return folder / name
    dfd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        try:
            os.unlink(name, dir_fd=dfd)
        except FileNotFoundError:
            pass
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dfd)
        with os.fdopen(fd, "w", encoding="utf-8", errors="replace") as fh:
            fh.write(text)
    finally:
        os.close(dfd)
    return folder / name


def safe_read(path: Path, roots: list[Path], max_bytes: int = 32 << 20, closed: tuple = ()) -> str | None:
    """Read a file sandboxed code may have produced, as Atlas. A symlink planted there must not make
    Atlas read something else, so the check is on the file actually opened."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_BINARY", 0))
    except OSError:
        return None
    with os.fdopen(fd, "rb") as fh:
        real = opened_path(fd)
        if real is None:                # "nothing to read" would let a check pass that saw nothing
            fail("this system cannot tell which file is open, so Atlas does not trust its content", "isolation_unavailable")
        st = os.fstat(fd)
        home = next((r for r in map(canonical, roots) if is_within(real, r)), None)      # the evidence folder comes first
        if home is None or any(is_within(real, canonical(c)) and not is_within(home, canonical(c)) for c in closed) or not stat.S_ISREG(st.st_mode) or st.st_nlink > 1 or st.st_size > max_bytes:
            return None
        return fh.read(max_bytes).decode("utf-8", "replace")
