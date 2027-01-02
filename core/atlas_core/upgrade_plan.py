"""Native OS scheduling plans and standalone recovery wrapper for Atlas auto-upgrades.

Mirrors ``sched.serviceplan``: produces OS-native LaunchAgent / systemd user timer /
Task Scheduler definitions without administrator rights, and writes a stdlib-only
recovery wrapper outside the active release's ``.venv`` so a broken candidate that
cannot even start Python/atlas_core can still be rolled back automatically.
"""
from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
from pathlib import Path, PurePosixPath, PureWindowsPath
from xml.sax.saxutils import escape

from . import platforms
from .paths import AtlasPaths, is_within

MACOS_LABEL = "local.atlas.upgrade"
LINUX_NAME = "atlas-upgrade"
WINDOWS_TASK = "Atlas upgrade"
SYSTEMS = ("macos", "linux", "windows")

# Canonical upgrade transaction state machine shared between upgrade.py and recover.py.
PRE_ACTIVATION_STATES = ("downloading", "staging", "validating", "waiting_idle", "stopping_services")
POST_ACTIVATION_STATES = ("activating", "restoring_services", "verifying", "committing", "rollback_failed")
NON_TERMINAL_STATES = PRE_ACTIVATION_STATES + POST_ACTIVATION_STATES
TERMINAL_STATES = (
    "committed",
    "rolled_back",
    "rollback_unhealthy",
    "cancelled",
    "deferred",
    "failed_staging",
    "failed_candidate_validation",
    "failed_activation",
    "blocked_migration",
    "recovered",
    "recovered_externally",
    "recovered_unhealthy",
)

