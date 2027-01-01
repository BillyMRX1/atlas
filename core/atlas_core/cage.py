"""The Windows launcher: confine one command in an AppContainer with rights on checked folders only, put it in a job, start it suspended, wait for it, and end everything with it. It has not passed on a real Windows computer yet, so it starts nothing until it has."""
import ctypes
import json
import os
import re
import shutil
import subprocess
import sys
import time
from contextlib import contextmanager
from ctypes import POINTER, byref, c_byte, c_int, c_int64, c_size_t, c_uint16, c_uint32, c_uint64, c_void_p, c_wchar_p
from types import SimpleNamespace

USAGE = "usage: cage.py SPEC.json -- CMD ARG..."
KEYS = ("mark", "area", "cwd", "read", "write", "model_port", "memory_mb", "processes", "data", "parent", "cpu_s", "inside_port")
MARK = re.compile(r"[A-Za-z0-9.]{8,64}")
SWEPT = re.compile(r"atlas\.(run|verify)\.[0-9a-f]{32}")


class StartupInfoEx(ctypes.Structure):
    """STARTUPINFOW (104 bytes) with lpAttributeList: the AppContainer sid and its capabilities ride in the attribute list."""
    _fields_ = [("cb", c_uint32),
                ("lpReserved", c_wchar_p), ("lpDesktop", c_wchar_p), ("lpTitle", c_wchar_p),
                ("dwX", c_uint32), ("dwY", c_uint32), ("dwXSize", c_uint32), ("dwYSize", c_uint32),
                ("dwXCountChars", c_uint32), ("dwYCountChars", c_uint32),
                ("dwFillAttribute", c_uint32), ("dwFlags", c_uint32),
                ("wShowWindow", c_uint16), ("cbReserved2", c_uint16),
                ("lpReserved2", c_void_p),
                ("stdInput", c_void_p), ("stdOutput", c_void_p), ("stdError", c_void_p),
                ("lpAttributeList", c_void_p)]


class ProcessInformation(ctypes.Structure):
    _fields_ = [("hProcess", c_void_p), ("hThread", c_void_p), ("dwProcessId", c_uint32), ("dwFlags", c_uint32)]


class SecurityCapabilities(ctypes.Structure):
    _fields_ = [("AppContainerSid", c_void_p), ("Capabilities", c_void_p), ("CapabilityCount", c_uint32), ("Reserved", c_uint32)]


class SecurityAttributes(ctypes.Structure):
    _fields_ = [("nLength", c_uint32), ("lpSecurityDescriptor", c_void_p), ("bInheritHandle", c_int)]


class USEROBJECTFLAGS(ctypes.Structure):
    """USEROBJECTFLAGS: the flags of a window station or desktop. WSF_VISIBLE (1) marks the station of a real desktop session of a person."""
    _fields_ = [("dwFlags", c_uint32), ("fInherit", c_int)]


class JobLimits(ctypes.Structure):
    """JOBOBJECT_EXTENDED_LIMIT_INFORMATION: basic limits, IO_COUNTERS inside, then the memory ceilings."""
    _fields_ = [("PerProcessUserTimeLimit", c_int64), ("PerJobUserTimeLimit", c_int64),
                ("LimitFlags", c_uint32),
                ("MinimumWorkingSetSize", c_size_t), ("MaximumWorkingSetSize", c_size_t),
                ("ActiveProcessLimit", c_uint32),
                ("Affinity", c_size_t), ("PriorityClass", c_uint32), ("SchedulingClass", c_uint32),
                ("ReadOperationCount", c_uint64), ("WriteOperationCount", c_uint64),
                ("OtherOperationCount", c_uint64), ("ReadTransferCount", c_uint64),
                ("WriteTransferCount", c_uint64), ("OtherTransferCount", c_uint64),
                ("ProcessMemoryLimit", c_uint64), ("JobMemoryLimit", c_uint64),
                ("PeakProcessMemoryUsed", c_uint64), ("PeakJobMemoryUsed", c_uint64)]


class JobAccounting(ctypes.Structure):
    _fields_ = [("TotalUserTime", c_int64), ("TotalKernelTime", c_int64),
                ("ThisPeriodTotalUserTime", c_int64), ("ThisPeriodTotalKernelTime", c_int64),
                ("TotalPageFaultCount", c_uint32), ("TotalProcesses", c_uint32),
                ("ActiveProcesses", c_uint32), ("TotalTerminatedProcesses", c_uint32)]


class JobUI(ctypes.Structure):
    _fields_ = [("UIRestrictionsClass", c_uint32)]


class Refused(Exception):
    """Why the command may not be started."""


class NotStarted(Exception):
    """The program did not start. Its text goes after "cage: cannot start " and gives exit code 127."""


