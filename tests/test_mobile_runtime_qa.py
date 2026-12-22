"""Checks and negative controls for mobile verify_loop, runtime_drivers, and qa_review."""
import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from atlas_core import qa_player, qa_review, runtime_drivers as rd, verify_loop as vl


def _make_valid_png(path: Path, width: int = 2, height: int = 2):
    """Create a real minimal PNG with valid IHDR, zlib-compressed IDAT, and IEND chunks."""
    import struct, zlib

    def _chunk(ctype: bytes, payload: bytes) -> bytes:
        return struct.pack(">I", len(payload)) + ctype + payload + struct.pack(">I", zlib.crc32(ctype + payload) & 0xFFFFFFFF)

    ihdr = _chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
    raw_scanlines = b"".join(b"\x00" + (b"\xff\x00\x00" * width) for _ in range(height))
    idat = _chunk(b"IDAT", zlib.compress(raw_scanlines))
    iend = _chunk(b"IEND", b"")
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + ihdr + idat + iend)


# --- NC1: Known Flutter test failure ---
def test_nc1_flutter_test_failure_detected(tmp_path):
    ndjson = "\n".join([
        json.dumps({"type": "testStart", "test": {"id": 1, "name": "loading test/a_test.dart"}}),
        json.dumps({"type": "testStart", "test": {"id": 2, "name": "queue skips the intro on item 9"}}),
        json.dumps({"type": "error", "testID": 2, "error": "Expected: <3>\n  Actual: <4>"}),
        json.dumps({"type": "testDone", "testID": 2, "result": "failure", "hidden": False}),
    ])
    def fake_run(argv, **kw):
        return subprocess.CompletedProcess(argv, 1, stdout=ndjson, stderr="")

    prof = {"steps": [{"id": "test", "argv": ["flutter", "test", "--machine"], "cwd": "{project}", "parser": "flutter_test"}]}
    res = vl.run_profile(prof, str(tmp_path), tmp_path / "ev", runner=fake_run)
    assert res["status"] == "tests_failed"
    assert res["steps"][0]["counts"]["failed"] == 1
    assert "item 9" in res["steps"][0]["failures"][0]["test"]


# --- NC2: Deliberately introduced UI overflow in Flutter test & Android logcat ---
def test_nc2_ui_overflow_detected_in_test_and_logcat(tmp_path):
    ndjson = "\n".join([
        json.dumps({"type": "testStart", "test": {"id": 1, "name": "bar fits at 2x"}}),
        json.dumps({"type": "error", "testID": 1, "error": "A RenderFlex overflowed by 42 pixels on the right."}),
        json.dumps({"type": "testDone", "testID": 1, "result": "error", "hidden": False}),
    ])
    res = vl.evaluate_flutter_test(ndjson, 1)
    assert res["status"] == "tests_failed"
    assert "RenderFlex overflowed" in res["failures"][0]["message"]

    # Android logcat negative assertion (negate=True fails when overflow appears)
    def fake_adb(argv, **kw):
        if "logcat" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout="I/flutter: A RenderFlex overflowed by 18 pixels\n", stderr="")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    drv = rd.AndroidAdbDriver(tmp_path, serial="emulator-5554", run=fake_adb)
    r = drv.dispatch_action({"op": "assert_log", "regex": "RenderFlex overflowed", "negate": True})
    assert r.ok is False


# --- NC3: Missing / nonfunctional UI interaction ---
def test_nc3_missing_ui_interaction_fails_scenario(tmp_path):
    class FakeDriver:
        platform = "android"
        def preflight(self): return {"status": "ready"}
        def prepare_environment(self, _): return {"status": "ready"}
        def install_build(self, _): return {"status": "installed"}
        def launch(self, _): return {"status": "launched"}
        def dispatch_action(self, step):
            if step["op"] == "assert_log":
                return rd.DriverStepResult(ok=False, op="assert_log", reason="expected state change never logged")
            return rd.DriverStepResult(ok=True, op=step["op"])
        def collect_logs(self, name="runtime.log"): return None
        def teardown(self): return {"restored": []}

    sc_file = tmp_path / "scenarios.yaml"
    sc_file.write_text("""schema_version: 1
builds:
  app: {platform: android, package_id: com.example.app}
scenarios:
  tap_noop:
    platform: android
    build: app
    steps:
      - {op: tap, x: 100, y: 200}
      - {op: assert_log, regex: "PLAYING"}
""")
    res = qa_player.run_scenario(tmp_path, tmp_path, "tap_noop", scenario_file=sc_file,
                                 driver_factory=lambda *_: FakeDriver())
    assert res["verdict"]["player_behaviour"] == "failed"


