"""`atlas qa` per system: android runs on every system, ios only on macOS, a desktop build is refused everywhere."""
import subprocess
from pathlib import Path

import pytest

from atlas_core import platforms, qa_player, runtime_drivers as rd


class FakeDriver:
    platform = "android"

    def preflight(self): return {"status": "ready"}
    def prepare_environment(self, _): return {"status": "ready"}
    def install_build(self, _): return {"status": "installed"}
    def launch(self, _): return {"status": "launched"}
    def dispatch_action(self, step): return rd.DriverStepResult(ok=True, op=step["op"])
    def collect_logs(self, name="runtime.log"): return None
    def teardown(self): return {"restored": []}


def _set_system(monkeypatch, system: str) -> None:
    """What the driver and qa_player ask about this system, both ways they ask."""
    monkeypatch.setattr(platforms, "NAME", system)
    monkeypatch.setattr(platforms, "WINDOWS", system == "windows")


def _mobile_sc_file(tmp_path: Path, platform: str, name: str) -> Path:
    p = tmp_path / f"{name}.yaml"
    p.write_text(f"""schema_version: 1
builds:
  app: {{platform: {platform}, package_id: com.example.app}}
scenarios:
  s:
    platform: {platform}
    build: app
    steps: [{{op: tap, x: 1, y: 1}}]
""")
    return p


# --- which platform runs where ---

@pytest.mark.parametrize("system", ["linux", "windows"])
def test_android_scenario_runs_on_every_system(tmp_path, monkeypatch, system):
    _set_system(monkeypatch, system)
    rec = qa_player.run_scenario(tmp_path / "state", tmp_path, "s",
                                 scenario_file=_mobile_sc_file(tmp_path, "android", f"android_{system}"),
                                 driver_factory=lambda *_: FakeDriver())
    assert rec["verdict"]["technical"] == "passed"
    assert rec["platform"] == "android"


@pytest.mark.parametrize("system", ["linux", "windows"])
def test_ios_scenario_needs_macos(tmp_path, monkeypatch, system):
    _set_system(monkeypatch, system)
    with pytest.raises(qa_player.QAError) as e:
        qa_player.run_scenario(tmp_path / "state", tmp_path, "s",
                               scenario_file=_mobile_sc_file(tmp_path, "ios", f"ios_{system}"),
                               driver_factory=lambda *_: FakeDriver())
    assert e.value.code == "unsupported_system"
    assert "an iOS scenario needs macOS with Xcode" in str(e.value)


@pytest.mark.parametrize("system", ["macos", "linux", "windows"])
def test_desktop_build_is_refused_on_every_system(tmp_path, monkeypatch, system):
    _set_system(monkeypatch, system)
    exe = tmp_path / "app.bin"
    exe.write_bytes(b"x")
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    (cfg / "qa_scenarios.yaml").write_text(f"""schema_version: 1
builds:
  app: {{platform: desktop, executable: {exe}}}
scenarios:
  s:
    build: app
    steps: [{{op: sleep}}]
""")
    with pytest.raises(qa_player.QAError) as e:
        qa_player.run_scenario(tmp_path / "state", cfg, "s")
    assert e.value.code == "approval_required"
    assert "desktop QA is blocked" in str(e.value)


# --- finding adb and the emulator: PATH, then the environment, then the usual place ---

@pytest.mark.parametrize("system,exe", [("macos", "adb"), ("linux", "adb"), ("windows", "adb.exe")])
def test_adb_and_emulator_found_on_the_path(tmp_path, monkeypatch, system, exe):
    _set_system(monkeypatch, system)
    monkeypatch.setattr(rd.shutil, "which", lambda n: f"/found/by-path/{n}")
    ext = exe.removeprefix("adb")
    drv = rd.AndroidAdbDriver(tmp_path / "ev")
    assert drv._adb == f"/found/by-path/adb{ext}"
    assert drv._emulator == f"/found/by-path/emulator{ext}"