def run(spec, cmd):
    """Confine and start CMD and return its exit code. The order: job, container, model port, rights, suspended start, the wait, the end."""
    if shutil.which(cmd[0]) is None:
        raise NotStarted(cmd[0] + " is not a program that exists")
    if not os.environ.get("LOCALAPPDATA"):
        raise Refused("LOCALAPPDATA is not set; Windows needs it to start a program in a container (error 203)")
    api = _api()
    k = api.kernel32
    ph = None
    parent = int(os.environ.pop("ATLAS_WATCHER_PID", "0")) or spec["parent"]       # who starts the run watches it; the description may be older
    if parent is not None:
        ph = k.OpenProcess(0x00100000, False, parent)               # SYNCHRONIZE only
        if not ph:
            raise Refused("the process that watches this run is gone")
    _sweep(api)
    try:
        with job(spec) as job_handle, container(spec["mark"]) as (sid, sid_text), _port(spec, cmd, sid_text) as cmd, granted(sid_text, spec), desktop(sid_text) as seat:
            me = k.GetCurrentProcess()
            dup = []
            buf = None
            pi = ProcessInformation()
            try:
                for which in (-10, -11, -12):
                    d = c_void_p()
                    if not k.DuplicateHandle(me, k.GetStdHandle(which), me, byref(d), 0, True, 2):       # 2: with the same rights, else with none
                        raise Refused("cannot copy a standard handle (winerror " + str(ctypes.get_last_error()) + ")")
                    dup.append(d)
                listed = (c_void_p * 3)(*dup)
                size = c_size_t()
                k.InitializeProcThreadAttributeList(None, 2, 0, byref(size))   # the first call always fails and gives the size
                if not size.value:
                    raise Refused("cannot size the attribute list (winerror " + str(ctypes.get_last_error()) + ")")
                buf = (c_byte * size.value)()
                if not k.InitializeProcThreadAttributeList(buf, 2, 0, byref(size)):
                    raise Refused("cannot make the attribute list (winerror " + str(ctypes.get_last_error()) + ")")
                caps = SecurityCapabilities(sid, None, 0, 0)
                if not k.UpdateProcThreadAttribute(buf, 0, 0x20009, byref(caps), ctypes.sizeof(caps), None, None):
                    raise Refused("cannot give the container to the start (winerror " + str(ctypes.get_last_error()) + ")")
                if not k.UpdateProcThreadAttribute(buf, 0, 0x20002, listed, ctypes.sizeof(listed), None, None):
                    raise Refused("cannot give the handle list to the start (winerror " + str(ctypes.get_last_error()) + ")")
                si = StartupInfoEx()
                si.cb = ctypes.sizeof(si)
                si.dwFlags = 0x100                       # STARTF_USESTDHANDLES
                si.stdInput, si.stdOutput, si.stdError = dup
                si.lpAttributeList = ctypes.addressof(buf)
                si.lpDesktop = seat
                if not k.CreateProcessW(None, ctypes.create_unicode_buffer(subprocess.list2cmdline(cmd)), None, None, True,
                                        0x80000 | 0x4 | 0x08000000, None, spec["cwd"], byref(si), byref(pi)):
                    raise Refused("cannot start " + cmd[0] + " (winerror " + str(ctypes.get_last_error()) + ")")
            finally:
                for d in dup:
                    k.CloseHandle(d)
                if buf is not None:
                    k.DeleteProcThreadAttributeList(buf)
            try:
                if not k.AssignProcessToJobObject(job_handle, pi.hProcess):
                    err = ctypes.get_last_error()
                    k.TerminateProcess(pi.hProcess, 1)
                    raise Refused("cannot put the program in the job (winerror " + str(err) + ")")
                if k.ResumeThread(pi.hThread) == 0xFFFFFFFF:
                    err = ctypes.get_last_error()
                    k.TerminateProcess(pi.hProcess, 1)
                    raise Refused("cannot resume the program (winerror " + str(err) + ")")
                waits = (c_void_p * 2)(pi.hProcess, ph) if ph else (c_void_p * 1)(pi.hProcess)
                code = 0
                while True:
                    w = k.WaitForMultipleObjects(2 if ph else 1, waits, False, 200)
                    if w == 0:
                        got = c_uint32()
                        if not k.GetExitCodeProcess(pi.hProcess, byref(got)):
                            raise Refused("cannot read the exit code (winerror " + str(ctypes.get_last_error()) + ")")
                        code = got.value
                        break
                    if w == 1:
                        k.TerminateJobObject(job_handle, 1)
                        code = 1
                        break
                    if w != 0x102:
                        raise Refused("cannot wait for the program (winerror " + str(ctypes.get_last_error()) + ")")
            finally:
                k.CloseHandle(pi.hThread)
                k.CloseHandle(pi.hProcess)
            k.TerminateJobObject(job_handle, 1)
            acct = JobAccounting()
            got = c_uint32()
            end = time.monotonic() + 10
            while True:
                if not k.QueryInformationJobObject(job_handle, 1, byref(acct), ctypes.sizeof(acct), byref(got)):
                    raise Refused("the processes of the run did not end")
                if not acct.ActiveProcesses:
                    break
                if time.monotonic() >= end:
                    raise Refused("the processes of the run did not end")
                time.sleep(0.05)
            return code
    finally:
        if ph:
            k.CloseHandle(ph)


def _int(value, name, low, high=None):
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(name + " must be an int")
    if value < low or (high is not None and value > high):
        raise ValueError(name + " is outside " + str(low) + ".." + (str(high) if high is not None else "above"))