# --- NC4: Runtime exception in logcat / analyze ---
def test_nc4_runtime_exception_detected(tmp_path):
    def fake_adb(argv, **kw):
        if "logcat" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout="E/flutter: Bad state: PlayerProvider disposed\n", stderr="")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
    drv = rd.AndroidAdbDriver(tmp_path, serial="emulator-5554", run=fake_adb)
    r = drv.dispatch_action({"op": "assert_log", "regex": "Bad state:|EXCEPTION CAUGHT", "negate": True})
    assert r.ok is False


# --- NC5: Missing or corrupted screenshot ---
def test_nc5_missing_or_corrupted_screenshot_flagged(tmp_path):
    assert rd.verify_screenshot(tmp_path / "missing.png")["ok"] is False
    bad = tmp_path / "corrupt.png"
    bad.write_bytes(b"NOT_A_PNG" * 20)
    chk = rd.verify_screenshot(bad)
    assert chk["ok"] is False and "invalid PNG" in chk["reason"]

    # qa_review packet catches corrupted screenshot
    _make_valid_png(tmp_path / "good.png")
    pkt = qa_review.packet({"evidence_dir": str(tmp_path), "trace": [], "state_lines": []}, "A")
    assert pkt["screenshot_integrity"]["ok"] is False
    assert pkt["screenshot_integrity"]["checked"] == 2
    assert len(pkt["screenshot_integrity"]["failures"]) == 1


# --- NC6: Unavailable emulator / simulator ---
def test_nc6_unavailable_ios_and_missing_avd_return_blocked(tmp_path):
    ios = rd.IOSSimctlDriver(tmp_path, run=lambda *a, **k: subprocess.CompletedProcess(a[0], 1, "", "simctl not found"))
    assert ios.preflight()["status"] == "blocked"

    def fake_adb(argv, **kw):
        if "devices" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout="List of devices attached\n\n", stderr="")
        if "-list-avds" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout="Pixel_8\n", stderr="")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    with patch.object(Path, "exists", return_value=True):
        and_drv = rd.AndroidAdbDriver(tmp_path, avd_name="NonExistent_AVD", min_free_ram_gb=0.0, run=fake_adb)
        pf = and_drv.preflight()
    assert pf["status"] == "blocked" and "NonExistent_AVD" in pf["reason"]


# --- NC7: Verification timeout ---
def test_nc7_verification_timeout_never_passes(tmp_path):
    def fake_run(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 1)
    r = vl.run_profile({"steps": [{"id": "slow", "argv": ["flutter", "test"], "parser": "flutter_test", "timeout_s": 1}]},
                       str(tmp_path), tmp_path / "ev", runner=fake_run)
    assert r["status"] == "not_run"
    assert r["steps"][0]["timed_out"] is True


