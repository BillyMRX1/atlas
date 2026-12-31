"""Decide whether this computer has room to start a job of a class; reads values only, never acts on them."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .. import platforms
from ..coordination import active_hold

_GPU_RE = re.compile(r'"Device Utilization %"\s*=\s*([0-9]+(?:\.[0-9]+)?)')
_IDLE_RE = re.compile(r'"HIDIdleTime"\s*=\s*([0-9]+)')


@dataclass(frozen=True)
class Reading:
    """One sample of the machine's state; None means the value could not be read."""

    at: float
    pressure: int | None
    memory_free: float | None
    load_per_core: float | None
    gpu: float | None
    disk_free_gb: float | None
    idle_seconds: float | None


def _run(argv: list[str]) -> str | None:
    """Run one command without a shell; stdout if it succeeded within 5 s, else None."""
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=5, check=False, encoding="utf-8")
    except (OSError, subprocess.SubprocessError):
        return None
    return p.stdout if p.returncode == 0 else None


def _num(text: str, cast):
    """int or float of one word; None if it does not parse."""
    try:
        return cast(text.strip())
    except ValueError:
        return None


def read(disk_path: Path, now: float) -> Reading:
    """Sample memory pressure, free memory, load, GPU use, free disk and idle time; unreadable values are None."""
    pressure = _num(_run(["/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level"]) or "", int)
    if pressure is None and platforms.NAME != "macos":
        pressure = platforms.memory_pressure()
    memory_free = _num(_run(["/usr/sbin/sysctl", "-n", "kern.memorystatus_level"]) or "", float)
    if memory_free is None and platforms.NAME != "macos" and (m := platforms.memory())["total"] and m["available"] is not None:
        memory_free = 100 * m["available"] / m["total"]
    try:
        cpus = os.cpu_count() or 0
        load_per_core = os.getloadavg()[0] / cpus if cpus else None
    except (OSError, ValueError, AttributeError):         # Windows has no load average
        load_per_core = None
    out = _run(["/usr/sbin/ioreg", "-r", "-d", "1", "-w", "0", "-c", "IOAccelerator"])
    found = [f for f in (_num(m, float) for m in _GPU_RE.findall(out or "")) if f is not None]
    gpu = max(found) if found else None
    try:
        disk_free_gb = shutil.disk_usage(str(disk_path)).free / 1e9
    except OSError:
        disk_free_gb = None
    out = _run(["/usr/sbin/ioreg", "-r", "-d", "1", "-w", "0", "-c", "IOHIDSystem"])
    m = _IDLE_RE.search(out) if out else None
    idle_seconds = float(m.group(1)) / 1e9 if m else None
    return Reading(now, pressure, memory_free, load_per_core, gpu, disk_free_gb, idle_seconds)


DEFAULTS: dict = {
    "min_free_disk_gb": 20,
    "min_memory_free_percent": {"light": 5, "local_llm": 8, "build": 20, "gpu_exclusive": 25},
    "max_load_per_core": {"light": 4, "local_llm": 2, "build": 1, "gpu_exclusive": 1},
    "max_gpu_percent": 30,
    "idle_seconds": 600,
    "steady_seconds": 10,
}


def settings(own: dict | None) -> dict:
    """The defaults with the owner's values over them; nested dicts are merged and DEFAULTS is never mutated."""
    out = {k: (dict(v) if isinstance(v, dict) else v) for k, v in DEFAULTS.items()}
    for key, value in (own or {}).items():
        if isinstance(DEFAULTS.get(key), dict) and isinstance(value, dict):
            out[key].update(value)
        else:
            out[key] = value
    return out


