"""Runs the kit at the desktop of this computer when you start it over SSH: one task of the Task Scheduler of the
account itself (LogonType InteractiveToken, RunLevel LeastPrivilege, no trigger, no secret of any kind) starts the
check there; this window shows what it says and takes its exit code. Standard library only, importable everywhere."""
import codecs
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from xml.sax.saxutils import escape

BLOCKED = "BLOCKED  nobody is logged in at the desktop of this computer with this account; log in there and start again"
NAMESPACE = "http://schemas.microsoft.com/windows/2004/02/mit/task"


def task_xml(user_sid, program, arguments, folder) -> str:
    """One task of the Task Scheduler: Microsoft runs it only in an existing interactive session of the account."""
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="{NAMESPACE}">
  <RegistrationInfo><Description>Atlas check</Description></RegistrationInfo>
  <Triggers/>
  <Principals>
    <Principal id="Author"><UserId>{escape(user_sid)}</UserId><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal>
  </Principals>
  <Settings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>false</StartWhenAvailable>
    <Hidden>false</Hidden>
    <ExecutionTimeLimit>PT2H</ExecutionTimeLimit>
  </Settings>
  <Actions Context="Author">
    <Exec><Command>{escape(program)}</Command><Arguments>{escape(arguments)}</Arguments><WorkingDirectory>{escape(folder)}</WorkingDirectory></Exec>
  </Actions>