# --- NC8: Failed repair exhausting attempts + test-integrity guard ---
def test_nc8_repair_exhausted_and_test_integrity_guard(tmp_path):
    # 1. Exhausted repairs
    tfile = tmp_path / "test" / "sample_test.dart"
    tfile.parent.mkdir(parents=True)
    tfile.write_text("void main() { test('ok', () {}); }\n")

    prof = {"test_globs": ["test/**/*_test.dart"], "steps": [{"id": "t", "argv": ["x"], "parser": "exit_code"}]}
    rec = vl.run_loop(
        tmp_path / "state", agent="example-app-engineer", task="fix bug",
        cwd=str(tmp_path), project_id="p", project_root=str(tmp_path), profile_id="flutter-verify",
        profile=prof, max_repairs=1,
        run_fn=lambda *a, **k: {"job_id": "j1", "status": "succeeded", "provider": "pi-local",
                                "observed_model": "example-local", "model_verification": "reported by Pi"},
        verify_fn=lambda *a, **k: {"status": "tests_failed", "steps": [{"id": "t", "status": "tests_failed", "failures": [{"test": "a", "message": "bad"}]}]},
    )
    assert rec["stop_reason"] == "repairs_exhausted"
    assert rec["verdict"]["profile_passed"] is False
    assert rec["attempts"][0]["observed_model"] == "example-local"

    # 2. Worker weakens tests by adding skip: true -> blocked by test_integrity_violation
    def cheating_worker(*a, **k):
        tfile.write_text("void main() { test('ok', () {}, skip: true); }\n")
        return {"job_id": "j2", "status": "succeeded", "provider": "pi-local", "observed_model": "example-local"}

    rec2 = vl.run_loop(
        tmp_path / "state2", agent="example-app-engineer", task="fix bug",
        cwd=str(tmp_path), project_id="p", project_root=str(tmp_path), profile_id="flutter-verify",
        profile=prof, max_repairs=1, run_fn=cheating_worker,
        verify_fn=lambda *a, **k: {"status": "passed", "steps": [{"id": "t", "status": "passed"}]},
    )
    assert rec2["stop_reason"] == "test_integrity_violation"
    assert rec2["verdict"]["profile_passed"] is False


# --- Visual review gating when multimodal is unverified ---
def test_visual_review_blocks_when_unverified(tmp_path):
    ev = tmp_path / "ev"
    ev.mkdir()
    _make_valid_png(ev / "screen.png")
    with patch.object(qa_player, "run_scenario", return_value={
        "run_id": "qa_1", "evidence_dir": str(ev), "trace": [], "state_lines": [],
        "verdict": {"technical": "passed", "player_behaviour": "passed", "visual": "pending_review", "owner_acceptance": "not_claimed"},
    }):
        out = qa_review.run_review(
            tmp_path, tmp_path, scenario_id="s", builds={"A": "b1"}, criterion="check",
            review_root=tmp_path / "rev", agent="example-app-tester",
            run_fn=lambda *a, **k: pytest.fail("should not invoke agent when visual route unverified"),
            inspect_images=True, visual_route_verified=False,
        )
    assert out["results"][0]["agent_verdict"]["visual"] == "blocked"


# --- Additional test-integrity negative controls (Items 6 & 7) ---
def test_nc9_weakened_assertions_and_swallowed_exceptions_blocked(tmp_path):
    tfile = tmp_path / "test" / "widget_test.dart"
    tfile.parent.mkdir(parents=True)
    orig = "void main() { testWidgets('x', (t) async { expect(1 + 1, 2); }); }\n"
    tfile.write_text(orig)
    prof = {"test_globs": ["test/**/*_test.dart"], "steps": [{"id": "t", "argv": ["x"], "parser": "exit_code"}]}

    # 1. Weakened assertion: replaced real expect with expect(true, isTrue)
    def weaken_worker(*a, **k):
        tfile.write_text("void main() { testWidgets('x', (t) async { expect(true, isTrue); }); }\n")
        return {"job_id": "j_w", "status": "succeeded", "provider": "pi-local", "observed_model": "example-local"}

    rec1 = vl.run_loop(
        tmp_path / "s1", agent="example-app-engineer", task="fix", cwd=str(tmp_path),
        project_id="p", project_root=str(tmp_path), profile_id="flutter-verify",
        profile=prof, max_repairs=1, run_fn=weaken_worker,
        verify_fn=lambda *a, **k: {"status": "passed", "steps": [{"id": "t", "status": "passed"}]},
    )
    assert rec1["stop_reason"] == "test_integrity_violation"
    assert rec1["attempts"][0]["test_integrity"]["added_tautological_assertions"] >= 1

    # 2. Dropped assertion count
    tfile.write_text(orig)
    def drop_worker(*a, **k):
        tfile.write_text("void main() { testWidgets('x', (t) async {}); }\n")
        return {"job_id": "j_d", "status": "succeeded", "provider": "pi-local", "observed_model": "example-local"}

    rec2 = vl.run_loop(
        tmp_path / "s2", agent="example-app-engineer", task="fix", cwd=str(tmp_path),
        project_id="p", project_root=str(tmp_path), profile_id="flutter-verify",
        profile=prof, max_repairs=1, run_fn=drop_worker,
        verify_fn=lambda *a, **k: {"status": "passed", "steps": [{"id": "t", "status": "passed"}]},
    )
    assert rec2["stop_reason"] == "test_integrity_violation"
    assert rec2["attempts"][0]["test_integrity"]["dropped_assertions"] >= 1

    # 3. Swallowed exception (empty catch or empty FlutterError.onError)
    tfile.write_text(orig)
    def swallow_worker(*a, **k):
        tfile.write_text("void main() { testWidgets('x', (t) async { FlutterError.onError = (e) {}; expect(1 + 1, 2); }); }\n")
        return {"job_id": "j_sw", "status": "succeeded", "provider": "pi-local", "observed_model": "example-local"}

    rec3 = vl.run_loop(
        tmp_path / "s3", agent="example-app-engineer", task="fix", cwd=str(tmp_path),
        project_id="p", project_root=str(tmp_path), profile_id="flutter-verify",
        profile=prof, max_repairs=1, run_fn=swallow_worker,
        verify_fn=lambda *a, **k: {"status": "passed", "steps": [{"id": "t", "status": "passed"}]},
    )
    assert rec3["stop_reason"] == "test_integrity_violation"
    assert rec3["attempts"][0]["test_integrity"]["added_swallowed_exceptions"] >= 1


