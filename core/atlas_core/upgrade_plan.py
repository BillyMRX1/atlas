"""Native OS scheduling plans and standalone recovery wrapper for Atlas auto-upgrades.

Mirrors ``sched.serviceplan``: produces OS-native LaunchAgent / systemd user timer /
Task Scheduler definitions without administrator rights, and writes a stdlib-only
recovery wrapper outside the active release's ``.venv`` so a broken candidate that
cannot even start Python/atlas_core can still be rolled back automatically.
"""
from __future__ import annotations

import os
import plistlib
import subprocess
from pathlib import Path, PurePosixPath, PureWindowsPath
from xml.sax.saxutils import escape

from . import platforms
from .paths import AtlasPaths

MACOS_LABEL = "local.atlas.upgrade"
LINUX_NAME = "atlas-upgrade"
WINDOWS_TASK = "Atlas upgrade"
SYSTEMS = ("macos", "linux", "windows")

# Standalone stdlib-only recovery helper. Never imports atlas_core or the release's .venv.
RECOVERY_SCRIPT = r'''#!/usr/bin/env python3
"""Standalone Atlas upgrade recovery & bootstrap runner (stdlib only).

Checks paths.runtime/upgrade/transaction.json before invoking the active Atlas binary.
If an activation was interrupted or the active Atlas binary fails to respond to
`--json version`, flips `current` back to `previous_id` and records the failed release
so the broken version is not retried automatically.
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

WINDOWS_MODE = __WINDOWS_MODE__
RUNTIME = Path(__file__).resolve().parents[1]
UPGRADE_DIR = RUNTIME / "upgrade"
TX_FILE = UPGRADE_DIR / "transaction.json"
FAILED_FILE = UPGRADE_DIR / "failed-releases.json"
CURRENT = RUNTIME / "current"


def _write_json(path: Path, data) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _flip_link(target_id: str) -> None:
    versions = RUNTIME / "versions"
    target = versions / target_id
    if not target.is_dir():
        raise RuntimeError(f"rollback target missing: {target_id}")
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


def _record_failed(release_id: str, reason: str) -> None:
    data = _read_json(FAILED_FILE, {})
    if not isinstance(data, dict):
        data = {}
    data[release_id] = {"reason": reason, "recorded_at": int(time.time()), "by": "recover.py"}
    _write_json(FAILED_FILE, data)


def _active_healthy() -> bool:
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
    tx = _read_json(TX_FILE)
    if isinstance(tx, dict) and tx.get("state") in ("activating", "verifying"):
        prev_id = tx.get("previous_id")
        cand_id = tx.get("candidate_id")
        if prev_id and not _active_healthy():
            _flip_link(prev_id)
            if cand_id:
                _record_failed(cand_id, "external recovery: interrupted activation or unbootable release")
            tx["state"] = "recovered_externally"
            tx["recovered_at"] = int(time.time())
            _write_json(TX_FILE, tx)
            return {"recovered": True, "restored": prev_id, "failed": cand_id}
    elif not _active_healthy():
        history = _read_json(RUNTIME / "history.json", [])
        if isinstance(history, list) and len(history) >= 2:
            cur_id = Path(os.readlink(CURRENT)).name if os.path.islink(CURRENT) else None
            for entry in reversed(history):
                if isinstance(entry, dict) and entry.get("id") and entry["id"] != cur_id:
                    prev_id = entry["id"]
                    if (RUNTIME / "versions" / prev_id).is_dir():
                        _flip_link(prev_id)
                        if cur_id:
                            _record_failed(cur_id, "external recovery: active binary failed health probe")
                        return {"recovered": True, "restored": prev_id, "failed": cur_id}
    return {"recovered": False}


def main() -> int:
    result = recover_if_needed()
    if "--tick" in sys.argv:
        if result.get("recovered"):
            print(json.dumps(result))
            return 1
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


def write_recovery_wrapper(paths: AtlasPaths) -> Path:
    """Install the standalone stdlib-only recovery helper into ``paths.runtime/upgrade/recover.py``."""
    target = recovery_wrapper_path(paths)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    script = RECOVERY_SCRIPT.replace("__WINDOWS_MODE__", repr(bool(platforms.WINDOWS)))
    tmp.write_text(script, encoding="utf-8", newline="\n")
    if not platforms.WINDOWS:
        os.chmod(tmp, 0o700)
    platforms.replace(tmp, target)
    return target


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
        "The timer calls the standalone stdlib-only recover.py wrapper first, so a broken release can be rolled back even if Atlas fails to start.",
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
            f"OnBootSec=15m",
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


def unregister_auto_schedule(paths: AtlasPaths, *, run=subprocess.run) -> dict:
    """Remove or unload only the updater's scheduled registration without touching Atlas or user data."""
    removed: list[str] = []
    commands_run: list[list[str]] = []
    if platforms.NAME == "macos":
        plist_path = paths.home / "Library" / "LaunchAgents" / f"{MACOS_LABEL}.plist"
        if plist_path.exists():
            cmd = ["/bin/launchctl", "bootout", f"gui/{platforms.user_id()}/{MACOS_LABEL}"]
            commands_run.append(cmd)
            try:
                run(cmd, capture_output=True, text=True, timeout=15)
            except (OSError, subprocess.SubprocessError):
                pass
            plist_path.unlink(missing_ok=True)
            removed.append(str(plist_path))
    elif platforms.NAME == "linux":
        tmr = paths.home / f".config/systemd/user/{LINUX_NAME}.timer"
        svc = paths.home / f".config/systemd/user/{LINUX_NAME}.service"
        if tmr.exists() or svc.exists():
            cmd = ["systemctl", "--user", "disable", "--now", f"{LINUX_NAME}.timer"]
            commands_run.append(cmd)
            try:
                run(cmd, capture_output=True, text=True, timeout=15)
            except (OSError, subprocess.SubprocessError):
                pass
            for f in (tmr, svc):
                if f.exists():
                    f.unlink(missing_ok=True)
                    removed.append(str(f))
    elif platforms.WINDOWS:
        cmd = ["schtasks", "/Delete", "/TN", WINDOWS_TASK, "/F"]
        commands_run.append(cmd)
        try:
            r = run(cmd, capture_output=True, text=True, timeout=15)
            if r.returncode == 0:
                removed.append(WINDOWS_TASK)
        except (OSError, subprocess.SubprocessError):
            pass
    return {"system": platforms.NAME, "removed": removed, "commands": commands_run}