</Task>
"""


def _sid() -> str:
    """The SID of this account as text, or "" when this is not Windows or it cannot be had."""
    if sys.platform != "win32":
        return ""
    try:
        r = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True, text=True)
        return r.stdout.strip().rsplit(",", 1)[-1].strip('"') if r.returncode == 0 else ""
    except OSError:
        return ""


def _open_for(folder: Path, sid: str, call) -> str:
    """Gives the account itself, and nobody else, its rights on this one folder: since 3.12.4 the folder of mkdtemp belongs to Administrators alone."""
    if not sid:
        return "the account of this connection is not known" if sys.platform == "win32" else ""
    r = call(["icacls", str(folder), "/grant", f"*{sid}:(OI)(CI)F"], capture_output=True, text=True)
    return "" if r.returncode == 0 else (r.stderr or r.stdout or "").strip() or "icacls failed"


def _never_ran(name: str, call) -> bool:
    """Has the task not run yet? 267011 says so; then nobody was logged in, and any other answer says the check ran and ended quietly."""
    try:
        r = call(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                  f"(Get-ScheduledTask -TaskName '{name}' | Get-ScheduledTaskInfo).LastTaskResult"], capture_output=True, text=True)
    except OSError:
        return True
    answer = (r.stdout or "").strip()
    return r.returncode != 0 or not answer.isdigit() or int(answer) == 267011


def outer(kit, arguments, call=subprocess.run, sleep=time.sleep, say=print, clock=time.monotonic) -> int:
    """The half in the SSH session: register the task, start it, show what it says, take its code, leave nothing behind."""
    folder = Path(tempfile.mkdtemp(prefix="atlas-desktop-"))
    name, sid = "Atlas check " + secrets.token_hex(8), _sid()
    ended = False
    try:
        if message := _open_for(folder, sid, call):      # before any file: the inner half must find this folder open
            say("BLOCKED  " + message)
            ended = True
            return 3
        (folder / "task").write_text(name, encoding="utf-8")
        argv = [str(Path(__file__).resolve()), "--inside", str(folder), str(kit), *arguments]
        xml = task_xml(sid, sys.executable, subprocess.list2cmdline(argv), str(Path(kit).resolve()))      # not the folder of this run: Windows deletes no folder that a program works in
        (folder / "task.xml").write_bytes(xml.encode("utf-16"))
        for what, more in (("/Create", ["/XML", str(folder / "task.xml")]), ("/Run", [])):
            r = call(["schtasks", what, "/TN", name, *more], capture_output=True, text=True)
            if r.returncode != 0:
                say("BLOCKED  " + (r.stderr or r.stdout or "").strip())
                ended = True
                return 3
        start, limit = clock(), clock() + 7200
        while not (folder / "started").exists():
            if clock() - start >= 60:
                if _never_ran(name, call):
                    say(BLOCKED)
                    ended = True
                    return 3
                say("FAILED  the check was started at the desktop, but it ended before it could answer")
                ended = True
                return 1
            sleep(1)
        seen, dec = 0, codecs.getincrementaldecoder("utf-8")(errors="replace")
        while True:
            over = (folder / "code").is_file()              # looked at before the text is read: what was printed last is not lost
            if (folder / "output.txt").is_file():
                with open(folder / "output.txt", "rb") as f:
                    f.seek(seen)
                    data = f.read()
                seen += len(data)
                if text := dec.decode(data, final=over):
                    say(text, end="")
                    sys.stdout.flush()
            if over:
                ended = True
                return int((folder / "code").read_text(encoding="utf-8"))
            if clock() >= limit:
                say("FAILED  the check did not end within two hours; it is stopped")
                return 1
            sleep(1)
    finally:
        number = _number(folder)
        if not ended:
            if number:                                      # the check at the desktop and what it started, before the task that started it
                call(["taskkill", "/PID", str(number), "/T", "/F"], capture_output=True, text=True)
            call(["schtasks", "/End", "/TN", name], capture_output=True, text=True)
        call(["schtasks", "/Delete", "/TN", name, "/F"], capture_output=True, text=True)
        for _ in range(10):
            shutil.rmtree(folder, ignore_errors=True)
            if not folder.exists():
                break
            time.sleep(0.5)
        else:
            say("left behind: " + str(folder))
        _wait_for(number)


def _number(folder: Path) -> int:
    """The process number that the inner half wrote down; 0 when it never started."""
    try:
        return int((folder / "started").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0


def _wait_for(number: int) -> None:
    """Up to 15 seconds until the inner half is gone: it still uses the Python that the starter deletes next."""
    if sys.platform != "win32" or not number:
        return
    import ctypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.restype, k.OpenProcess.argtypes = ctypes.c_void_p, (ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32)
    k.WaitForSingleObject.argtypes, k.CloseHandle.argtypes = (ctypes.c_void_p, ctypes.c_uint32), (ctypes.c_void_p,)
    if process := k.OpenProcess(0x00100000, 0, number):     # SYNCHRONIZE: to wait, nothing else
        k.WaitForSingleObject(process, 15000)
        k.CloseHandle(process)


def inner(folder, kit, arguments) -> int:
    """The half the task starts at the desktop: run verify.py here and in its own window, show it in output.txt, leave the code."""
    folder, kit = Path(folder), Path(kit)
    (folder / "started.tmp").write_text(str(os.getpid()), encoding="utf-8")
    (folder / "started.tmp").rename(folder / "started")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")            # the window may not know every letter
    env = {**os.environ, "ATLAS_KIT_STARTED": "task", "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"}
    code = 1
    try:
        with open(folder / "output.txt", "wb") as out:
            p = subprocess.Popen([sys.executable, str(kit / "verify.py"), *arguments], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env)
            for line in p.stdout:
                out.write(line)
                out.flush()
                sys.stdout.write(line.decode("utf-8", "replace"))
                sys.stdout.flush()
            code = p.wait()
    finally:
        _hand_over(folder, code)
    return code


def _hand_over(folder: Path, code: int) -> None:
    """Gives the code to the other half, which then removes the task and the folder. Where it is gone, because the connection broke, this half removes both."""
    (folder / "code.tmp").write_text(str(code), encoding="utf-8")
    (folder / "code.tmp").rename(folder / "code")
    end = time.monotonic() + 60
    while folder.exists() and time.monotonic() < end:
        time.sleep(1)
    try:
        name = (folder / "task").read_text(encoding="utf-8").strip()
    except OSError:
        return
    if name.startswith("Atlas check "):
        subprocess.run(["schtasks", "/Delete", "/TN", name, "/F"], capture_output=True)
        shutil.rmtree(folder, ignore_errors=True)


def main(argv) -> int:
    if len(argv) >= 3 and argv[0] == "--inside":
        return inner(Path(argv[1]), Path(argv[2]), argv[3:])
    print("usage: at_desktop.py --inside FOLDER KIT ARGUMENTS...", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