def test_nc10_falsely_successful_test_output_never_passes():
    # Spoofed plain-text pass with rc=0 but no NDJSON testDone events
    r1 = vl.evaluate_flutter_test("00:01 +5: All tests passed!\n", rc=0)
    assert r1["status"] == "not_run"

    # NDJSON testDone success=true but suite done event reports success=false with rc=0
    ndjson = "\n".join([
        json.dumps({"type": "testStart", "test": {"id": 1, "name": "a"}}),
        json.dumps({"type": "testDone", "testID": 1, "result": "success", "hidden": False}),
        json.dumps({"type": "done", "success": False}),
    ])
    r2 = vl.evaluate_flutter_test(ndjson, rc=0)
    assert r2["status"] == "tests_failed"

    # 0 executed tests with rc=0
    r3 = vl.evaluate_flutter_test(json.dumps({"type": "done", "success": True}), rc=0)
    assert r3["status"] == "not_run"


def test_deterministic_cleanup_on_failure_timeout_and_cancel(tmp_path):
    events = []

    class OrderedDriver:
        platform = "android"
        def preflight(self): return {"status": "ready"}
        def prepare_environment(self, _): return {"status": "ready"}
        def install_build(self, _): return {"status": "installed"}
        def launch(self, _): return {"status": "launched"}
        def dispatch_action(self, step):
            if step["op"] == "raise_timeout":
                raise subprocess.TimeoutExpired(["adb"], 5)
            if step["op"] == "raise_cancel":
                raise KeyboardInterrupt()
            return rd.DriverStepResult(ok=False, op=step["op"], reason="boom")
        def collect_logs(self, name="runtime.log"):
            events.append("collect_logs")
            p = tmp_path / name
            p.write_text("log")
            return p
        def teardown(self):
            events.append("teardown")
            return {"restored": ["display", "font_scale"], "killed_owned_avd": False}

    sc_file = tmp_path / "sc.yaml"
    sc_file.write_text("""schema_version: 1
builds:
  app: {platform: android, package_id: com.example.app}
scenarios:
  fail_abort:
    platform: android
    build: app
    steps: [{op: tap, x: 1, y: 1, abort_on_fail: true}]
  timeout_sc:
    platform: android
    build: app
    steps: [{op: raise_timeout}]
  cancel_sc:
    platform: android
    build: app
    steps: [{op: raise_cancel}]
""")

    events.clear()
    r_fail = qa_player.run_scenario(tmp_path / "s_fail", tmp_path, "fail_abort", scenario_file=sc_file, driver_factory=lambda *_: OrderedDriver())
    assert r_fail["stop_reason"] == "step_0_failed"
    assert events == ["collect_logs", "teardown"]

    events.clear()
    r_to = qa_player.run_scenario(tmp_path / "s_to", tmp_path, "timeout_sc", scenario_file=sc_file, driver_factory=lambda *_: OrderedDriver())
    assert r_to["stop_reason"] == "timeout" and r_to["verdict"]["technical"] == "failed"
    assert events == ["collect_logs", "teardown"]

    events.clear()
    with pytest.raises(KeyboardInterrupt):
        qa_player.run_scenario(tmp_path / "s_can", tmp_path, "cancel_sc", scenario_file=sc_file, driver_factory=lambda *_: OrderedDriver())
    assert events == ["collect_logs", "teardown"]

    # AndroidAdbDriver.teardown never kills non-owned devices and tolerates adb errors
    calls = []
    def flaky_adb(argv, **kw):
        calls.append(argv)
        if "density" in argv:
            raise subprocess.TimeoutExpired(argv, 30)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
    drv = rd.AndroidAdbDriver(tmp_path / "drv", serial="emulator-5554", run=flaky_adb)
    drv._modified_size = True
    drv._modified_density = True
    drv._orig_font_scale = "1.0"
    td = drv.teardown()
    assert td["killed_owned_avd"] is False
    assert "font_scale" in td["restored"]
    assert not any("emu" in c and "kill" in c for c in calls)