@pytest.mark.parametrize("system,exe", [("macos", "adb"), ("linux", "adb"), ("windows", "adb.exe")])
@pytest.mark.parametrize("var", ["ANDROID_HOME", "ANDROID_SDK_ROOT"])
def test_adb_and_emulator_found_through_the_environment(tmp_path, monkeypatch, system, exe, var):
    _set_system(monkeypatch, system)
    monkeypatch.setattr(rd.shutil, "which", lambda n: None)
    sdk = tmp_path / "sdk"
    (sdk / "platform-tools").mkdir(parents=True)
    (sdk / "emulator").mkdir()
    (sdk / "platform-tools" / exe).write_bytes(b"x")
    (sdk / "emulator" / ("emulator.exe" if exe.endswith(".exe") else "emulator")).write_bytes(b"x")
    for other in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        monkeypatch.delenv(other, raising=False)
    monkeypatch.setenv(var, str(sdk))
    drv = rd.AndroidAdbDriver(tmp_path / "ev")
    assert drv._adb == str(sdk / "platform-tools" / exe)
    assert drv._emulator == str(sdk / "emulator" / ("emulator.exe" if exe.endswith(".exe") else "emulator"))


@pytest.mark.parametrize("system", ["macos", "linux", "windows"])
def test_adb_and_emulator_found_in_the_usual_place(tmp_path, monkeypatch, system):
    _set_system(monkeypatch, system)
    monkeypatch.setattr(rd.shutil, "which", lambda n: None)
    monkeypatch.delenv("ANDROID_HOME", raising=False)
    monkeypatch.delenv("ANDROID_SDK_ROOT", raising=False)
    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", lambda: home)
    if system == "windows":
        local = tmp_path / "local"
        monkeypatch.setenv("LOCALAPPDATA", str(local))
        expected = local / "Android" / "Sdk"
    elif system == "linux":
        expected = home / "Android" / "Sdk"
    else:
        expected = home / "Library" / "Android" / "sdk"
    drv = rd.AndroidAdbDriver(tmp_path / "ev")
    suffix = ".exe" if system == "windows" else ""
    assert drv._adb == str(expected / "platform-tools" / f"adb{suffix}")
    assert drv._emulator == str(expected / "emulator" / f"emulator{suffix}")


# --- free memory without the macOS program ---

def test_free_memory_comes_from_platforms_when_vm_stat_is_gone(tmp_path, monkeypatch):
    def no_vm_stat(*a, **k):
        raise FileNotFoundError("/usr/bin/vm_stat")
    monkeypatch.setattr(rd.subprocess, "run", no_vm_stat)
    monkeypatch.setattr(platforms, "memory", lambda: {"total": 8 * 1024**3, "available": 3 * 1024**3})
    assert rd._host_free_ram_gb() == 3.0
    monkeypatch.setattr(platforms, "memory", lambda: {"total": None, "available": None})
    assert rd._host_free_ram_gb() is None


# --- the headless emulator option ---

def test_emulator_gets_no_window_only_on_headless_linux(tmp_path, monkeypatch):
    argvs: list[list[str]] = []

    class FakeProc:
        def poll(self): return None
        def terminate(self): pass
        def wait(self, timeout=None): return 0
        def kill(self): pass

    def run_once() -> list[str]:
        argvs.clear()
        first = {"done": False}

        def fake_run(argv, **kw):
            if "devices" in argv:                       # the port is free once, then the started emulator answers
                body = "" if not first["done"] else "emulator-5554\tdevice\n"
                first["done"] = True
                return subprocess.CompletedProcess(argv, 0, stdout="List of devices attached\n" + body, stderr="")
            if "name" in argv:
                return subprocess.CompletedProcess(argv, 0, stdout="Pixel_8\n", stderr="")
            if "getprop" in argv:
                return subprocess.CompletedProcess(argv, 0, stdout="1\n", stderr="")
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        def fake_popen(argv, **kw):
            argvs.append(argv)
            return FakeProc()

        drv = rd.AndroidAdbDriver(tmp_path / "ev", avd_name="Pixel_8", run=fake_run,
                                  popen=fake_popen, sleep=lambda s: None)
        assert drv.prepare_environment({})["status"] == "ready"
        return argvs[-1]

    monkeypatch.setattr(platforms, "NAME", "linux")
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    assert "-no-window" in run_once()
    monkeypatch.setenv("DISPLAY", ":0")
    assert "-no-window" not in run_once()
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    assert "-no-window" not in run_once()
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setattr(platforms, "NAME", "macos")
    assert "-no-window" not in run_once()
    monkeypatch.setattr(platforms, "NAME", "windows")
    assert "-no-window" not in run_once()