def _folder(area, text, name):
    if not isinstance(text, str):
        raise ValueError(name + " must hold paths of text")
    if not os.path.exists(text):
        raise ValueError(name + ": " + text + " does not exist")
    real = os.path.realpath(text)
    if real != os.path.normpath(text):
        raise ValueError(name + ": " + text + " goes through a link")
    if real == area or os.path.commonpath([area, real]) != area:
        raise ValueError(name + ": " + text + " is not strictly below the area")
    return real


def checked(spec):
    """The description as the launcher may take it, or ValueError saying why not."""
    if not isinstance(spec, dict) or set(spec) != set(KEYS):
        raise ValueError("the description must have exactly the keys: " + ", ".join(KEYS))
    mark = spec["mark"]
    if not isinstance(mark, str) or not MARK.fullmatch(mark):
        raise ValueError("mark must match [A-Za-z0-9.]{8,64}")
    area = spec["area"]
    if not isinstance(area, str) or not os.path.isabs(area):
        raise ValueError("area must be an absolute path")
    real_area = os.path.realpath(area)

    def below(name):
        items = spec[name]
        if not isinstance(items, list):
            raise ValueError(name + " must be a list of text")
        return [_folder(real_area, p, name) for p in items]

    write = below("write")
    read = below("read")
    items = spec["data"]
    if not isinstance(items, list):
        raise ValueError("data must be a list of text")
    allowed = {os.path.realpath(p) for p in read + write}
    for p in items:
        if not isinstance(p, str) or os.path.realpath(p) not in allowed:
            raise ValueError("data must name folders of read or write")
    cwd = spec["cwd"]
    if not isinstance(cwd, str):
        raise ValueError("cwd must be text")
    real_cwd = os.path.realpath(cwd)
    if not any(w == real_cwd or os.path.commonpath([w, real_cwd]) == w for w in read + write):
        raise ValueError("cwd must be at or below one of read or write")
    if spec["model_port"] is not None:
        _int(spec["model_port"], "model_port", 1, 65535)
    inside = spec["inside_port"]
    if inside is not None:
        _int(inside, "inside_port", 1, 65535)
    if (inside is None) != (spec["model_port"] is None):
        raise ValueError("inside_port must be None exactly when model_port is")
    elif inside is not None and inside == spec["model_port"]:
        raise ValueError("inside_port must differ from model_port")
    _int(spec["memory_mb"], "memory_mb", 1)
    _int(spec["processes"], "processes", 1)
    if spec["parent"] is not None:
        _int(spec["parent"], "parent", 1)
    if spec["cpu_s"] is not None:
        _int(spec["cpu_s"], "cpu_s", 1)
    return dict(spec)


_API = None


def _api():
    """kernel32, userenv and advapi32 with the shape of every call, made once. WinDLL only ever lives in here."""
    global _API
    if _API is None:
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        u = ctypes.WinDLL("userenv", use_last_error=True)
        a = ctypes.WinDLL("advapi32", use_last_error=True)

        def shape(dll, name, args, ret):
            fn = getattr(dll, name)
            fn.argtypes, fn.restype = args, ret

        shape(u, "CreateAppContainerProfile", [c_wchar_p, c_wchar_p, c_wchar_p, c_void_p, c_uint32, POINTER(c_void_p)], c_int)
        shape(u, "DeleteAppContainerProfile", [c_wchar_p], c_int)
        shape(u, "DeriveAppContainerSidFromAppContainerName", [c_wchar_p, POINTER(c_void_p)], c_int)
        shape(a, "ConvertSidToStringSidW", [c_void_p, POINTER(c_void_p)], c_int)
        shape(a, "ConvertStringSecurityDescriptorToSecurityDescriptorW", [c_wchar_p, c_uint32, POINTER(c_void_p), POINTER(c_uint32)], c_int)
        shape(a, "ConvertSecurityDescriptorToStringSecurityDescriptorW", [c_void_p, c_uint32, c_uint32, POINTER(c_void_p), POINTER(c_uint32)], c_int)
        shape(a, "FreeSid", [c_void_p], c_void_p)
        shape(a, "OpenProcessToken", [c_void_p, c_uint32, POINTER(c_void_p)], c_int)
        shape(a, "GetTokenInformation", [c_void_p, c_uint32, c_void_p, c_uint32, POINTER(c_uint32)], c_int)
        shape(k, "LocalFree", [c_void_p], c_void_p)
        shape(k, "CreateJobObjectW", [c_void_p, c_wchar_p], c_void_p)
        shape(k, "OpenJobObjectW", [c_uint32, c_int, c_wchar_p], c_void_p)
        shape(k, "SetInformationJobObject", [c_void_p, c_uint32, c_void_p, c_uint32], c_int)
        shape(k, "AssignProcessToJobObject", [c_void_p, c_void_p], c_int)
        shape(k, "ResumeThread", [c_void_p], c_uint32)
        shape(k, "TerminateProcess", [c_void_p, c_uint32], c_int)
        shape(k, "TerminateJobObject", [c_void_p, c_uint32], c_int)
        shape(k, "WaitForSingleObject", [c_void_p, c_uint32], c_uint32)
        shape(k, "CreateMutexW", [c_void_p, c_int, c_wchar_p], c_void_p)
        shape(k, "ReleaseMutex", [c_void_p], c_int)
        shape(k, "OpenProcess", [c_uint32, c_int, c_uint32], c_void_p)
        shape(k, "WaitForMultipleObjects", [c_uint32, c_void_p, c_int, c_uint32], c_uint32)
        shape(k, "GetExitCodeProcess", [c_void_p, POINTER(c_uint32)], c_int)
        shape(k, "QueryInformationJobObject", [c_void_p, c_uint32, c_void_p, c_uint32, POINTER(c_uint32)], c_int)
        shape(k, "DuplicateHandle", [c_void_p, c_void_p, c_void_p, POINTER(c_void_p), c_uint32, c_int, c_uint32], c_int)
        shape(k, "GetCurrentProcess", [], c_void_p)
        shape(k, "GetStdHandle", [c_uint32], c_void_p)
        shape(k, "CloseHandle", [c_void_p], c_int)
        shape(k, "InitializeProcThreadAttributeList", [c_void_p, c_uint32, c_uint32, POINTER(c_size_t)], c_int)
        shape(k, "UpdateProcThreadAttribute", [c_void_p, c_uint32, c_void_p, c_void_p, c_size_t, c_void_p, c_void_p], c_int)
        shape(k, "DeleteProcThreadAttributeList", [c_void_p], None)
        shape(k, "CreateProcessW", [c_wchar_p, c_wchar_p, c_void_p, c_void_p, c_int, c_uint32, c_void_p, c_wchar_p, POINTER(StartupInfoEx), POINTER(ProcessInformation)], c_int)
        shape(k, "CreateNamedPipeW", [c_wchar_p, c_uint32, c_uint32, c_uint32, c_uint32, c_uint32, c_uint32, POINTER(SecurityAttributes)], c_void_p)
        _API = SimpleNamespace(kernel32=k, userenv=u, advapi32=a)
    return _API