# --- Regression tests ---
def test_adb_validation_path_containment_and_pkg_binding(tmp_path):
    # 1. Invalid inputs / path traversal rejected
    drv = rd.AndroidAdbDriver(tmp_path, serial="emulator-5554", run=lambda argv, **kw: subprocess.CompletedProcess(argv, 0, stdout="", stderr=""))
    drv._target_package = "com.example.app"

    assert drv.dispatch_action({"op": "screenshot", "name": "../escape"}).ok is False
    assert drv.dispatch_action({"op": "assert_log", "file": "/tmp/evil.log", "regex": "x"}).ok is False
    assert drv.dispatch_action({"op": "type", "text": "hello\nrm -rf /"}).ok is False
    assert drv.dispatch_action({"op": "dumpsys", "service": "activity;reboot"}).ok is False
    assert drv.dispatch_action({"op": "set_display", "wm_size": "720x1280;id"}).ok is False
    # Package binding enforced
    assert drv.dispatch_action({"op": "kill_process", "package_id": "com.other.app"}).ok is False
    assert drv.dispatch_action({"op": "revoke_permission", "package_id": "com.other.app", "permission": "android.permission.CAMERA"}).ok is False

    # 2. Remote-shell quoting wraps text payload safely
    seen = []
    drv2 = rd.AndroidAdbDriver(tmp_path, serial="emulator-5554", run=lambda argv, **kw: seen.append(argv) or subprocess.CompletedProcess(argv, 0, stdout="", stderr=""))
    r = drv2.dispatch_action({"op": "type", "text": "a;rm -rf"})
    assert r.ok is True
    assert "'a;rm%s-rf'" in seen[-1]


def test_ownership_and_interrupt_in_collect_logs(tmp_path):
    # Missing requested serial blocks cleanly
    def fake_adb_devices(argv, **kw):
        return subprocess.CompletedProcess(argv, 0, stdout="List of devices attached\nemulator-5554\tdevice\n", stderr="")
    with patch.object(Path, "exists", return_value=True):
        drv = rd.AndroidAdbDriver(tmp_path, serial="emulator-9999", min_free_ram_gb=0.0, run=fake_adb_devices)
        assert drv.preflight()["status"] == "blocked"

    # KeyboardInterrupt inside collect_logs must STILL run teardown and write qa_run.json
    events = []
    class InterruptLogDriver:
        platform = "android"
        def preflight(self): return {"status": "ready"}
        def prepare_environment(self, _): return {"status": "ready"}
        def install_build(self, _): return {"status": "installed"}
        def launch(self, _): return {"status": "launched"}
        def dispatch_action(self, step): return rd.DriverStepResult(ok=True, op=step["op"])
        def collect_logs(self, name="runtime.log"):
            events.append("collect_logs")
            raise KeyboardInterrupt()
        def teardown(self):
            events.append("teardown")
            return {"restored": ["display"], "killed_owned_avd": False}

    sc_file = tmp_path / "sc.yaml"
    sc_file.write_text("schema_version: 1\nbuilds:\n  app: {platform: android, package_id: com.example.app}\nscenarios:\n  s:\n    platform: android\n    build: app\n    steps: [{op: sleep, seconds: 0}]\n")
    with pytest.raises(KeyboardInterrupt):
        qa_player.run_scenario(tmp_path / "st", tmp_path, "s", scenario_file=sc_file, driver_factory=lambda *_: InterruptLogDriver())
    assert events == ["collect_logs", "teardown"]
    assert list((tmp_path / "st" / "qa").glob("*/qa_run.json"))


