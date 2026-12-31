"""Which processes belong to one Windows run, and ending exactly those.

On macOS and Linux `owned` finds a run's processes by its mark. On Windows the launcher `cage` puts them all into
a named job object whose name is the mark. This class gives `owned` the same four methods there: it finds the
processes of the job and ends them through it. The module imports on every system; Windows is touched only inside
`_k`, and only when a method runs.
"""
import ctypes
import time
from ctypes import wintypes

_K = None


def _k() -> object:
    """kernel32 with use_last_error=True and the shapes of the calls below, made once and kept in the module variable _K. WinDLL lives in here only."""
    global _K
    if _K is None:
        k = ctypes.WinDLL("kernel32", use_last_error=True)

        def shape(name, args, ret):
            fn = getattr(k, name)
            fn.argtypes, fn.restype = args, ret

        shape("OpenJobObjectW", [ctypes.c_uint32, wintypes.BOOL, wintypes.LPCWSTR], wintypes.HANDLE)
        shape("CloseHandle", [wintypes.HANDLE], wintypes.BOOL)
        shape("OpenProcess", [ctypes.c_uint32, wintypes.BOOL, ctypes.c_uint32], wintypes.HANDLE)
        shape("K32GetProcessMemoryInfo", [wintypes.HANDLE, ctypes.POINTER(Memory), ctypes.c_uint32], wintypes.BOOL)
        shape("QueryInformationJobObject", [wintypes.HANDLE, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(wintypes.DWORD)], wintypes.BOOL)
        shape("TerminateJobObject", [wintypes.HANDLE, ctypes.c_uint32], wintypes.BOOL)
        _K = k
    return _K


class ProcessIds(ctypes.Structure):
    """JOBOBJECT_BASIC_PROCESS_ID_LIST: how many numbers fit, how many were written, and the numbers."""
    _fields_ = [("assigned", ctypes.c_uint32), ("listed", ctypes.c_uint32), ("ids", ctypes.c_size_t * 1024)]


class Accounting(ctypes.Structure):
    """JOBOBJECT_BASIC_ACCOUNTING_INFORMATION: four times, four counts (48 bytes)."""
    _fields_ = [("TotalUserTime", ctypes.c_int64), ("TotalKernelTime", ctypes.c_int64),
                ("ThisPeriodTotalUserTime", ctypes.c_int64), ("ThisPeriodTotalKernelTime", ctypes.c_int64),
                ("TotalPageFaultCount", ctypes.c_uint32), ("TotalProcesses", ctypes.c_uint32),
                ("ActiveProcesses", ctypes.c_uint32), ("TotalTerminatedProcesses", ctypes.c_uint32)]


class Memory(ctypes.Structure):
    """PROCESS_MEMORY_COUNTERS: the size of the structure, the fault count, then eight sizes; the second is the working set (72 bytes on 64 bit)."""
    _fields_ = [("cb", ctypes.c_uint32), ("PageFaultCount", ctypes.c_uint32),
                ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]


class ByJob:
    """All processes of the run's named job object, found and ended through it. `mark` is the name cage.py gave the job."""

    def __init__(self, mark: str):
        self.mark = mark

    def _open(self):
        """The job's handle, or None when the job is gone (error 2). Any other failure is an OSError with its number."""
        handle = _k().OpenJobObjectW(0x4 | 0x8, False, self.mark)
        if not handle:
            err = ctypes.get_last_error()
            if err == 2:
                return None
            raise OSError("the job of the run cannot be opened (winerror " + str(err) + ")")
        return handle

    def pids(self) -> dict[int, int]:
        """process id -> memory in KiB. A process whose memory cannot be read counts 0; more processes than fit in
        one answer are taken as many as were listed."""
        handle = self._open()
        if handle is None:
            return {}
        k = _k()
        try:
            ids = ProcessIds()
            if not k.QueryInformationJobObject(handle, 3, ctypes.byref(ids), ctypes.sizeof(ids), None):
                err = ctypes.get_last_error()
                if err != 234:
                    raise OSError("the processes of the run cannot be listed (winerror " + str(err) + ")")
            out = {}
            for i in range(min(ids.listed, ids.assigned)):
                pid = ids.ids[i]
                rss, ph = 0, k.OpenProcess(0x1000, False, pid)
                if ph:
                    try:
                        memory = Memory()
                        if k.K32GetProcessMemoryInfo(ph, ctypes.byref(memory), ctypes.sizeof(memory)):
                            rss = memory.WorkingSetSize // 1024
                    finally:
                        k.CloseHandle(ph)
                out[pid] = rss
            return out
        finally:
            k.CloseHandle(handle)

    def has(self, pid: int) -> bool:
        return pid in self.pids()

    def rss_kb(self) -> int:
        return sum(self.pids().values())

    def kill(self, seconds: float = 10.0) -> tuple[int, bool]:
        """(processes ended, all gone). The processes of the job are ended together, and the answer is looked for
        every 0.03 seconds until none is left or `seconds` have passed."""
        handle = self._open()
        if handle is None:
            return 0, True
        k = _k()
        try:
            def count():
                """The processes that are still active in the job."""
                acct = Accounting()
                if not k.QueryInformationJobObject(handle, 1, ctypes.byref(acct), ctypes.sizeof(acct), None):
                    raise OSError("the processes of the run cannot be counted (winerror " + str(ctypes.get_last_error()) + ")")
                return acct.ActiveProcesses

            ended = count()
            if not ended:
                return 0, True
            if not k.TerminateJobObject(handle, 1):
                raise OSError("the job of the run cannot be ended (winerror " + str(ctypes.get_last_error()) + ")")
            end = time.monotonic() + seconds
            while time.monotonic() < end:
                if not count():
                    return ended, True
                time.sleep(0.03)
            return ended, False
        finally:
            k.CloseHandle(handle)