_USER = None


def _user():
    """user32 with the shape of every call, made once. It lives only here and desktop() loads it, never _api(): the session of a person must not be touched by loading it."""
    global _USER
    if _USER is None:
        u = ctypes.WinDLL("user32", use_last_error=True)

        def shape(name, args, ret):
            fn = getattr(u, name)
            fn.argtypes, fn.restype = args, ret

        shape("GetProcessWindowStation", [], c_void_p)
        shape("GetUserObjectInformationW", [c_void_p, c_uint32, c_void_p, c_uint32, POINTER(c_uint32)], c_int)
        shape("CreateDesktopW", [c_wchar_p, c_void_p, c_void_p, c_uint32, c_uint32, POINTER(SecurityAttributes)], c_void_p)
        shape("CloseDesktop", [c_void_p], c_int)
        shape("GetUserObjectSecurity", [c_void_p, POINTER(c_uint32), c_void_p, c_uint32, POINTER(c_uint32)], c_int)
        shape("SetUserObjectSecurity", [c_void_p, POINTER(c_uint32), c_void_p], c_int)
        _USER = u
    return _USER


@contextmanager
def container(name):
    """An AppContainer profile for the life of the with-block: (sid pointer, sid text). At the end the profile and the sid always go."""
    api = _api()
    sid = c_void_p()
    hr = api.userenv.CreateAppContainerProfile(name, name, "Atlas worker", None, 0, byref(sid))
    if hr != 0:
        raise Refused("cannot make the container profile (HRESULT " + str(hr) + ")")
    text = c_void_p()
    try:
        if not api.advapi32.ConvertSidToStringSidW(sid, byref(text)):
            raise Refused("cannot turn the sid into text (winerror " + str(ctypes.get_last_error()) + ")")
        try:
            yield sid, ctypes.wstring_at(text)
        finally:
            api.kernel32.LocalFree(text)
    finally:
        api.userenv.DeleteAppContainerProfile(name)
        api.advapi32.FreeSid(sid)


_ENTRY = re.compile(r"\(([^()]*)\)")


def _with_entry(sddl, sid_text):
    """The SDDL text with the entry of this container for the window station, before the part after the DACL (S:...), or at the end."""
    head, mark, tail = sddl.partition("S:")
    return head + "(A;;0x20123;;;" + sid_text + ")" + mark + tail


def _without_entry(sddl, sid_text):
    """The SDDL text with every entry whose last field is this sid, as Windows writes it back, taken out; the other entries stay."""
    head, mark, tail = sddl.partition("S:")
    prefix = head.partition("(")[0]
    keep = [m.group(0) for m in _ENTRY.finditer(head) if m.group(1).split(";")[-1] != sid_text]
    return prefix + "".join(keep) + mark + tail


def _station_read(u, api, k, station):
    """The security of the window station as an SDDL text. A failure is an OSError with the winerror."""
    size, dacl = c_uint32(), c_uint32(4)                                            # both calls want a pointer to what is asked
    u.GetUserObjectSecurity(station, byref(dacl), None, 0, byref(size))                       # the first call gives the size
    before = (c_byte * (size.value or 8192))()
    if not u.GetUserObjectSecurity(station, byref(dacl), before, len(before), byref(size)):
        raise OSError(ctypes.get_last_error(), "read the station security")
    text = c_void_p()
    if not api.advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW(before, 1, 4, byref(text), byref(size)):
        raise OSError(ctypes.get_last_error(), "turn the station security into text")
    try:
        return ctypes.wstring_at(text.value)
    finally:
        k.LocalFree(text)


