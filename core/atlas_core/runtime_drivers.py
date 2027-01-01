"""Reusable runtime QA driver interface (macOS desktop, Android ADB/AVD, iOS simctl).

Keeps project-specific scenarios in project config while providing deterministic
preflight, lifecycle, UI action, log/dumpsys, screenshot integrity, and cleanup.
"""
from __future__ import annotations

import os
import re
import shlex
import shutil
import struct
import subprocess
import time
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol
from . import platforms
from .platforms import is_link

PNG_SIG = b"\x89PNG\r\n\x1a\n"

_PKG_RE = re.compile(r"\A[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+\Z")
_PERM_RE = re.compile(r"\A[A-Za-z0-9_.]+\Z")
_SERVICE_RE = re.compile(r"\A[A-Za-z0-9_./-]+\Z")
_WMSIZE_RE = re.compile(r"\A\d{2,5}x\d{2,5}\Z")
_KEYCODE_RE = re.compile(r"\A(\d+|[A-Z0-9_]+)\Z")
_JOBID_RE = re.compile(r"\A\d+\Z")
_EMULATOR_RE = re.compile(r"\Aemulator-\d{4,5}\Z")
_SERIAL_RE = re.compile(r"\A[A-Za-z0-9._:-]+\Z")


def _safe_evidence_path(evidence_dir: Path, raw_name: str, suffix: str = "") -> Path:
    """Constrain evidence artifact writes strictly inside evidence_dir (no traversal/symlinks)."""
    if not isinstance(raw_name, str) or not raw_name.strip():
        raise ValueError("evidence filename must be a non-empty string")
    name = raw_name.strip()
    if "/" in name or "\\" in name or ".." in name or Path(name).is_absolute():
        raise ValueError(f"unsafe evidence path: {raw_name!r}")
    if suffix and not name.endswith(suffix):
        name = f"{name}{suffix}"
    base = evidence_dir.resolve()
    raw_out = base / name
    if is_link(raw_out):
        raise ValueError(f"refusing symlink evidence target: {raw_name!r}")
    out = raw_out.resolve()
    if out.parent != base:
        raise ValueError(f"evidence path escaped run directory: {raw_name!r}")
    return out


