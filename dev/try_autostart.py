#!/usr/bin/env python3
"""Does for real what `atlas scheduler plan` only prints: on a throw-away machine it registers the scheduler at
login, sees that it runs, stops it, removes it, and sees that nothing is left. It refuses to run anywhere else,
so that nobody can start it by mistake on a computer of their own.

usage: try_autostart.py --atlas PROGRAM --home NEW_FOLDER
It starts only when the environment has GITHUB_ACTIONS=true and ATLAS_AUTOSTART=1, else exit code 2.
Exit: 0 every step was ok, 1 a step failed, 2 the machine did not ask for this.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path, PurePosixPath

WAIT = 60.0        # seconds to wait for a change to show
POLL = 0.5         # seconds between two questions


def call(argv_or_text, **kw) -> subprocess.CompletedProcess:
    """The one place that starts anything, so that the tests can replace it. A list goes as it is; a text is made
    for a person's shell: ["/bin/sh", "-c", text] on Linux and macOS, the text itself is a command line on Windows."""
    kw.setdefault("timeout", 60)
    kw.setdefault("capture_output", True)
    kw.setdefault("text", True)
    if isinstance(argv_or_text, str) and sys.platform != "win32":
        argv_or_text = ["/bin/sh", "-c", argv_or_text]
    return subprocess.run(argv_or_text, **kw)


def _result(argv, **kw) -> subprocess.CompletedProcess:
    """call() with the error of a missing program or a slow one turned into a failed result."""
    try:
        return call(argv, **kw)
    except (OSError, subprocess.SubprocessError) as e:
        return subprocess.CompletedProcess(argv, 127, "", str(e))


def _say(good: bool, text: str) -> None:
    print(("ok  " if good else "FAILED  ") + text)


def _until(ask, want: bool) -> bool:
    until = time.monotonic() + WAIT
    while True:
        if ask() == want:
            return True
        if time.monotonic() >= until:
            return False
        time.sleep(POLL)


def _plan(program: str, home: str, env: dict) -> dict | None:
    """Step 1: prepare the home, then ask the plan the program itself would print."""
    r = _result([program, "setup", "--yes"], env={**env, "ATLAS_HOME": home})
    if r.returncode != 0:
        _say(False, f"1. setup: exit {r.returncode}: {(r.stdout + r.stderr)[-1500:]}")
        return None
    r = _result([program, "--home", home, "--json", "scheduler", "plan"], env=env)
    if r.returncode != 0:
        _say(False, f"1. scheduler plan: exit {r.returncode}: {(r.stdout + r.stderr)[-1500:]}")
        return None
    try:
        plan = json.loads(r.stdout)
    except ValueError as e:
        _say(False, f"1. scheduler plan: {e}")
        return None
    _say(True, "1. setup and plan")
    return plan


def _write(plan: dict) -> bool:
    """Step 2: the file must be new; then it is written where the plan says, in the encoding the system wants."""
    f = Path(plan["file"])
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        with open(f, "x", encoding="utf-16" if plan["system"] == "windows" else "utf-8", newline="\n") as new:      # "x": looking first and writing then would leave a gap
            new.write(plan["content"])
    except FileExistsError:
        _say(False, f"2. the file already exists, so nothing is touched: {f}")
        return False
    except OSError as e:
        _say(False, f"2. cannot write {f}: {e}")
        return False
    _say(True, f"2. wrote {f}")
    return True


def _commands(label: str, commands: list, removal: bool = False) -> bool:
    """Step 3 and the first half of step 6: the commands of the plan, made for a person's shell."""
    bad = []
    for command in commands:
        if removal and "schtasks /Delete" in command:
            command += " /F"                                    # without it Windows asks the person, and here is none
        r = _result(command)
        if r.returncode != 0:
            bad.append(f"{command} (exit {r.returncode}): {(r.stdout + r.stderr).strip()[-300:]}")
    _say(not bad, label if not bad else label + ": " + "; ".join(bad))
    return not bad


def _status(program: str, home: str, env: dict):
    """Does `scheduler status --json` say that the daemon runs? (daemon.running in cli_schedule.py.)"""
    def running():
        r = _result([program, "--home", home, "--json", "scheduler", "status"], env=env)
        try:
            return bool(json.loads(r.stdout)["daemon"]["running"]) if r.returncode == 0 else None
        except (ValueError, KeyError, TypeError):
            return None
    return running


def _registered(plan: dict) -> bool:
    """Step 5: does the system itself know the task? Step 6 waits for this answer to become False."""
    f = plan["file"]
    if plan["system"] == "linux":
        r = _result(f"systemctl --user is-enabled {PurePosixPath(f).name}")
        return r.returncode == 0 and r.stdout.strip() == "enabled"
    if plan["system"] == "windows":
        return _result('schtasks /Query /TN "Atlas scheduler"').returncode == 0
    return _result(f"launchctl print gui/{os.getuid()}/{PurePosixPath(f).stem}").returncode == 0


def _removal(program: str, home: str, env: dict, plan: dict) -> bool:
    """Steps 6 and 7: turn it off, wait until nothing runs and the system has forgotten it, delete the file."""
    ok = _commands("6. disabled the task", plan["disable"], removal=True)
    stopped = _until(_status(program, home, env), False)
    _say(stopped, "6. the scheduler does not run any more" if stopped else "6. the scheduler still runs after 60 seconds")
    gone = _until(lambda: _registered(plan), False)
    _say(gone, "6. the system does not know it any more" if gone else "6. the system still knows it after 60 seconds")
    f = Path(plan["file"])
    try:
        f.unlink()
    except OSError as e:
        _say(False, f"7. cannot delete {f}: {e}")
        return False
    _say(True, f"7. deleted {f}")
    return ok and stopped and gone


def run(program: str, home: str, env: dict | None = None) -> int:
    """The steps of the contract. The removal runs even when a step failed, so that nothing is left behind."""
    env = dict(os.environ if env is None else env)
    home = str(home)
    plan, wrote, ok = None, False, True
    try:
        plan = _plan(program, home, env)
        if plan is not None:
            ok = wrote = _write(plan)
        if plan is not None and wrote:
            ok = _commands("3. enabled the task", plan["enable"])
            if ok:
                ok = _until(_status(program, home, env), True)
                _say(ok, "4. the scheduler runs" if ok else "4. the scheduler did not run within 60 seconds")
            if ok:
                ok = _registered(plan)
                _say(ok, "5. the system knows it" if ok else "5. the system does not know it")
    finally:
        if plan is not None and wrote:
            ok = _removal(program, home, env, plan) and ok
    return 0 if ok and plan is not None else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Tries `atlas scheduler plan` for real; only on a throw-away machine.")
    ap.add_argument("--atlas", required=True, metavar="PROGRAM", help="the atlas program to try")
    ap.add_argument("--home", required=True, metavar="NEW_FOLDER", help="a new folder that may be thrown away")
    a = ap.parse_args(argv)
    if os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("ATLAS_AUTOSTART") != "1":
        print("This tries the real thing; it runs only on a throw-away machine of GitHub, with GITHUB_ACTIONS=true and ATLAS_AUTOSTART=1.")
        return 2
    return run(a.atlas, a.home)


if __name__ == "__main__":
    sys.exit(main())