def _station_set(u, api, k, station, sddl):
    """Put an SDDL text on the window station. A failure is an OSError with the winerror."""
    sd = c_void_p()
    rev = c_uint32()
    if not api.advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, byref(sd), byref(rev)):
        raise OSError(ctypes.get_last_error(), "turn the text into station security")
    try:
        if not u.SetUserObjectSecurity(station, byref(c_uint32(4)), sd):
            raise OSError(ctypes.get_last_error(), "set the station security")
    finally:
        k.LocalFree(sd)


def _who(api):
    """The user of this process as an SID text."""
    token, size = c_void_p(), c_uint32()
    if not api.advapi32.OpenProcessToken(api.kernel32.GetCurrentProcess(), 8, byref(token)):
        raise Refused("cannot ask who the user is (winerror " + str(ctypes.get_last_error()) + ")")
    try:
        buf, text = (c_void_p * 64)(), c_void_p()
        if not (api.advapi32.GetTokenInformation(token, 1, buf, ctypes.sizeof(buf), byref(size)) and api.advapi32.ConvertSidToStringSidW(buf[0], byref(text))):
            raise Refused("cannot ask who the user is (winerror " + str(ctypes.get_last_error()) + ")")
        try:
            return ctypes.wstring_at(text.value)
        finally:
            api.kernel32.LocalFree(text)
    finally:
        api.kernel32.CloseHandle(token)


def _desk(user, sid_text):
    """Who may use the desktop of a run. Windows asks twice for a container: for its own entry, and for its user without the group of administrators.
    So the user stands here by name: for an administrator the owner would be that group."""
    return "D:P(A;;GA;;;" + user + ")(A;;0x200c3;;;" + sid_text + ")S:(ML;;NW;;;LW)"


@contextmanager
def desktop(sid_text):
    """The text for StartupInfoEx.lpDesktop, or None. In the real desktop session of a person (the station shows WSF_VISIBLE) it changes nothing at all. Over SSH and in a service the station admits no AppContainer and every program that loads user32.dll dies at once with 0xC0000142; there the container gets an empty desktop of its own, and it sees no window, no clipboard and no screen of the user."""
    u = _user()
    station = u.GetProcessWindowStation()
    flags = USEROBJECTFLAGS()
    if not station or not u.GetUserObjectInformationW(station, 1, byref(flags), ctypes.sizeof(flags), None):
        yield None
        return
    if flags.dwFlags & 1:                       # WSF_VISIBLE: the real desktop session of a person
        yield None
        return
    name = (ctypes.c_wchar * 256)()
    got = c_uint32()
    if not u.GetUserObjectInformationW(station, 2, name, ctypes.sizeof(name), byref(got)):
        yield None
        return
    api = _api()
    k = api.kernel32
    sd = c_void_p()
    rev = c_uint32()
    if not api.advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            _desk(_who(api), sid_text), 1, byref(sd), byref(rev)):
        raise Refused("cannot make a desktop for the container (winerror " + str(ctypes.get_last_error()) + ")")
    desk_name = "atlas-" + os.urandom(8).hex()
    desk = u.CreateDesktopW(desk_name, None, None, 0, 0x10000000,
                            byref(SecurityAttributes(ctypes.sizeof(SecurityAttributes), sd, 0)))
    err = ctypes.get_last_error()               # before LocalFree, which may take the last error away
    k.LocalFree(sd)
    if not desk:
        raise Refused("cannot make a desktop for the container (winerror " + str(err) + ")")
    mutex = k.CreateMutexW(None, False, "Local\\atlas-station")
    if not mutex:
        u.CloseDesktop(desk)
        raise Refused("cannot make a desktop for the container (winerror " + str(ctypes.get_last_error()) + ")")
    held = closed = False
    try:
        if k.WaitForSingleObject(mutex, 10000) not in (0, 0x80):      # 0x80: a run that crashed left it behind; it is ours now
            raise Refused("cannot make a desktop for the container (winerror " + str(ctypes.get_last_error()) + ")")
        held = True
        try:
            try:
                _station_set(u, api, k, station, _with_entry(_station_read(u, api, k, station), sid_text))
            finally:
                k.ReleaseMutex(mutex)           # the mutex is around each read-change-write only
                held = False
        except OSError as e:
            raise Refused("cannot make a desktop for the container (winerror " + str(e.errno) + ")") from None
        try:
            yield name.value + "\\" + desk_name
        finally:
            try:                                # always: take the entry of this sid out of the DACL again, then close the desktop; a failure here must not hide the exit code
                if k.WaitForSingleObject(mutex, 10000) in (0, 0x80):
                    try:
                        _station_set(u, api, k, station, _without_entry(_station_read(u, api, k, station), sid_text))
                    finally:
                        k.ReleaseMutex(mutex)
                u.CloseDesktop(desk)
                closed = True
            except OSError:
                pass
    finally:
        if held:
            k.ReleaseMutex(mutex)
        k.CloseHandle(mutex)
        if not closed:
            u.CloseDesktop(desk)