def test_flutter_junit_and_visual_fail_closed(tmp_path):
    # All-skipped Flutter tests must NOT pass
    nd_skip = "\n".join([
        json.dumps({"type": "testStart", "test": {"id": 1, "name": "skipped test"}}),
        json.dumps({"type": "testDone", "testID": 1, "result": "success", "skipped": True, "hidden": False}),
        json.dumps({"type": "done", "success": True}),
    ])
    assert vl.evaluate_flutter_test(nd_skip, 0)["status"] == "not_run"

    # Missing terminal done event must NOT pass
    nd_nodone = "\n".join([
        json.dumps({"type": "testStart", "test": {"id": 1, "name": "ok"}}),
        json.dumps({"type": "testDone", "testID": 1, "result": "success", "hidden": False}),
    ])
    assert vl.evaluate_flutter_test(nd_nodone, 0)["status"] == "not_run"

    # JUnit leaf <failure> preserved & stale/all-skipped XML rejected
    jdir = tmp_path / "junit"
    jdir.mkdir()
    xml_p = jdir / "TEST-a.xml"
    xml_p.write_text('<testsuite tests="1" failures="1" errors="0" skipped="0"><testcase classname="A" name="b"><failure message="boom"/></testcase></testsuite>')
    parsed = vl.parse_junit_xml(jdir)
    assert parsed["failures"][0]["message"] == "boom"

    import os
    os.utime(xml_p, (1000, 1000))
    with pytest.raises(vl.VerifyError):
        vl.parse_junit_xml(jdir, min_mtime=2000.0)

    # qa_review fail-closed when visual_route_verified omitted or 0 screenshots exist
    ev = tmp_path / "ev_empty"
    ev.mkdir()
    with patch.object(qa_player, "run_scenario", return_value={
        "run_id": "qa_2", "evidence_dir": str(ev), "trace": [], "state_lines": [],
        "verdict": {"technical": "passed", "player_behaviour": "passed", "visual": "pending_review", "owner_acceptance": "not_claimed"},
    }):
        out = qa_review.run_review(
            tmp_path, tmp_path, scenario_id="s", builds={"A": "b1"}, criterion="check",
            review_root=tmp_path / "rev2", agent="example-app-tester",
            run_fn=lambda *a, **k: pytest.fail("must block when screenshots missing even if route verified"),
            inspect_images=True, visual_route_verified=True,
        )
    assert out["results"][0]["agent_verdict"]["visual"] == "blocked"

    # iOS driver always returns blocked while unimplemented
    ios = rd.IOSSimctlDriver(tmp_path, run=lambda *a, **k: subprocess.CompletedProcess(a[0], 0, "ok", ""))
    assert ios.preflight()["status"] == "blocked"