def verify_screenshot(path: Path) -> dict[str, Any]:
    """Deterministically validate a captured PNG screenshot (header, IHDR, zlib IDAT scanlines, IEND)."""
    if not path.is_file() or is_link(path):
        return {"ok": False, "path": str(path), "reason": "screenshot file missing"}
    data = path.read_bytes()
    size = len(data)
    if size < 57 or not data.startswith(PNG_SIG):
        return {"ok": False, "path": str(path), "bytes": size, "reason": "invalid PNG header/IHDR"}
    pos = 8
    width = height = bit_depth = color_type = 0
    seen_ihdr = seen_iend = False
    idat_chunks: list[bytes] = []
    try:
        while pos + 12 <= size:
            length = struct.unpack(">I", data[pos : pos + 4])[0]
            ctype = data[pos + 4 : pos + 8]
            payload_start = pos + 8
            payload_end = payload_start + length
            if payload_end + 4 > size:
                return {"ok": False, "path": str(path), "bytes": size, "reason": f"truncated PNG chunk {ctype!r}"}
            payload = data[payload_start:payload_end]
            if ctype == b"IHDR":
                if length != 13:
                    return {"ok": False, "path": str(path), "bytes": size, "reason": "invalid IHDR length"}
                width, height, bit_depth, color_type = struct.unpack(">IIBB", payload[:10])
                seen_ihdr = True
            elif ctype == b"IDAT":
                idat_chunks.append(payload)
            elif ctype == b"IEND":
                if length != 0:
                    return {"ok": False, "path": str(path), "bytes": size, "reason": "non-empty IEND chunk"}
                seen_iend = True
                break
            pos = payload_end + 4
    except struct.error:
        return {"ok": False, "path": str(path), "bytes": size, "reason": "corrupted PNG chunk structure"}
    if not seen_ihdr or width <= 0 or height <= 0:
        return {"ok": False, "path": str(path), "bytes": size, "reason": f"invalid PNG dimensions {width}x{height}"}
    if not idat_chunks or not seen_iend:
        return {"ok": False, "path": str(path), "bytes": size, "reason": "invalid PNG missing IDAT/IEND chunks"}
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(color_type)
    if channels is None or bit_depth not in (1, 2, 4, 8, 16):
        return {"ok": False, "path": str(path), "bytes": size, "reason": "unsupported PNG color_type/bit_depth"}
    try:
        raw = zlib.decompress(b"".join(idat_chunks))
    except zlib.error as e:
        return {"ok": False, "path": str(path), "bytes": size, "reason": f"invalid PNG IDAT zlib stream: {e}"}
    expected_len = height * (1 + (width * channels * bit_depth + 7) // 8)
    if len(raw) != expected_len:
        return {"ok": False, "path": str(path), "bytes": size,
                "reason": f"PNG scanline length mismatch ({len(raw)} != {expected_len})"}
    return {"ok": True, "path": str(path), "bytes": size, "width": width, "height": height}


def _host_free_ram_gb() -> float | None:
    try:
        out = subprocess.run(["/usr/bin/vm_stat"], capture_output=True, text=True, timeout=5, encoding="utf-8").stdout
        ps_m = re.search(r"page size of (\d+) bytes", out)
        free_m = re.search(r"Pages free:\s+(\d+)", out)
        inact_m = re.search(r"Pages inactive:\s+(\d+)", out)
        if ps_m and free_m:
            ps = int(ps_m.group(1))
            return round((int(free_m.group(1)) + (int(inact_m.group(1)) if inact_m else 0)) * ps / (1024**3), 2)
    except Exception:
        pass
    if (free := platforms.memory().get("available")) is not None:
        return round(free / (1024**3), 2)
    return None


def _android_sdk_default() -> Path:
    """The usual place of the Android SDK on this system."""
    if platforms.WINDOWS:
        local = os.environ.get("LOCALAPPDATA")
        return Path(local) / "Android" / "Sdk" if local else Path.home() / "AppData" / "Local" / "Android" / "Sdk"
    if platforms.NAME == "linux":
        return Path.home() / "Android" / "Sdk"
    return Path.home() / "Library" / "Android" / "sdk"


def _find_android_tool(name: str, subdir: str) -> str:
    """Where adb or the emulator is: on the PATH, then in the SDK folder that ANDROID_HOME or ANDROID_SDK_ROOT names,
    then the usual place of this system."""
    exe = f"{name}.exe" if platforms.WINDOWS else name
    if found := shutil.which(exe):
        return found
    for var in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        if root := os.environ.get(var):
            cand = Path(root) / subdir / exe
            if cand.is_file():
                return str(cand)
    return str(_android_sdk_default() / subdir / exe)


@dataclass
class DriverStepResult:
    ok: bool
    op: str
    detail: dict[str, Any] = field(default_factory=dict)
    reason: str | None = None


class RuntimeDriver(Protocol):
    platform: str

    def preflight(self) -> dict[str, Any]: ...
    def prepare_environment(self, env_cfg: dict[str, Any]) -> dict[str, Any]: ...
    def install_build(self, build: dict[str, Any]) -> dict[str, Any]: ...
    def launch(self, build: dict[str, Any]) -> dict[str, Any]: ...
    def dispatch_action(self, step: dict[str, Any]) -> DriverStepResult: ...
    def collect_logs(self, name: str = "runtime.log") -> Path | None: ...
    def teardown(self) -> dict[str, Any]: ...


class AndroidAdbDriver:
    """Generic Android emulator/device driver via adb + emulator CLI."""

    platform = "android"

    def __init__(
        self,
        evidence_dir: Path,
        *,
        serial: str | None = None,
        avd_name: str | None = None,
        target_package: str | None = None,
        min_free_ram_gb: float = 4.0,
        run: Callable[..., Any] = subprocess.run,
        popen: Callable[..., Any] = subprocess.Popen,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.evidence = evidence_dir
        self.evidence.mkdir(parents=True, exist_ok=True)
        if serial is not None and not _SERIAL_RE.match(serial):
            raise ValueError(f"invalid adb serial: {serial!r}")
        if target_package is not None and not _PKG_RE.match(target_package):
            raise ValueError(f"invalid target_package: {target_package!r}")
        self.serial = serial
        self.avd_name = avd_name
        self.min_free_ram_gb = min_free_ram_gb
        self.run = run
        self.popen = popen
        self.sleep = sleep
        self._adb = _find_android_tool("adb", "platform-tools")
        self._emulator = _find_android_tool("emulator", "emulator")
        self._owned_avd_proc: Any = None
        self._owned_serial: str | None = None
        self._target_package: str | None = target_package
        self._modified_size = False
        self._modified_density = False
        self._orig_wm_size: str | None = None
        self._orig_wm_density: str | None = None
        self._orig_font_scale: str | None = None

    def _adb_cmd(self, *args: str, serial: str | None = None, timeout: int = 30) -> subprocess.CompletedProcess:
        cmd = [self._adb]
        target = serial if serial is not None else self.serial
        if target:
            cmd += ["-s", target]
        cmd += list(args)
        return self.run(cmd, capture_output=True, text=True, timeout=timeout, encoding="utf-8")

    def _adb_shell(self, *args: str, timeout: int = 30) -> subprocess.CompletedProcess:
        """Execute an adb shell command with every argument quoted for the remote shell."""
        quoted = [shlex.quote(str(a)) for a in args]
        return self._adb_cmd("shell", *quoted, timeout=timeout)

    def _attached_serials(self) -> list[str]:
        devs = self.run([self._adb, "devices"], capture_output=True, text=True, timeout=10, encoding="utf-8")
        return [ln.split()[0] for ln in (devs.stdout or "").splitlines()[1:] if "\tdevice" in ln]

    @staticmethod
    def _validate_pkg(pkg: Any) -> str | None:
        if isinstance(pkg, str) and _PKG_RE.match(pkg):
            return pkg
        return None

    def _check_authorized_pkg(self, pkg: Any) -> tuple[str | None, str | None]:
        v = self._validate_pkg(pkg)
        if not v:
            return None, f"invalid package_id: {pkg!r}"
        if not self._target_package:
            return None, "no authorized target package bound for this driver session"
        if v != self._target_package:
            return None, f"package_id {v!r} does not match authorized build package {self._target_package!r}"
        return v, None

    def preflight(self) -> dict[str, Any]:
        if not Path(self._adb).exists():
            return {"status": "blocked", "reason": f"adb not found at {self._adb}"}
        free_gb = _host_free_ram_gb()
        if free_gb is not None and free_gb < self.min_free_ram_gb:
            return {"status": "blocked", "reason": f"insufficient host RAM ({free_gb} GB < {self.min_free_ram_gb} GB)"}
        attached = self._attached_serials()
        # Builds are worker-influenced: they may run inside an emulator, never on a real or remote device.
        if self.serial and not _EMULATOR_RE.match(self.serial):
            return {"status": "blocked", "code": "approval_required",
                    "reason": f"'{self.serial}' is not a local emulator; physical and remote devices need owner approval"}
        attached = [a for a in attached if _EMULATOR_RE.match(a)]
        if self.serial:
            if self.serial not in attached:
                return {"status": "blocked", "reason": f"requested serial '{self.serial}' not attached (attached: {attached})"}
            return {"status": "ready", "serial": self.serial, "free_ram_gb": free_gb}
        if self.avd_name:
            if not Path(self._emulator).exists():
                return {"status": "blocked", "reason": f"emulator binary not found at {self._emulator}"}
            avds = self.run([self._emulator, "-list-avds"], capture_output=True, text=True, timeout=10, encoding="utf-8")
            available = {ln.strip() for ln in (avds.stdout or "").splitlines() if ln.strip()}
            if self.avd_name not in available:
                return {"status": "blocked", "reason": f"AVD '{self.avd_name}' not found (available: {sorted(available)})"}
            return {"status": "ready", "will_boot_avd": self.avd_name, "free_ram_gb": free_gb}
        if len(attached) == 1:
            self.serial = attached[0]
            return {"status": "ready", "serial": self.serial, "free_ram_gb": free_gb}
        if len(attached) > 1:
            return {"status": "blocked", "reason": f"multiple devices attached ({attached}); specify explicit serial"}
        return {"status": "blocked", "reason": "no attached Android device/emulator and no avd_name configured"}

    def prepare_environment(self, env_cfg: dict[str, Any]) -> dict[str, Any]:
        if not self.serial and self.avd_name:
            pre_attached = set(self._attached_serials())
            chosen_port = next((p for p in range(5554, 5586, 2) if f"emulator-{p}" not in pre_attached), None)
            if chosen_port is None:
                return {"status": "blocked", "reason": "no free Android emulator console port (5554-5584)"}
            expected_serial = f"emulator-{chosen_port}"
            args = [self._emulator, "-avd", self.avd_name, "-port", str(chosen_port),
                    "-no-snapshot-save", "-gpu", "swiftshader_indirect"]
            if platforms.NAME == "linux" and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
                args.append("-no-window")   # a headless Linux session has no window server for the emulator
            self._owned_avd_proc = self.popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            owned: str | None = None
            for _ in range(90):
                if self._owned_avd_proc.poll() is not None:
                    return {"status": "blocked", "reason": f"AVD '{self.avd_name}' process exited prematurely"}
                attached = set(self._attached_serials())
                if expected_serial in attached:
                    name_r = self._adb_cmd("emu", "avd", "name", serial=expected_serial, timeout=10)
                    first_line = (name_r.stdout or "").splitlines()[0].strip() if (name_r.stdout or "").strip() else ""
                    if first_line == self.avd_name:
                        owned = expected_serial
                        break
                self.sleep(2)
            if not owned:
                return {"status": "blocked", "reason": f"AVD '{self.avd_name}' did not appear on {expected_serial}"}
            self.serial = owned
            self._owned_serial = owned
            booted = False
            for _ in range(60):
                prop = self._adb_shell("getprop", "sys.boot_completed", timeout=10)
                if (prop.stdout or "").strip() == "1":
                    booted = True
                    break
                self.sleep(2)
            if not booted:
                return {"status": "blocked", "reason": f"AVD '{self.avd_name}' boot timed out"}

        if env_cfg.get("font_scale") is not None:
            fs = float(env_cfg["font_scale"])
            if not (0.5 <= fs <= 4.0):
                return {"status": "blocked", "reason": f"font_scale out of bounds [0.5, 4.0]: {fs}"}
            cur = (self._adb_shell("settings", "get", "system", "font_scale").stdout or "").strip()
            self._orig_font_scale = cur if cur and cur != "null" else "1.0"
            self._adb_shell("settings", "put", "system", "font_scale", str(fs))

        if env_cfg.get("wm_size"):
            sz = str(env_cfg["wm_size"])
            if not _WMSIZE_RE.match(sz):
                return {"status": "blocked", "reason": f"invalid wm_size: {sz!r}"}
            cur_sz = (self._adb_shell("wm", "size").stdout or "")
            m_sz = re.search(r"Override size:\s*(\d+x\d+)", cur_sz)
            self._orig_wm_size = m_sz.group(1) if m_sz else None
            self._modified_size = True
            self._adb_shell("wm", "size", sz)

        if env_cfg.get("wm_density") is not None:
            den = int(env_cfg["wm_density"])
            if not (80 <= den <= 1000):
                return {"status": "blocked", "reason": f"wm_density out of bounds [80, 1000]: {den}"}
            cur_den = (self._adb_shell("wm", "density").stdout or "")
            m_den = re.search(r"Override density:\s*(\d+)", cur_den)
            self._orig_wm_density = m_den.group(1) if m_den else None
            self._modified_density = True
            self._adb_shell("wm", "density", str(den))

        return {"status": "ready", "serial": self.serial}

    def install_build(self, build: dict[str, Any]) -> dict[str, Any]:
        apk = Path(build["apk_path"]).expanduser()
        if not apk.is_file():
            return {"status": "blocked", "reason": f"APK missing: {apk}"}
        pkg: str | None = None
        raw_pkg = build.get("package_id")
        if self._target_package and not raw_pkg:
            return {"status": "failed", "reason": f"install_build requires package_id matching bound {self._target_package!r}"}
        if raw_pkg:
            pkg = self._validate_pkg(raw_pkg)
            if not pkg:
                return {"status": "blocked", "reason": f"invalid package_id: {raw_pkg!r}"}
            if self._target_package and pkg != self._target_package:
                return {"status": "failed", "reason": f"install package_id {pkg!r} does not match bound {self._target_package!r}"}
        r = self._adb_cmd("install", "-r", str(apk), timeout=120)
        if r.returncode != 0:
            return {"status": "failed", "reason": (r.stderr or r.stdout).strip()[:300]}
        if pkg and not self._target_package:
            self._target_package = pkg
        return {"status": "installed", "apk": str(apk)}

    def launch(self, build: dict[str, Any]) -> dict[str, Any]:
        pkg = self._validate_pkg(build.get("package_id"))
        if not pkg:
            return {"status": "failed", "reason": f"invalid package_id: {build.get('package_id')!r}"}
        if self._target_package and pkg != self._target_package:
            return {"status": "failed", "reason": f"launch package_id {pkg!r} does not match bound {self._target_package!r}"}
        self._target_package = pkg
        self._adb_cmd("logcat", "-c", timeout=10)
        r = self._adb_shell("monkey", "-p", pkg, "-c", "android.intent.category.LAUNCHER", "1", timeout=20)
        return {"status": "launched" if r.returncode == 0 else "failed", "package_id": pkg, "rc": r.returncode,
                "reason": None if r.returncode == 0 else (r.stderr or r.stdout or "monkey failed").strip()[:200]}

    def dispatch_action(self, step: dict[str, Any]) -> DriverStepResult:
        op = step["op"]
        if op == "tap":
            x, y = int(step["x"]), int(step["y"])
            r = self._adb_shell("input", "tap", str(x), str(y))
            return DriverStepResult(ok=r.returncode == 0, op=op, detail={"x": x, "y": y})
        if op == "swipe":
            x1, y1, x2, y2 = int(step["x1"]), int(step["y1"]), int(step["x2"]), int(step["y2"])
            dur = int(step.get("duration_ms", 300))
            r = self._adb_shell("input", "swipe", str(x1), str(y1), str(x2), str(y2), str(dur))
            return DriverStepResult(ok=r.returncode == 0, op=op)
        if op == "key":
            kc = str(step["keycode"])
            if not _KEYCODE_RE.match(kc):
                return DriverStepResult(ok=False, op=op, reason=f"invalid keycode: {kc!r}")
            r = self._adb_shell("input", "keyevent", kc)
            return DriverStepResult(ok=r.returncode == 0, op=op, detail={"keycode": kc})
        if op == "type":
            txt = str(step["text"])
            if any(c in txt for c in ("\r", "\n", "\x00")):
                return DriverStepResult(ok=False, op=op, reason="control characters not allowed in type text")
            r = self._adb_shell("input", "text", txt.replace(" ", "%s"))
            return DriverStepResult(ok=r.returncode == 0, op=op)
        if op == "sleep":
            self.sleep(float(step.get("seconds", 1.0)))
            return DriverStepResult(ok=True, op=op)
        if op == "screenshot":
            try:
                out = _safe_evidence_path(self.evidence, str(step["name"]), suffix=".png")
            except ValueError as e:
                return DriverStepResult(ok=False, op=op, reason=str(e))
            cmd = [self._adb] + (["-s", self.serial] if self.serial else []) + ["exec-out", "screencap", "-p"]
            r = self.run(cmd, capture_output=True, timeout=20)
            out.write_bytes(r.stdout or b"")
            chk = verify_screenshot(out)
            return DriverStepResult(ok=chk["ok"], op=op, detail=chk, reason=chk.get("reason"))
        if op == "dumpsys":
            service = str(step["service"])
            if not _SERVICE_RE.match(service):
                return DriverStepResult(ok=False, op=op, reason=f"invalid dumpsys service: {service!r}")
            r = self._adb_shell("dumpsys", service, timeout=20)
            out = _safe_evidence_path(self.evidence, f"dumpsys_{service.replace('/', '_')}.txt")
            out.write_text(r.stdout or "", encoding="utf-8", errors="replace", newline="\n")
            expect = step.get("expect_regex")
            ok = r.returncode == 0 and (bool(re.search(expect, r.stdout or "")) if expect else True)
            return DriverStepResult(ok=ok, op=op, detail={"file": out.name, "matched": ok})
        if op == "set_display":
            if step.get("wm_size"):
                sz = str(step["wm_size"])
                if not _WMSIZE_RE.match(sz):
                    return DriverStepResult(ok=False, op=op, reason=f"invalid wm_size: {sz!r}")
                if not self._modified_size:
                    cur_sz = (self._adb_shell("wm", "size").stdout or "")
                    m_sz = re.search(r"Override size:\s*(\d+x\d+)", cur_sz)
                    self._orig_wm_size = m_sz.group(1) if m_sz else None
                    self._modified_size = True
                self._adb_shell("wm", "size", sz)
            if step.get("wm_density") is not None:
                den = int(step["wm_density"])
                if not (80 <= den <= 1000):
                    return DriverStepResult(ok=False, op=op, reason=f"wm_density out of bounds: {den}")
                if not self._modified_density:
                    cur_den = (self._adb_shell("wm", "density").stdout or "")
                    m_den = re.search(r"Override density:\s*(\d+)", cur_den)
                    self._orig_wm_density = m_den.group(1) if m_den else None
                    self._modified_density = True
                self._adb_shell("wm", "density", str(den))
            return DriverStepResult(ok=True, op=op)
        if op == "set_font_scale":
            fs = float(step["scale"])
            if not (0.5 <= fs <= 4.0):
                return DriverStepResult(ok=False, op=op, reason=f"font_scale out of bounds [0.5, 4.0]: {fs}")
            if self._orig_font_scale is None:
                cur = (self._adb_shell("settings", "get", "system", "font_scale").stdout or "").strip()
                self._orig_font_scale = cur if cur and cur != "null" else "1.0"
            r = self._adb_shell("settings", "put", "system", "font_scale", str(fs))
            return DriverStepResult(ok=r.returncode == 0, op=op, detail={"scale": fs})
        if op == "revoke_permission":
            pkg, err = self._check_authorized_pkg(step.get("package_id"))
            if err:
                return DriverStepResult(ok=False, op=op, reason=err)
            perm = str(step.get("permission", ""))
            if not _PERM_RE.match(perm):
                return DriverStepResult(ok=False, op=op, reason=f"invalid permission: {perm!r}")
            r = self._adb_shell("pm", "revoke", pkg, perm)
            return DriverStepResult(ok=r.returncode == 0, op=op)
        if op == "kill_process":
            pkg, err = self._check_authorized_pkg(step.get("package_id"))
            if err:
                return DriverStepResult(ok=False, op=op, reason=err)
            mode = step.get("mode", "am_kill")
            if mode not in ("am_kill", "force_stop"):
                return DriverStepResult(ok=False, op=op, reason=f"invalid kill_process mode: {mode!r}")
            cmd_arg = "force-stop" if mode == "force_stop" else "kill"
            r = self._adb_shell("am", cmd_arg, pkg)
            return DriverStepResult(ok=r.returncode == 0, op=op, detail={"mode": mode})
        if op == "run_jobscheduler":
            pkg, err = self._check_authorized_pkg(step.get("package_id"))
            if err:
                return DriverStepResult(ok=False, op=op, reason=err)
            jid = str(step.get("job_id", ""))
            if not _JOBID_RE.match(jid):
                return DriverStepResult(ok=False, op=op, reason=f"invalid job_id: {jid!r}")
            ns = step.get("namespace")
            if ns is not None:
                if not _PERM_RE.match(str(ns)):
                    return DriverStepResult(ok=False, op=op, reason=f"invalid namespace: {ns!r}")
                r = self._adb_shell("cmd", "jobscheduler", "run", "-f", "-n", str(ns), pkg, jid)
            else:
                r = self._adb_shell("cmd", "jobscheduler", "run", "-f", pkg, jid)
            return DriverStepResult(ok=r.returncode == 0, op=op, detail={"stdout": (r.stdout or "").strip()})
        if op == "assert_log":
            try:
                log_p = self.collect_logs(str(step.get("file", "logcat.txt")))
            except ValueError as e:
                return DriverStepResult(ok=False, op=op, reason=str(e))
            txt = log_p.read_text(errors="replace", encoding="utf-8") if log_p else ""
            rx = re.compile(step["regex"])
            m = rx.search(txt)
            negate = bool(step.get("negate", False))
            ok = (m is None) if negate else (m is not None)
            return DriverStepResult(ok=ok, op=op, detail={"negate": negate, "matched": m.group(0)[:200] if m else None},
                                    reason=None if ok else f"log assertion failed for /{step['regex']}/")
        return DriverStepResult(ok=False, op=op, reason=f"unsupported Android op: {op}")

    def collect_logs(self, name: str = "logcat.txt") -> Path | None:
        p = _safe_evidence_path(self.evidence, name)
        r = self._adb_cmd("logcat", "-d", "-v", "time", timeout=20)
        p.write_text(r.stdout or "", encoding="utf-8", errors="replace", newline="\n")
        return p

    def teardown(self) -> dict[str, Any]:
        restored = []
        interrupt_exc: KeyboardInterrupt | None = None

        if (self._modified_size or self._modified_density) and self.serial:
            ok_size = True
            ok_density = True
            if self._modified_size:
                try:
                    ok_size = (self._adb_shell("wm", "size", self._orig_wm_size or "reset").returncode == 0)
                except KeyboardInterrupt as e:
                    interrupt_exc = interrupt_exc or e
                    ok_size = False
                except Exception:
                    ok_size = False
            if self._modified_density:
                try:
                    ok_density = (self._adb_shell("wm", "density", self._orig_wm_density or "reset").returncode == 0)
                except KeyboardInterrupt as e:
                    interrupt_exc = interrupt_exc or e
                    ok_density = False
                except Exception:
                    ok_density = False
            if ok_size and ok_density:
                restored.append("display")

        if self._orig_font_scale is not None and self.serial:
            try:
                r = self._adb_shell("settings", "put", "system", "font_scale", self._orig_font_scale)
                if r.returncode == 0:
                    restored.append("font_scale")
            except KeyboardInterrupt as e:
                interrupt_exc = interrupt_exc or e
            except Exception:
                pass

        killed_avd = False
        if self._owned_avd_proc is not None:
            if self._owned_serial:
                try:
                    self._adb_cmd("emu", "kill", serial=self._owned_serial, timeout=15)
                except KeyboardInterrupt as e:
                    interrupt_exc = interrupt_exc or e
                except Exception:
                    pass
            try:
                if self._owned_avd_proc.poll() is None:
                    self._owned_avd_proc.terminate()
                    try:
                        self._owned_avd_proc.wait(timeout=5)
                    except Exception:
                        if self._owned_avd_proc.poll() is None:
                            self._owned_avd_proc.kill()
                            self._owned_avd_proc.wait(timeout=5)
                killed_avd = True
            except KeyboardInterrupt as e:
                interrupt_exc = interrupt_exc or e
            except Exception:
                pass

        if interrupt_exc is not None:
            raise interrupt_exc
        return {"restored": restored, "killed_owned_avd": killed_avd}


class IOSSimctlDriver:
    """Capability-gated iOS Simulator driver (`xcrun simctl`)."""

    platform = "ios"

    def __init__(self, evidence_dir: Path, *, run: Callable[..., Any] = subprocess.run):
        self.evidence = evidence_dir
        self.run = run

    def preflight(self) -> dict[str, Any]:
        try:
            r = self.run(["/usr/bin/xcrun", "simctl", "help"], capture_output=True, text=True, timeout=10, encoding="utf-8")
            if r.returncode != 0:
                return {"status": "blocked", "reason": "Xcode.app / xcrun simctl is not installed on this host"}
            return {"status": "blocked", "reason": "iOS Simulator runtime execution is not yet implemented (capability-gated)"}
        except OSError as e:
            return {"status": "blocked", "reason": f"xcrun simctl unavailable: {e}"}

    def prepare_environment(self, env_cfg: dict[str, Any]) -> dict[str, Any]:
        return self.preflight()

    def install_build(self, build: dict[str, Any]) -> dict[str, Any]:
        return self.preflight()

    def launch(self, build: dict[str, Any]) -> dict[str, Any]:
        return self.preflight()

    def dispatch_action(self, step: dict[str, Any]) -> DriverStepResult:
        pf = self.preflight()
        return DriverStepResult(ok=False, op=step.get("op", "unknown"), reason=pf.get("reason"))

    def collect_logs(self, name: str = "ios_sim.log") -> Path | None:
        return None

    def teardown(self) -> dict[str, Any]:
        return {"restored": []}
