"""The per-user background service (LaunchAgent) that keeps the scheduler running. Experimental: nothing here
is called by the command line yet (docs/scheduling.md, "Status").

It may only point at the active, verified release, never at a checkout: a service that starts code from a folder
somebody is editing would run unreviewed changes unattended."""
from __future__ import annotations

import os
import plistlib
import subprocess
from pathlib import Path

from .. import changes, release, worker_policy
from ..changes import Op
from ..fsutil import digest_path
from ..paths import AtlasPaths

LABEL = "local.atlas.scheduler"


class ServiceError(ValueError):
    """The service must not be installed this way."""
    code = "service"


def plist_file(paths: AtlasPaths) -> Path:
    return paths.home / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def blockers(paths: AtlasPaths) -> list[str]:
    """Why this copy of Atlas must not become the background service."""
    out = []
    current = release.active(paths)
    if paths.launch_root == paths.source or not current:
        out.append(f"this is not the active installed release; install and activate one first: {paths.command('runtime install')}, {paths.command('runtime activate <id>')}")
    elif not (check := release.verify(paths, current))["ok"]:
        out.append(f"the active release {current} is damaged: {check}"[:300])
    if not (paths.root / "atlas-home.json").is_file():
        out.append(f"{paths.root} is not an Atlas home")
    return out


def plist(paths: AtlasPaths, search_path: str) -> dict:
    """`search_path` is the owner's PATH at install time: launchd itself offers only system folders, where no harness is found."""
    root = paths.runtime / "current"
    env = {"PATH": search_path, "ATLAS_HOME": str(paths.root), "ATLAS_SERVICE": "1", "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": str(root / "core")}
    return {"Label": LABEL, "ProgramArguments": [str(root / ".venv" / "bin" / "python"), "-P", "-m", "atlas_core.sched.daemon"], "EnvironmentVariables": env,
            "WorkingDirectory": str(paths.root), "RunAtLoad": True, "KeepAlive": True, "ThrottleInterval": 30, "ProcessType": "Standard",
            "AbandonProcessGroup": True,              # stopping the service must not stop running work
            "Umask": 0o077, "StandardOutPath": "/dev/null", "StandardErrorPath": str(paths.scheduler / "daemon.err")}


def stage_install(paths: AtlasPaths, search_path: str | None = None) -> dict:
    """Prepare the change; the owner must approve it, and `load` starts the service afterwards."""
    worker_policy.check_not_worker()
    if why := blockers(paths):
        raise ServiceError("; ".join(why))
    dirs = [d for d in (search_path or os.environ.get("PATH", "")).split(":") if d.startswith("/")]
    f = plist_file(paths)
    data = plistlib.dumps(plist(paths, ":".join(dict.fromkeys(dirs))), sort_keys=True)
    if not f.parent.is_dir():
        raise ServiceError(f"{f.parent} does not exist")
    return changes.stage(paths, "scheduler.install", "Run the Atlas scheduler in the background after login",
                         [Op("write", str(f), base=digest_path(f), data=data, mode=0o600, note=f"LaunchAgent; removed by {paths.command('scheduler uninstall')}")],
                         approval_reasons=["approved schedules start by themselves whenever you are logged in"], extra_roots=[f.parent], risk="high")


def stage_uninstall(paths: AtlasPaths) -> dict:
    """Prepare removing the file; `unload` first stops the service. Schedules and history stay."""
    worker_policy.check_not_worker()
    f = plist_file(paths)
    if not f.exists():
        raise ServiceError("the background service is not installed")
    return changes.stage(paths, "scheduler.uninstall", "Stop running the Atlas scheduler in the background",
                         [Op("delete", str(f), base=digest_path(f))], extra_roots=[f.parent])


def _launchctl(args: list[str], run) -> bool:
    r = run(["/bin/launchctl", *args], capture_output=True, text=True, timeout=30)
    return r.returncode == 0


def load(paths: AtlasPaths, *, run=subprocess.run) -> bool:
    return _launchctl(["bootstrap", f"gui/{os.getuid()}", str(plist_file(paths))], run)


def unload(*, run=subprocess.run) -> bool:
    return _launchctl(["bootout", f"gui/{os.getuid()}/{LABEL}"], run)
