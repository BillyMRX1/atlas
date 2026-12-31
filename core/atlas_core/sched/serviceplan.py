"""What it would take to start the scheduler at login, as text to read: the file, where it belongs, and the commands. This module
writes and runs nothing. No plan needs an administrator, and none starts before you log in."""
from __future__ import annotations

import plistlib
from pathlib import PurePosixPath, PureWindowsPath
from xml.sax.saxutils import escape

from .. import platforms

NAME = "atlas-scheduler"
LIMITED = {"linux": "Agents, checks and your own commands need a working bubblewrap. Without it a schedule can run only the commands that Atlas itself brings.",
           "windows": "Agents, checks and your own commands need a sandbox, which Atlas does not have on Windows yet. A schedule can run only the commands that Atlas itself brings."}
SYSTEMS = ("macos", "linux", "windows", "foreground")


def _systemd(text: str, command: bool = True) -> str:
    """One quoted word. systemd expands % everywhere, and $ in a command."""
    if any(c in text for c in "\n\r\0"):
        raise ValueError("a path with a line break cannot be used in a service file")
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$" if command else "$") + '"'


def _windows_arg(text: str) -> str:
    if '"' in text:
        raise ValueError("a Windows path cannot contain a quotation mark")
    return f'"{text}{chr(92) if text.endswith(chr(92)) else ""}"'


def plan(system: str, program: str, home: str, user_home: str, search_path: str = "", stop: str = "") -> dict:
    """`program` is the installed atlas command, `home` the Atlas home it serves, `search_path` where it finds your tools."""
    args = ["--home", home, "scheduler", "start"]
    notes = ["Atlas did not register anything. Do it yourself with the commands below if you want this.",
             "Only one scheduler runs per home: a second one ends by itself.",
             "Schedules do not wake a sleeping computer. What came due meanwhile follows each schedule's `missed` rule."]
    if system == "foreground":
        return {"system": system, "file": None, "content": None, "enable": [_line(program, args)], "disable": ["Ctrl-C", *([stop] if stop else [])], "notes": notes[1:], "checked": "used in the tests"}
    if system == "macos":
        f = PurePosixPath(user_home) / "Library/LaunchAgents/local.atlas.scheduler.plist"
        content = plistlib.dumps({"Label": "local.atlas.scheduler", "ProgramArguments": [program, *args], "EnvironmentVariables": {"PATH": search_path or "/usr/bin:/bin"}, "RunAtLoad": True,
                                  "KeepAlive": {"SuccessfulExit": False}, "ThrottleInterval": 30, "AbandonProcessGroup": True, "Umask": 0o077, "StandardOutPath": "/dev/null", "StandardErrorPath": "/dev/null"}).decode()
        enable, disable = [f"launchctl bootstrap gui/$(id -u) {platforms.quote(str(f))}"], ["launchctl bootout gui/$(id -u)/local.atlas.scheduler"]
    elif system == "linux":
        f = PurePosixPath(user_home) / f".config/systemd/user/{NAME}.service"
        content = "\n".join(["[Unit]", "Description=Atlas scheduler", "", "[Service]", f"ExecStart={' '.join(_systemd(a) for a in [program, *args])}", *([f"Environment={_systemd('PATH=' + search_path, command=False)}"] if search_path else []),
                             "Restart=on-failure", "RestartSec=30", "# stopping the scheduler does not stop work that is running", "KillMode=process", "UMask=0077", "", "[Install]", "WantedBy=default.target", ""])
        enable, disable = ["systemctl --user daemon-reload", f"systemctl --user enable --now {NAME}.service"], [f"systemctl --user disable --now {NAME}.service"]
        notes.append("It ends when you log out, unless your administrator allows lingering for your account.")
    elif system == "windows":
        f = PureWindowsPath(user_home) / f"{NAME}.xml"
        arguments = " ".join(_windows_arg(a) if a == home else a for a in args)
        content = f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>Atlas scheduler</Description></RegistrationInfo>
  <Triggers><LogonTrigger><Enabled>true</Enabled></LogonTrigger></Triggers>
  <Principals><Principal id="Author"><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <RestartOnFailure><Interval>PT1M</Interval><Count>3</Count></RestartOnFailure>
  </Settings>
  <Actions Context="Author"><Exec><Command>{escape(program)}</Command><Arguments>{escape(arguments)}</Arguments></Exec></Actions>
</Task>
"""
        enable, disable = [f'schtasks /Create /TN "Atlas scheduler" /XML "{f}"', 'schtasks /Run /TN "Atlas scheduler"'], [*([stop] if stop else []), 'schtasks /Delete /TN "Atlas scheduler"']
        notes += ["Save the file as UTF-16."]
    else:
        raise ValueError(f"unknown system '{system}'; one of {', '.join(SYSTEMS)}")
    if system in LIMITED:
        notes.append(LIMITED[system])
    return {"system": system, "file": str(f), "content": content, "enable": enable, "disable": disable, "notes": notes, "checked": "the text only; it was never registered on a real system"}


def _line(program: str, args: list[str]) -> str:
    return " ".join(platforms.quote(a) for a in [program, *args])