def _profiles():
    """The name of every AppContainer profile of this user, read from the Moniker of each of its sub-keys."""
    import winreg
    root = r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppContainer\Mappings"
    try:
        base = winreg.OpenKey(winreg.HKEY_CURRENT_USER, root)
    except OSError:
        return []
    names = []
    try:
        i = 0
        while True:
            try:
                sub = winreg.EnumKey(base, i)
            except OSError:
                break
            i += 1
            try:
                with winreg.OpenKey(base, sub) as key:
                    value, _ = winreg.QueryValueEx(key, "Moniker")
            except OSError:
                continue
            if isinstance(value, str):
                names.append(value)
    finally:
        winreg.CloseKey(base)
    return names


def _sweep(api):
    """Remove the container profiles of runs that are gone: a job handle on the name means the run lives; no handle and last error 2 means a killed launcher left its profile.
    What such a run was given on the window station goes too. Never raises."""
    gone = []
    for name in _profiles():
        if not SWEPT.fullmatch(name):
            continue
        try:
            handle = api.kernel32.OpenJobObjectW(0x4, False, name)
            if handle:
                api.kernel32.CloseHandle(handle)          # the run lives: leave the profile
            elif ctypes.get_last_error() == 2:
                sid, text = c_void_p(), c_void_p()
                if api.userenv.DeriveAppContainerSidFromAppContainerName(name, byref(sid)) == 0:
                    if api.advapi32.ConvertSidToStringSidW(sid, byref(text)):
                        gone.append(ctypes.wstring_at(text.value))
                        api.kernel32.LocalFree(text)
                    api.advapi32.FreeSid(sid)
                api.userenv.DeleteAppContainerProfile(name)
        except OSError:
            pass
    if gone:
        _forget(api, gone)


def _forget(api, sids):
    """Take the entries of ended runs off the window station of this session, if they are there. Never raises."""
    k, u = api.kernel32, _user()
    mutex = k.CreateMutexW(None, False, "Local\\atlas-station")
    if not mutex:
        return
    try:
        if k.WaitForSingleObject(mutex, 10000) in (0, 0x80):
            try:
                station = u.GetProcessWindowStation()
                before = after = _station_read(u, api, k, station)
                for sid in sids:
                    after = _without_entry(after, sid) if sid in after else after
                if after != before:
                    _station_set(u, api, k, station, after)
            except OSError:
                pass
            finally:
                k.ReleaseMutex(mutex)
    finally:
        k.CloseHandle(mutex)


def _below(path, folder):
    """Whether path lies strictly below folder; both are real paths."""
    return path != folder and os.path.commonpath([path, folder]) == folder


def _icacls(icacls, args):
    """One icacls call with no window. A failure is a refusal."""
    r = subprocess.run([icacls] + args, creationflags=0x08000000, capture_output=True)
    if r.returncode != 0:
        raise Refused("icacls failed on " + args[0] + " (exit " + str(r.returncode) + ")")


@contextmanager
def granted(sid_text, spec):
    """Rights for the container on exactly the checked folders: read gets RX, write gets M. Any failure takes back what was already given."""
    root = os.environ.get("SystemRoot")
    if not root:
        raise Refused("SystemRoot is not set, so icacls cannot be found")
    icacls = os.path.join(root, "System32", "icacls.exe")
    data = {os.path.realpath(p) for p in spec["data"]}
    write = {os.path.realpath(p) for p in spec["write"]}
    given = []
    kept = [p for p in spec["read"] if any(_below(os.path.realpath(p), w) for w in write)]      # read-only inside a folder that may be written
    try:
        for kind, rights, paths in (("read", "(RX)", [p for p in spec["read"] if p not in kept]), ("write", "(M)", spec["write"]), ("read", "(RX)", kept)):
            for path in paths:
                real = os.path.realpath(path)
                if kind == "read" and real in write:
                    continue                              # a folder in both lists gets only the rights of write
                if real in data:
                    first = "*%s:(CI)%s" % (sid_text, rights)
                    second = "*%s:(OI)(IO)(%s)" % (sid_text, "R" if kind == "read" else "R,W,D")
                else:
                    first, second = "*%s:(OI)(CI)%s" % (sid_text, rights), None
                given.append(path)                        # before the call: one that fails half way is taken back too
                if not os.path.isdir(real):               # one file: nothing below it inherits
                    first, second = "*%s:(%s)" % (sid_text, "R" if real in data else rights.strip("()")), None
                grant = "/grant"
                if path in kept:
                    # a deny entry does nothing to a container (tried); so the rights from above end here and only reading is given again
                    _icacls(icacls, [path, "/inheritance:d", "/Q"])
                    grant = "/grant:r"
                _icacls(icacls, [path, grant, first] + ([second] if second else []) + ["/Q"])
        yield
    except BaseException:
        for path in reversed(given):
            _icacls(icacls, [path, "/remove", "*" + sid_text, "/Q"])
        raise