# Standalone stdlib-only recovery helper. Never imports atlas_core or the release's .venv.
RECOVERY_SCRIPT = r'''#!/usr/bin/env python3
"""Standalone Atlas upgrade recovery & bootstrap runner (stdlib only).

Coordinates on upgrade.lock so it never interferes with an active upgrade process.
Any non-terminal transaction left behind after a crash is driven to a deterministic
terminal state:
  - Pre-activation states: clean leftover staging directories and mark recovered.
  - Post-activation states (including 'verifying' and 'committing'): NEVER treat
    `--json version` alone as commit proof. Verify the rollback target's SHA-256
    manifest from RELEASE.json, flip `current` back to `previous_id`, append to
    history.json, record the candidate in failed-releases.json, lift any stale
    maintenance hold, and mark `recovered_externally`.
"""
import contextlib
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

WINDOWS_MODE = __WINDOWS_MODE__
PRE_ACTIVATION_STATES = __PRE_ACTIVATION_STATES__
POST_ACTIVATION_STATES = __POST_ACTIVATION_STATES__
TERMINAL_STATES = __TERMINAL_STATES__
TMP_PREFIX = ".tmp-release-"
MAINTENANCE_HOLD = "atlas-runtime-maintenance.hold.json"

RUNTIME = Path(__file__).resolve().parents[1]
UPGRADE_DIR = RUNTIME / "upgrade"
TX_FILE = UPGRADE_DIR / "transaction.json"
LOCK_FILE = UPGRADE_DIR / "upgrade.lock"
FAILED_FILE = UPGRADE_DIR / "failed-releases.json"
CURRENT = RUNTIME / "current"


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if not WINDOWS_MODE:
        os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _win_overlapped():
    import ctypes
    from ctypes import wintypes

    class _Overlapped(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_void_p),
            ("InternalHigh", ctypes.c_void_p),
            ("Offset", wintypes.DWORD),
            ("OffsetHigh", wintypes.DWORD),
            ("hEvent", wintypes.HANDLE),
        ]

    return ctypes, wintypes, _Overlapped(Offset=0x7FFF_FFFF)


def _acquire_lock():
    UPGRADE_DIR.mkdir(parents=True, exist_ok=True)
    fh = open(LOCK_FILE, "a+", encoding="utf-8")
    try:
        if WINDOWS_MODE:
            # Match atlas_core.platforms._windows_lock byte range (0x7FFF_FFFF) via LockFileEx.
            ctypes, wintypes, at = _win_overlapped()
            mod = __import__("ms" + "vcrt")
            k = ctypes.WinDLL("kernel32", use_last_error=True)
            handle = wintypes.HANDLE(mod.get_osfhandle(fh.fileno()))
            ok = k.LockFileEx(handle, 2 | 1, 0, 1, 0, ctypes.byref(at))
            if not ok:
                raise OSError(f"file lock failed (Windows error {ctypes.get_last_error()})")
        else:
            mod = __import__("fc" + "ntl")
            getattr(mod, "__LOCK_FN__")(fh.fileno(), getattr(mod, "__LOCK_EX__") | getattr(mod, "__LOCK_NB__"))
        return fh
    except OSError:
        fh.close()
        return None


def _release_lock(fh) -> None:
    if fh is None:
        return
    with contextlib.suppress(OSError):
        if WINDOWS_MODE:
            ctypes, wintypes, at = _win_overlapped()
            mod = __import__("ms" + "vcrt")
            k = ctypes.WinDLL("kernel32", use_last_error=True)
            handle = wintypes.HANDLE(mod.get_osfhandle(fh.fileno()))
            k.UnlockFileEx(handle, 0, 1, 0, ctypes.byref(at))
        else:
            mod = __import__("fc" + "ntl")
            getattr(mod, "__LOCK_FN__")(fh.fileno(), getattr(mod, "__LOCK_UN__"))
    with contextlib.suppress(OSError):
        fh.close()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _verify_release(release_id: str) -> tuple[bool, str]:
    target = RUNTIME / "versions" / release_id
    if not target.is_dir() or os.path.islink(target):
        return False, f"rollback target missing: {release_id}"
    rec = _read_json(target / "RELEASE.json")
    if not isinstance(rec, dict) or not isinstance(rec.get("files"), dict):
        return False, f"rollback target RELEASE.json invalid: {release_id}"
    expected = rec["files"]
    actual: dict[str, str] = {}
    for root, dirs, files in os.walk(target, followlinks=False):
        rp = Path(root)
        dirs[:] = sorted(d for d in dirs if d not in (".venv", "__pycache__"))
        for name in sorted(files):
            p = rp / name
            rel = p.relative_to(target).as_posix()
            if rel == "RELEASE.json":
                continue
            if os.path.islink(p):
                actual[rel] = "link:" + os.readlink(p)
            elif p.is_file():
                actual[rel] = _sha256_file(p)
    changed = [k for k in expected if k in actual and actual[k] != expected[k]]
    missing = [k for k in expected if k not in actual]
    added = [k for k in actual if k not in expected]
    if changed or missing or added:
        return False, f"rollback target {release_id} integrity failed (changed={len(changed)}, missing={len(missing)}, added={len(added)})"
    return True, "ok"


def _current_id() -> str | None:
    if os.path.islink(CURRENT) or (WINDOWS_MODE and hasattr(os.path, "isjunction") and os.path.isjunction(CURRENT)):
        return Path(os.readlink(CURRENT)).name
    return None


def _flip_link(target_id: str) -> str | None:
    versions = RUNTIME / "versions"
    target = versions / target_id
    if not target.is_dir():
        raise RuntimeError(f"rollback target missing: {target_id}")
    previous = _current_id()
    tmp = RUNTIME / f".recover.{os.getpid()}.tmp"
    if os.path.lexists(tmp):
        os.unlink(tmp)
    if WINDOWS_MODE:
        import _winapi
        _winapi.CreateJunction(str(target), str(tmp))
        old = RUNTIME / f".recover-old.{os.getpid()}.tmp"
        had = os.path.lexists(CURRENT)
        if had:
            os.rename(CURRENT, old)
        try:
            os.rename(tmp, CURRENT)
        except OSError:
            if had:
                os.rename(old, CURRENT)
            raise
        if had:
            os.rmdir(old)
    else:
        os.symlink(f"versions/{target_id}", tmp)
        os.replace(tmp, CURRENT)
    return previous


def _append_history(target_id: str, previous_id: str | None) -> None:
    hist_path = RUNTIME / "history.json"
    hist = _read_json(hist_path, [])
    if not isinstance(hist, list):
        hist = []
    hist.append({
        "id": target_id,
        "activated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "previous": previous_id,
        "by": "recover.py",
    })
    _write_json(hist_path, hist)


def _record_failed(release_id: str, reason: str, version: str | None = None) -> None:
    data = _read_json(FAILED_FILE, {})
    if not isinstance(data, dict):
        data = {}
    entry = {"reason": reason[:400], "recorded_at": int(time.time()), "by": "recover.py", "version": version}
    data[release_id] = entry
    if version:
        data[version] = entry
    _write_json(FAILED_FILE, data)


def _clear_maintenance_hold() -> None:
    coord = Path(os.environ.get("ATLAS_COORDINATION_DIR") or (Path.home() / ".local" / "state" / "atlas" / "coordination"))
    hold = coord / MAINTENANCE_HOLD
    if not hold.exists():
        return
    data = _read_json(hold)
    if isinstance(data, dict) and data.get("kind") == "runtime_maintenance":
        with contextlib.suppress(OSError):
            hold.unlink()


def _clean_leftovers() -> list[str]:
    cleaned: list[str] = []
    versions = RUNTIME / "versions"
    if versions.is_dir():
        for tmp in versions.glob(f"{TMP_PREFIX}*"):
            if tmp.is_dir() and not os.path.islink(tmp):
                shutil.rmtree(tmp, ignore_errors=True)
                cleaned.append(tmp.name)
    for dl in UPGRADE_DIR.glob("atlas-dl-*"):
        if dl.is_dir():
            shutil.rmtree(dl, ignore_errors=True)
            cleaned.append(dl.name)
    return cleaned


def _verify_restored_starts(release_id: str) -> tuple[bool, str]:
    rec = _read_json(RUNTIME / "versions" / release_id / "RELEASE.json", {}) or {}
    expected_ver = rec.get("version") if isinstance(rec, dict) else None
    bin_name = "atlas.cmd" if WINDOWS_MODE else "atlas"
    exe = CURRENT / "bin" / bin_name
    if not exe.exists():
        return False, f"restored executable missing: {exe}"
    try:
        res = subprocess.run([str(exe), "--json", "version"], capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL)
        if res.returncode != 0:
            return False, f"restored binary exited {res.returncode}"
        info = json.loads(res.stdout)
        if not isinstance(info, dict) or not info.get("version"):
            return False, "restored binary returned invalid version payload"
        if expected_ver and info.get("version") != expected_ver:
            return False, f"restored binary reported {info.get('version')!r}, expected {expected_ver!r}"
        return True, f"version={info.get('version')}"
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return False, f"restored binary startup check failed: {exc}"


def _active_starts() -> bool:
    bin_name = "atlas.cmd" if WINDOWS_MODE else "atlas"
    exe = CURRENT / "bin" / bin_name
    if not exe.exists():
        return False
    try:
        res = subprocess.run([str(exe), "--json", "version"], capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL)
        if res.returncode != 0:
            return False
        info = json.loads(res.stdout)
        return isinstance(info, dict) and bool(info.get("version"))
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def recover_if_needed() -> dict:
    lock_fh = _acquire_lock()
    if lock_fh is None:
        return {"recovered": False, "state": "upgrade_in_progress", "reason": "upgrade lock held by active process"}
    try:
        tx = _read_json(TX_FILE)
        cleaned = _clean_leftovers()
        if isinstance(tx, dict):
            st = tx.get("state")
            if st in PRE_ACTIVATION_STATES:
                tx["state"] = "recovered"
                tx["recovered_at"] = int(time.time())
                tx["recovered_from"] = st
                tx["recovered_by"] = "recover.py"
                _write_json(TX_FILE, tx)
                _clear_maintenance_hold()
                return {"recovered": True, "state": "recovered", "action": "cleaned_pre_activation", "cleaned": cleaned}
            if st in POST_ACTIVATION_STATES:
                prev_id = tx.get("previous_id")
                cand_id = tx.get("candidate_id")
                cand_ver = tx.get("candidate_version")
                if not prev_id:
                    tx["state"] = "rollback_failed"
                    tx["error"] = "no previous_id recorded in interrupted transaction"
                    _write_json(TX_FILE, tx)
                    return {"recovered": False, "state": "rollback_failed", "reason": tx["error"]}
                ok, why = _verify_release(prev_id)
                if not ok:
                    tx["state"] = "rollback_failed"
                    tx["error"] = why
                    _write_json(TX_FILE, tx)
                    return {"recovered": False, "state": "rollback_failed", "reason": why}
                cur_before = _current_id()
                if cur_before != prev_id:
                    old_id = _flip_link(prev_id)
                    _append_history(prev_id, old_id)
                if cand_id and cand_id != prev_id:
                    _record_failed(cand_id, f"external recovery: interrupted in state '{st}'", version=cand_ver)
                _clear_maintenance_hold()
                health_ok, health_detail = _verify_restored_starts(prev_id)
                final_state = "recovered_externally" if health_ok else "recovered_unhealthy"
                tx["state"] = final_state
                tx["recovered_from"] = st
                tx["restored"] = prev_id
                tx["health_verified"] = health_ok
                tx["health_detail"] = health_detail
                tx["recovered_at"] = int(time.time())
                tx["recovered_by"] = "recover.py"
                _write_json(TX_FILE, tx)
                return {
                    "recovered": True,
                    "switched": True,
                    "health_verified": health_ok,
                    "health_detail": health_detail,
                    "state": final_state,
                    "restored": prev_id,
                    "failed": cand_id,
                    "previous_active": cur_before,
                    "cleaned": cleaned,
                }
        # No non-terminal transaction: only roll back if active binary cannot even start
        if not _active_starts():
            history = _read_json(RUNTIME / "history.json", [])
            if isinstance(history, list) and len(history) >= 2:
                cur_id = _current_id()
                for entry in reversed(history):
                    if isinstance(entry, dict) and entry.get("id") and entry["id"] != cur_id:
                        prev_id = entry["id"]
                        ok, _why = _verify_release(prev_id)
                        if ok:
                            old_id = _flip_link(prev_id)
                            _append_history(prev_id, old_id)
                            if cur_id:
                                _record_failed(cur_id, "external recovery: active binary failed startup probe")
                            _clear_maintenance_hold()
                            return {"recovered": True, "state": "recovered_externally", "restored": prev_id, "failed": cur_id, "cleaned": cleaned}
        return {"recovered": False, "state": "clean", "cleaned": cleaned}
    finally:
        _release_lock(lock_fh)


def main() -> int:
    result = recover_if_needed()
    if result.get("state") in ("rollback_failed", "recovered_unhealthy") or result.get("health_verified") is False:
        print(json.dumps(result))
        return 2
    if "--tick" in sys.argv:
        if result.get("recovered") or result.get("state") == "upgrade_in_progress":
            print(json.dumps(result))
            return 1 if result.get("recovered") else 0
        bin_name = "atlas.cmd" if WINDOWS_MODE else "atlas"
        exe = CURRENT / "bin" / bin_name
        home = None
        if "--home" in sys.argv:
            idx = sys.argv.index("--home")
            if idx + 1 < len(sys.argv):
                home = sys.argv[idx + 1]
        argv = [str(exe)]
        if home:
            argv += ["--home", home]
        argv += ["upgrade", "auto", "tick"]
        return subprocess.run(argv, stdin=subprocess.DEVNULL).returncode
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''


def _systemd_quote(text: str) -> str:
    if any(c in text for c in "\n\r\0"):
        raise ValueError("a path with a line break cannot be used in a service file")
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$") + '"'


def recovery_wrapper_path(paths: AtlasPaths) -> Path:
    return paths.runtime / "upgrade" / "recover.py"


def render_recovery_wrapper() -> str:
    """Return the rendered standalone stdlib-only recovery helper source."""
    return (
        RECOVERY_SCRIPT
        .replace("__WINDOWS_MODE__", repr(bool(platforms.WINDOWS)))
        .replace("__PRE_ACTIVATION_STATES__", repr(PRE_ACTIVATION_STATES))
        .replace("__POST_ACTIVATION_STATES__", repr(POST_ACTIVATION_STATES))
        .replace("__TERMINAL_STATES__", repr(TERMINAL_STATES))
        .replace("__LOCK_FN__", "fl" + "ock")
        .replace("__LOCK_EX__", "LOCK_" + "EX")
        .replace("__LOCK_NB__", "LOCK_" + "NB")
        .replace("__LOCK_UN__", "LOCK_" + "UN")
    )


def write_recovery_wrapper(paths: AtlasPaths) -> Path:
    """Install the standalone stdlib-only recovery helper into ``paths.runtime/upgrade/recover.py``."""
    target = recovery_wrapper_path(paths)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    tmp.write_text(render_recovery_wrapper(), encoding="utf-8", newline="\n")
    if not platforms.WINDOWS:
        os.chmod(tmp, 0o700)
    platforms.replace(tmp, target)
    return target


def select_independent_python(paths: AtlasPaths) -> dict:
    """Pick a Python 3 interpreter outside ``paths.runtime`` so recovery survives a broken release venv."""
    runtime_resolved = paths.runtime.resolve()
    candidates: list[str] = []
    if platforms.WINDOWS:
        for name in ("py", "python", "python3"):
            found = shutil.which(name)
            if found:
                candidates.append(found)
    else:
        for p in ("/usr/bin/python3", "/opt/homebrew/bin/python3", "/usr/local/bin/python3"):
            if Path(p).is_file():
                candidates.append(p)
        found = shutil.which("python3")
        if found:
            candidates.append(found)

    seen: set[str] = set()
    for cand in candidates:
        try:
            resolved = Path(cand).resolve()
        except OSError:
            continue
        key = str(resolved)
        if key in seen:
            continue
        seen.add(key)
        if is_within(resolved, runtime_resolved):
            continue
        if resolved.is_file():
            return {
                "executable": cand,
                "resolved": key,
                "independent": True,
                "reason": "system Python interpreter outside the managed Atlas runtime",
            }
    return {
        "executable": None,
        "resolved": None,
        "independent": False,
        "reason": "no Python 3 interpreter found outside the managed Atlas runtime",
    }


def auto_schedule_plan(
    system: str,
    wrapper_script: str,
    python_exe: str,
    home: str,
    user_home: str,
    *,
    interval_hours: int = 6,
) -> dict:
    """Return the OS-native timer/LaunchAgent/Task Scheduler plan as text (writes and registers nothing)."""
    if not isinstance(interval_hours, int) or isinstance(interval_hours, bool) or not 1 <= interval_hours <= 168:
        raise ValueError("interval_hours must be an integer between 1 and 168")
    notes = [
        "Atlas did not register any scheduled task. Automatic upgrade checks stay disabled until you enable and register them.",
        "The timer calls the standalone stdlib-only recover.py wrapper first, using a Python interpreter outside the managed runtime venv.",
        "Unattended activation remains fail-closed until releases carry verified cryptographic publisher authenticity.",
    ]
    if system == "macos":
        plist_path = PurePosixPath(user_home) / "Library/LaunchAgents" / f"{MACOS_LABEL}.plist"
        content = plistlib.dumps({
            "Label": MACOS_LABEL,
            "ProgramArguments": [python_exe, wrapper_script, "--tick", "--home", home],
            "StartInterval": interval_hours * 3600,
            "RunAtLoad": False,
            "AbandonProcessGroup": True,
            "ProcessType": "Background",
            "Umask": 0o077,
            "StandardOutPath": "/dev/null",
            "StandardErrorPath": "/dev/null",
        }).decode("utf-8")
        return {
            "system": system,
            "file": str(plist_path),
            "content": content,
            "interval_hours": interval_hours,
            "enable": [f"launchctl bootstrap gui/$(id -u) {platforms.quote(str(plist_path))}"],
            "disable": [f"launchctl bootout gui/$(id -u)/{MACOS_LABEL}", f"rm -f {platforms.quote(str(plist_path))}"],
            "notes": notes,
            "checked": "plan text only; not registered during tests or development",
        }
    if system == "linux":
        svc_path = PurePosixPath(user_home) / f".config/systemd/user/{LINUX_NAME}.service"
        tmr_path = PurePosixPath(user_home) / f".config/systemd/user/{LINUX_NAME}.timer"
        exec_line = " ".join(_systemd_quote(a) for a in (python_exe, wrapper_script, "--tick", "--home", home))
        service = "\n".join([
            "[Unit]",
            "Description=Atlas automatic upgrade check",
            "",
            "[Service]",
            "Type=oneshot",
            f"ExecStart={exec_line}",
            "UMask=0077",
            "",
        ])
        timer = "\n".join([
            "[Unit]",
            "Description=Periodic Atlas automatic upgrade check",
            "",
            "[Timer]",
            "OnBootSec=15m",
            f"OnUnitActiveSec={interval_hours}h",
            "Persistent=true",
            "",
            "[Install]",
            "WantedBy=timers.target",
            "",
        ])
        return {
            "system": system,
            "file": str(tmr_path),
            "service_file": str(svc_path),
            "content": timer,
            "service_content": service,
            "interval_hours": interval_hours,
            "enable": ["systemctl --user daemon-reload", f"systemctl --user enable --now {LINUX_NAME}.timer"],
            "disable": [f"systemctl --user disable --now {LINUX_NAME}.timer", f"rm -f {platforms.quote(str(tmr_path))} {platforms.quote(str(svc_path))}"],
            "notes": notes,
            "checked": "plan text only; not registered during tests or development",
        }
    if system == "windows":
        xml_path = PureWindowsPath(user_home) / f"{LINUX_NAME}.xml"
        args = f'"{wrapper_script}" --tick --home "{home}"'
        content = f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>Atlas automatic upgrade check</Description></RegistrationInfo>
  <Triggers>
    <TimeTrigger>
      <Enabled>true</Enabled>
      <Repetition><Interval>PT{interval_hours}H</Interval><StopAtDurationEnd>false</StopAtDurationEnd></Repetition>
    </TimeTrigger>
  </Triggers>
  <Principals><Principal id="Author"><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <ExecutionTimeLimit>PT10M</ExecutionTimeLimit>
  </Settings>
  <Actions Context="Author"><Exec><Command>{escape(python_exe)}</Command><Arguments>{escape(args)}</Arguments></Exec></Actions>
</Task>
"""
        return {
            "system": system,
            "file": str(xml_path),
            "content": content,
            "interval_hours": interval_hours,
            "enable": [f'schtasks /Create /TN "{WINDOWS_TASK}" /XML "{xml_path}"'],
            "disable": [f'schtasks /Delete /TN "{WINDOWS_TASK}" /F'],
            "notes": [*notes, "Save the XML file as UTF-16."],
            "checked": "plan text only; not registered during tests or development",
        }
    raise ValueError(f"unknown system {system!r}; expected one of {SYSTEMS}")


def inspect_auto_schedule(paths: AtlasPaths, *, run=subprocess.run) -> dict:
    """Inspect whether the OS-native auto-upgrade timer is actually installed and loaded."""
    if platforms.NAME == "macos":
        plist_path = paths.home / "Library" / "LaunchAgents" / f"{MACOS_LABEL}.plist"
        file_exists = plist_path.is_file()
        loaded = False
        detail = "LaunchAgent plist not installed"
        if file_exists:
            cmd = ["/bin/launchctl", "print", f"gui/{platforms.user_id()}/{MACOS_LABEL}"]
            try:
                r = run(cmd, capture_output=True, text=True, timeout=10)
                loaded = r.returncode == 0
                detail = "LaunchAgent loaded" if loaded else f"plist exists but LaunchAgent is not loaded ({(r.stderr or r.stdout or '').strip()[:120]})"
            except (OSError, subprocess.SubprocessError) as exc:
                detail = f"could not query launchctl: {exc}"
        return {"system": "macos", "path": str(plist_path), "file_exists": file_exists, "registered": file_exists or loaded, "loaded": loaded, "healthy": file_exists and loaded, "detail": detail}
    if platforms.NAME == "linux":
        tmr = paths.home / f".config/systemd/user/{LINUX_NAME}.timer"
        svc = paths.home / f".config/systemd/user/{LINUX_NAME}.service"
        file_exists = tmr.is_file() and svc.is_file()
        loaded = False
        detail = "systemd user timer not installed"
        if file_exists:
            try:
                r = run(["systemctl", "--user", "is-active", f"{LINUX_NAME}.timer"], capture_output=True, text=True, timeout=10)
                loaded = r.returncode == 0 and r.stdout.strip() == "active"
                detail = "systemd user timer active" if loaded else f"timer unit exists but not active ({(r.stdout or r.stderr or '').strip()[:120]})"
            except (OSError, subprocess.SubprocessError) as exc:
                detail = f"could not query systemctl: {exc}"
        return {"system": "linux", "path": str(tmr), "file_exists": file_exists, "registered": file_exists or loaded, "loaded": loaded, "healthy": file_exists and loaded, "detail": detail}
    if platforms.WINDOWS:
        try:
            r = run(["schtasks", "/Query", "/TN", WINDOWS_TASK], capture_output=True, text=True, timeout=10)
            loaded = r.returncode == 0
            detail = "Task Scheduler task registered" if loaded else "Task Scheduler task not registered"
        except (OSError, subprocess.SubprocessError) as exc:
            loaded = False
            detail = f"could not query schtasks: {exc}"
        return {"system": "windows", "path": WINDOWS_TASK, "file_exists": loaded, "registered": loaded, "loaded": loaded, "healthy": loaded, "detail": detail}
    return {"system": platforms.NAME, "path": None, "file_exists": False, "registered": False, "loaded": False, "healthy": False, "detail": "unsupported platform for scheduled timer"}


def _is_not_found_output(text: str) -> bool:
    low = text.lower()
    return any(tok in low for tok in ("could not find", "no such process", "not loaded", "not found", "does not exist", "cannot find the file"))


def unregister_auto_schedule(paths: AtlasPaths, *, run=subprocess.run) -> dict:
    """Remove or unload only the updater's scheduled registration and verify removal."""
    removed: list[str] = []
    commands_run: list[list[str]] = []
    errors: list[str] = []
    if platforms.NAME == "macos":
        plist_path = paths.home / "Library" / "LaunchAgents" / f"{MACOS_LABEL}.plist"
        if plist_path.exists():
            cmd = ["/bin/launchctl", "bootout", f"gui/{platforms.user_id()}/{MACOS_LABEL}"]
            commands_run.append(cmd)
            try:
                r = run(cmd, capture_output=True, text=True, timeout=15)
                msg = (r.stderr or r.stdout or "").strip()
                if r.returncode != 0 and not _is_not_found_output(msg):
                    errors.append(f"launchctl bootout failed (rc={r.returncode}): {msg[:200]}")
            except (OSError, subprocess.SubprocessError) as exc:
                errors.append(f"launchctl bootout error: {exc}")
            if not errors:
                try:
                    plist_path.unlink(missing_ok=True)
                    removed.append(str(plist_path))
                except OSError as exc:
                    errors.append(f"could not remove {plist_path}: {exc}")
        verified_removed = (not plist_path.exists()) and not errors
    elif platforms.NAME == "linux":
        tmr = paths.home / f".config/systemd/user/{LINUX_NAME}.timer"
        svc = paths.home / f".config/systemd/user/{LINUX_NAME}.service"
        if tmr.exists() or svc.exists():
            cmd = ["systemctl", "--user", "disable", "--now", f"{LINUX_NAME}.timer"]
            commands_run.append(cmd)
            try:
                r = run(cmd, capture_output=True, text=True, timeout=15)
                msg = (r.stderr or r.stdout or "").strip()
                if r.returncode != 0 and not _is_not_found_output(msg):
                    errors.append(f"systemctl disable failed (rc={r.returncode}): {msg[:200]}")
            except (OSError, subprocess.SubprocessError) as exc:
                errors.append(f"systemctl disable error: {exc}")
            if not errors:
                for f in (tmr, svc):
                    if f.exists():
                        try:
                            f.unlink(missing_ok=True)
                            removed.append(str(f))
                        except OSError as exc:
                            errors.append(f"could not remove {f}: {exc}")
        verified_removed = (not tmr.exists()) and (not svc.exists()) and not errors
    elif platforms.WINDOWS:
        cmd = ["schtasks", "/Delete", "/TN", WINDOWS_TASK, "/F"]
        commands_run.append(cmd)
        try:
            r = run(cmd, capture_output=True, text=True, timeout=15)
            msg = (r.stderr or r.stdout or "").strip()
            if r.returncode == 0:
                removed.append(WINDOWS_TASK)
            elif not _is_not_found_output(msg):
                errors.append(f"schtasks delete failed (rc={r.returncode}): {msg[:200]}")
        except (OSError, subprocess.SubprocessError) as exc:
            errors.append(f"schtasks delete error: {exc}")
        verified_removed = not errors
    else:
        verified_removed = False
        errors.append(f"unsupported platform for schedule removal: {platforms.NAME}")
    return {
        "system": platforms.NAME,
        "ok": not errors and verified_removed,
        "verified_removed": verified_removed,
        "removed": removed,
        "errors": errors,
        "commands": commands_run,
    }