def test_final_polish_edge_cases(tmp_path):
    # 1. Trailing newline in package_id rejected; unset _target_package rejects kill_process; unknown mode rejected
    drv = rd.AndroidAdbDriver(tmp_path, serial="emulator-5554", run=lambda argv, **kw: subprocess.CompletedProcess(argv, 0, stdout="", stderr=""))
    assert drv.launch({"package_id": "com.example.app\n"})["status"] == "failed"
    assert drv.dispatch_action({"op": "kill_process", "package_id": "com.example.app"}).ok is False  # unset _target_package
    drv._target_package = "com.example.app"
    assert drv.dispatch_action({"op": "kill_process", "package_id": "com.example.app", "mode": "bogus"}).ok is False

    # 2. In-directory symlink blocked by _safe_evidence_path
    ev = tmp_path / "ev_sym"
    ev.mkdir()
    real_f = ev / "real.png"
    real_f.write_bytes(b"orig")
    (ev / "link.png").symlink_to(real_f)
    with pytest.raises(ValueError):
        rd._safe_evidence_path(ev, "link", suffix=".png")

    # 3. PNG with wrong decompressed IDAT scanline length rejected
    import struct, zlib
    def _chunk(ctype: bytes, payload: bytes) -> bytes:
        return struct.pack(">I", len(payload)) + ctype + payload + struct.pack(">I", zlib.crc32(ctype + payload) & 0xFFFFFFFF)
    bad_png = tmp_path / "bad_scan.png"
    bad_png.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", struct.pack(">IIBBBBB", 10, 10, 8, 2, 0, 0, 0))
        + _chunk(b"IDAT", zlib.compress(b"\x00\x01"))
        + _chunk(b"IEND", b"")
    )
    assert rd.verify_screenshot(bad_png)["ok"] is False

    # 4. Separate size/density restoration (only size modified -> density untouched)
    seen = []
    drv2 = rd.AndroidAdbDriver(tmp_path / "d2", serial="emulator-5554", run=lambda a, **k: seen.append(a) or subprocess.CompletedProcess(a, 0, stdout="", stderr=""))
    assert drv2.dispatch_action({"op": "set_display", "wm_size": "720x1280"}).ok is True
    drv2.teardown()
    assert any("size" in c for c in seen)
    assert not any("density" in c and "reset" in c for c in seen)

    # 5. evaluate_flutter_test strict done.success is True
    nd_str_done = "\n".join([
        json.dumps({"type": "testStart", "test": {"id": 1, "name": "ok"}}),
        json.dumps({"type": "testDone", "testID": 1, "result": "success", "hidden": False}),
        json.dumps({"type": "done", "success": "false"}),
    ])
    assert vl.evaluate_flutter_test(nd_str_done, 0)["status"] in ("not_run", "tests_failed")


def test_avd_port_exhaustion_install_binding_and_interrupt_teardown(tmp_path):
    # 1. Port exhaustion (all 5554..5584 occupied) blocks without claiming emulator-5554
    occupied = "\n".join(f"emulator-{p}\tdevice" for p in range(5554, 5586, 2))
    drv = rd.AndroidAdbDriver(
        tmp_path, avd_name="Medium_Phone_API_37.0",
        run=lambda a, **k: subprocess.CompletedProcess(a, 0, stdout=f"List of devices attached\n{occupied}\n", stderr=""),
        popen=lambda *a, **k: pytest.fail("must not spawn emulator when all ports occupied"),
    )
    pf_env = drv.prepare_environment({})
    assert pf_env["status"] == "blocked" and "no free Android emulator console port" in pf_env["reason"]

    # 2. Mismatched or omitted package_id on bound driver blocks BEFORE calling adb install
    apk = tmp_path / "app.apk"
    apk.write_bytes(b"apk")
    drv_inst = rd.AndroidAdbDriver(
        tmp_path, serial="emulator-5554", target_package="com.auth.app",
        run=lambda a, **k: pytest.fail("adb install must not be called on mismatched/missing package_id"),
    )
    assert drv_inst.install_build({"apk_path": str(apk), "package_id": "com.other.app"})["status"] == "failed"
    assert drv_inst.install_build({"apk_path": str(apk)})["status"] == "failed"
    assert drv_inst.install_build({"apk_path": str(apk), "package_id": ""})["status"] == "failed"
    assert drv_inst._target_package == "com.auth.app"

    # 3. KeyboardInterrupt during wm size restore still runs density restore, font_scale restore, and kills owned AVD
    calls = []
    class FakeProc:
        def __init__(self): self.killed = False
        def poll(self): return None if not self.killed else 0
        def terminate(self): self.killed = True
        def wait(self, timeout=None): return 0
        def kill(self): self.killed = True

    def intr_adb(argv, **kw):
        calls.append(argv)
        if "size" in argv:
            raise KeyboardInterrupt()
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    drv_td = rd.AndroidAdbDriver(tmp_path, serial="emulator-5554", run=intr_adb)
    drv_td._modified_size = True
    drv_td._modified_density = True
    drv_td._orig_font_scale = "1.0"
    drv_td._owned_serial = "emulator-5554"
    proc = FakeProc()
    drv_td._owned_avd_proc = proc
    with pytest.raises(KeyboardInterrupt):
        drv_td.teardown()
    assert any("density" in c for c in calls)
    assert any("font_scale" in c for c in calls)
    assert any("emu" in c and "kill" in c for c in calls)
    assert proc.killed is True