@contextmanager
def job(spec):
    """A job with the limits of the description. The handle closes at the end; KILL_ON_JOB_CLOSE ends everything in the job when this process dies."""
    api = _api()
    handle = api.kernel32.CreateJobObjectW(None, spec["mark"])
    if not handle:
        raise Refused("cannot make the job (winerror " + str(ctypes.get_last_error()) + ")")
    if ctypes.get_last_error() == 183:                    # ERROR_ALREADY_EXISTS: then its limits and its processes are somebody else's
        api.kernel32.CloseHandle(handle)
        raise Refused("a job with this mark exists already")
    try:
        limits = JobLimits()
        limits.LimitFlags = 0x2000 | 0x8 | 0x200 | 0x400   # KILL_ON_JOB_CLOSE | ACTIVE_PROCESS | JOB_MEMORY | DIE_ON_UNHANDLED_EXCEPTION
        if spec["cpu_s"] is not None:
            limits.LimitFlags |= 0x2                          # JOB_OBJECT_LIMIT_PROCESS_TIME
            limits.PerProcessUserTimeLimit = spec["cpu_s"] * 10_000_000
        limits.ActiveProcessLimit = spec["processes"]
        limits.JobMemoryLimit = spec["memory_mb"] * 1024 * 1024
        if not api.kernel32.SetInformationJobObject(handle, 9, byref(limits), ctypes.sizeof(limits)):
            raise Refused("cannot set the job limits (winerror " + str(ctypes.get_last_error()) + ")")
        ui = JobUI(0xFF)
        if not api.kernel32.SetInformationJobObject(handle, 4, byref(ui), ctypes.sizeof(ui)):
            raise Refused("cannot set the job UI restrictions (winerror " + str(ctypes.get_last_error()) + ")")
        yield handle
    finally:
        api.kernel32.CloseHandle(handle)


MOST = 64


def _copy(src, dst):
    """One direction between a pipe connection and a socket. When its source has ended it tells the destination and leaves the other direction alone: a socket gets shutdown(SHUT_WR), a pipe send_bytes(b""). It never closes. A source that broke off with an error (EOFError, OSError) gives False, and _relay then ends both sides."""
    import socket
    try:
        while True:
            data = src.recv_bytes() if hasattr(src, "recv_bytes") else src.recv(65536)
            if not data:
                break
            if hasattr(dst, "send_bytes"):
                dst.send_bytes(data)
            else:
                dst.sendall(data)
    except (OSError, EOFError):
        return False
    try:
        if hasattr(dst, "shutdown"):
            dst.shutdown(socket.SHUT_WR)
        else:
            dst.send_bytes(b"")
    except OSError:
        pass
    return True