def blockers(cls: str, r: Reading, s: dict, wants: dict | None = None) -> list[str]:
    """Plain sentences with number and limit for every reason against starting a job of cls now."""
    if cls not in ("light", "local_llm", "build", "gpu_exclusive"):
        raise ValueError(f"unknown job class: {cls!r}")
    out: list[str] = []
    if r.pressure is None:
        if cls != "light":
            out.append("memory pressure could not be read")
    elif r.pressure >= 4:
        out.append("memory pressure is critical (level 4)")
    elif r.pressure > 1 and cls != "light":
        out.append(f"memory pressure level {r.pressure} is above the limit of 1")
    limit = s["min_memory_free_percent"][cls]
    if r.memory_free is None:
        if cls in ("build", "gpu_exclusive"):
            out.append("free memory could not be read")
    elif r.memory_free < limit:
        out.append(f"free memory {r.memory_free:.0f}% is below the limit of {limit}%")
    limit = s["max_load_per_core"][cls]
    if r.load_per_core is not None and r.load_per_core > limit:
        out.append(f"load per core {r.load_per_core:.2f} is above the limit of {limit}")
    limit = s["min_free_disk_gb"]
    if wants and wants.get("min_free_disk_gb") is not None:
        limit = max(limit, wants["min_free_disk_gb"])
    if r.disk_free_gb is None:
        out.append("free disk space could not be read")
    elif r.disk_free_gb < limit:
        out.append(f"free disk {r.disk_free_gb:.1f} GB is below the limit of {limit} GB")
    if cls == "gpu_exclusive":
        if r.gpu is None:
            out.append("GPU usage could not be read, so it is not assumed to be idle")
        elif r.gpu > s["max_gpu_percent"]:
            out.append(f"GPU usage {r.gpu:.0f}% is above the limit of {s['max_gpu_percent']}%")
    needed = 0.0
    if cls in ("build", "gpu_exclusive"):
        needed = max(needed, s["idle_seconds"])
    if wants and wants.get("only_when_idle_seconds") is not None:
        needed = max(needed, wants["only_when_idle_seconds"])
    if needed > 0:
        if r.idle_seconds is None:
            out.append(f"machine idle for {needed:.0f} s is needed but idle time could not be read")
        elif r.idle_seconds < needed:
            out.append(f"machine has been idle {r.idle_seconds:.0f} s, less than the needed {needed:.0f} s")
    return out


class Gate:
    """Answers whether a job of a class may start now, caching readings and tracking steady conditions."""

    def __init__(self, own_settings: dict | None, disk_path: Path, reader=read) -> None:
        self.settings = settings(own_settings)
        self.disk_path = Path(disk_path)
        self._reader = reader
        self._reading: Reading | None = None
        self._read_at: float | None = None
        self._ok_since: dict[str, float] = {}
        self._last_check: dict[str, float] = {}

    def _fresh(self, now: float) -> Reading:
        """The last reading if it is at most 2 s old, otherwise a fresh one."""
        if self._reading is None or self._read_at is None or now - self._read_at > 2.0:
            try:
                self._reading = self._reader(self.disk_path, now)
            except Exception:
                self._reading = Reading(now, None, None, None, None, None, None)
            self._read_at = now
        return self._reading

    def check(self, cls: str, now: float, wants: dict | None = None) -> str | None:
        """None if a job of cls may start now, otherwise one sentence saying why not."""
        r = self._fresh(now)
        bad = blockers(cls, r, self.settings, wants)
        last = self._last_check.get(cls)
        if last is not None and now - last > 120.0:
            self._ok_since.pop(cls, None)   # a gap of more than 120 s forgets the steady stretch
        self._last_check[cls] = now
        if bad:
            self._ok_since.pop(cls, None)
            return bad[0]
        if cls == "light":
            return None
        since = self._ok_since.setdefault(cls, now)
        return None if now - since >= self.settings["steady_seconds"] else "waiting for steady conditions"


HOLDS = {"build": ("build",), "gpu_exclusive": ("gpu", "build"), "local_llm": (), "light": ()}


def held(cls: str, llm_resource: str | None = None) -> str | None:
    """One sentence if an owner hold is active on a resource cls needs, else None."""
    if cls not in HOLDS:
        raise ValueError(f"unknown job class: {cls!r}")
    resources = dict.fromkeys([*([llm_resource] if llm_resource else []), *HOLDS[cls], *(["gpu"] if cls in ("local_llm", "gpu_exclusive") else [])])
    for res in resources:
        hold = active_hold(res)
        if hold is not None:
            return f"'{res}' is reserved: {hold.get('reason') or 'held'}"
    return None