def _relay(pipe, sock):
    """Copy both ways between a pipe connection and a socket until both have ended, then close both. When one side broke off with an error, both sides end at once, so the other thread does not wait for ever."""
    import socket
    import threading
    ends = [True, True]

    def work(i, src, dst):
        try:
            ends[i] = _copy(src, dst)
        except Exception:
            ends[i] = False
        if not ends[i]:
            for x in (pipe, sock):
                try:
                    if hasattr(x, "shutdown"):
                        x.shutdown(socket.SHUT_RDWR)
                    else:
                        x.close()
                except OSError:
                    pass

    threads = [threading.Thread(target=work, args=(i, x, y), daemon=True) for i, (x, y) in enumerate(((pipe, sock), (sock, pipe)))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    for x in (pipe, sock):
        try:
            x.close()
        except OSError:
            pass


def _pipe_security(sid_text):
    """The security of the named pipe: owner full, the container's read and write, no network, low integrity label. Gives (attributes, descriptor)."""
    api = _api()
    sd = c_void_p()
    rev = c_uint32()
    if not api.advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW("D:P(A;;GA;;;OW)(A;;GRGW;;;" + sid_text + ")S:(ML;;NW;;;LW)", 1, byref(sd), byref(rev)):
        raise Refused("cannot make the pipe security (winerror " + str(ctypes.get_last_error()) + ")")
    return SecurityAttributes(ctypes.sizeof(SecurityAttributes), sd, 0), sd


@contextmanager
def _port(spec, cmd, sid_text):
    """The model port for this run: a Python of the read folders, a copy of this file beside it, one listening pipe, and the command inside. Without a model_port the command is given unchanged. The copy of this file goes at the end."""
    if spec["model_port"] is None:
        yield cmd
        return
    import threading
    py = home = None
    for folder in spec["read"]:
        cand = os.path.join(folder, "python", "python.exe")
        if os.path.isfile(cand):
            py, home = cand, folder
            break
    if py is None:
        raise Refused("no python\\python.exe below the read folders, so the model port cannot run")
    name = "\\\\.\\pipe\\atlas-" + os.urandom(16).hex()
    api = _api()
    sa, sd = _pipe_security(sid_text)
    first = _instance(api, name, sa)
    err = ctypes.get_last_error()                 # before LocalFree, which may take the last error away
    api.kernel32.LocalFree(sd)
    if first is None:
        raise Refused("cannot make the model pipe (winerror " + str(err) + ")")
    copy = os.path.join(home, "cage.py")
    try:
        shutil.copyfile(__file__, copy)
    except OSError as e:
        api.kernel32.CloseHandle(first)
        raise Refused("cannot copy this file beside the Python of the read folders: " + str(e))
    try:
        threading.Thread(target=_pipe_server, args=(api, name, spec["model_port"], first, sid_text), daemon=True).start()
        yield [py, "-I", copy, "--inner", str(spec["inside_port"]), name, "--"] + list(cmd)
    finally:
        try:
            os.unlink(copy)
        except OSError:
            pass


def _instance(api, name, sa):
    """One more instance of the named pipe, as many as MOST at a time. The handle, or None when it cannot be made."""
    handle = api.kernel32.CreateNamedPipeW(name, 0x3 | 0x40000000, 0x4 | 0x2 | 0x8, MOST, 65536, 65536, 0, byref(sa))
    if not handle or handle == c_void_p(-1).value:
        return None
    return handle


def _pipe_server(api, name, port, first, sid_text):
    """One thread: it waits on the first pipe instance and makes a new one after every connection. Every connection gets a socket to 127.0.0.1:port and the copy between them. A failed instance is closed and the next one takes its place; after 10 failures in a row, or when no new instance can be made, the thread ends."""
    import threading
    import _winapi
    from multiprocessing.connection import PipeConnection
    k = api.kernel32
    sa, sd = _pipe_security(sid_text)
    fails = 0
    handle = first

    def new_instance():
        """One more instance, waiting while all of them are taken. This is not a failure: the thread goes on as long as the program runs."""
        while True:
            made = _instance(api, name, sa)
            if made:
                return made
            time.sleep(0.05)

    try:
        while True:
            try:
                ov = _winapi.ConnectNamedPipe(handle, overlapped=True)
                _winapi.WaitForMultipleObjects([ov.event], False, _winapi.INFINITE)
                _, err = ov.GetOverlappedResult(True)
            except OSError:
                err = 1                           # a client that broke off is a failure like any other
            if err:
                k.CloseHandle(handle)
                fails += 1
                if fails >= 10:
                    return
            else:
                fails = 0
                conn = PipeConnection(handle)
                threading.Thread(target=_outer_serve, args=(conn, port), daemon=True).start()
            handle = new_instance()
    finally:
        k.LocalFree(sd)


def _outer_serve(conn, port):
    """One pipe connection: the socket to the model port, then the copy. A port that is not there ends the connection."""
    import socket
    try:
        sock = socket.create_connection(("127.0.0.1", port))
    except OSError:
        try:
            conn.close()
        except OSError:
            pass
        return
    _relay(conn, sock)


def _inner(argv):
    """The half inside the container: a server on the model port, every connection through the pipe, then CMD. Windows allows loopback inside one AppContainer."""
    import socket
    import threading
    from multiprocessing.connection import Client
    if len(argv) < 3 or argv[2] != "--" or not argv[3:]:
        sys.stderr.write("usage: cage.py --inner PORT PIPE -- CMD ARG...\n")
        return 2
    try:
        port = int(argv[0])
    except ValueError:
        return 2
    name, cmd = argv[1], argv[3:]
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        listener.bind(("127.0.0.1", port))
        listener.listen(MOST)
    except OSError as e:
        sys.stderr.write("cage: cannot listen: %s\n" % e)
        return 126
    threading.Thread(target=_accept, args=(listener, lambda: Client(name, "AF_PIPE")), daemon=True).start()
    try:
        proc = subprocess.Popen(cmd)
    except OSError as e:
        sys.stderr.write("cage: cannot start %s: %s\n" % (cmd[0], e))
        return 127
    return proc.wait()


def _accept(listener, open_other):
    """Connections one by one; at most MOST at a time, the rest wait here, as in relay.py."""
    import threading
    sem = threading.BoundedSemaphore(MOST)
    while True:
        sem.acquire()
        try:
            conn, _ = listener.accept()
        except OSError:
            sem.release()
            return
        def run(conn=conn):
            try:
                _serve(conn, open_other)
            finally:
                sem.release()
        threading.Thread(target=run, daemon=True).start()


def _serve(conn, open_other):
    try:
        other = open_other()
    except Exception:
        try:
            conn.close()
        except OSError:
            pass
        return
    _relay(conn, other)


def main(argv):
    """The exit codes: that of CMD; 2 wrong usage; 126 cannot confine; 127 cannot start."""
    if argv and argv[0] == "--inner":
        return _inner(argv[1:])
    if len(argv) < 3 or argv[1] != "--" or not argv[2:]:
        sys.stderr.write(USAGE + "\n")
        return 2
    try:
        if os.name != "nt":
            raise Refused("this needs Windows")
        with open(argv[0], encoding="utf-8") as f:
            spec = checked(json.load(f))
        return run(spec, argv[2:])
    except NotStarted as e:
        sys.stderr.write("cage: cannot start %s\n" % e)
        return 127
    except Exception as e:                       # every failure ends here, so never a traceback
        sys.stderr.write("cage: cannot confine: %s\n" % e)
        return 126


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
