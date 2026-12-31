"""Tests for core/atlas_core/sched/resources.py, from its specification; values worked out by hand."""
import os
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from atlas_core import coordination as coord
from atlas_core.sched import resources as r

CLASSES = ["light", "local_llm", "build", "gpu_exclusive"]
WAIT = "waiting for steady conditions"
S = r.settings(None)
W300 = {"only_when_idle_seconds": 300}

def good(**over):
    """A reading with everything fine; override fields to make it bad."""
    base = dict(at=0.0, pressure=1, memory_free=90.0, load_per_core=0.1,
                gpu=0.0, disk_free_gb=500.0, idle_seconds=1_000_000.0)
    base.update(over)
    return r.Reading(**base)

def test_reading_is_frozen():
    with pytest.raises(Exception):
        good().pressure = 2

def test_defaults_match_schema():
    assert r.DEFAULTS == {
        "min_free_disk_gb": 20, "max_gpu_percent": 30, "idle_seconds": 600, "steady_seconds": 10,
        "min_memory_free_percent": {"light": 5, "local_llm": 8, "build": 20, "gpu_exclusive": 25},
        "max_load_per_core": {"light": 4, "local_llm": 2, "build": 1, "gpu_exclusive": 1}}

def test_settings_overrides_and_merges_nested():
    assert r.settings(None) == r.DEFAULTS and r.settings({}) == r.DEFAULTS
    s = r.settings({"min_free_disk_gb": 50, "max_load_per_core": {"build": 0.5}})
    assert s["min_free_disk_gb"] == 50 and s["max_load_per_core"]["build"] == 0.5
    assert s["max_load_per_core"]["light"] == 4 and s["steady_seconds"] == 10

def test_settings_never_mutates_defaults():
    s = r.settings({"min_free_disk_gb": 1, "min_memory_free_percent": {"light": 0}})
    assert s["min_memory_free_percent"]["light"] == 0
    assert r.DEFAULTS["min_free_disk_gb"] == 20 and r.DEFAULTS["min_memory_free_percent"]["light"] == 5

OUT = {
    "kern.memorystatus_vm_pressure_level": "2\n", "kern.memorystatus_level": "37\n",
    "IOAccelerator": '  "Device Utilization %" = 7\n  "Device Utilization %" = 43\n',
    "IOHIDSystem": '  "HIDIdleTime" =  15000000000\n',
}
VALUED = ("pressure", "memory_free", "gpu", "idle_seconds")

@pytest.fixture
def fake_system(monkeypatch):
    calls, fail, out = [], {}, dict(OUT)
    def run(argv, **kw):
        calls.append((argv, kw))
        key = next(k for k in out if k in argv)
        if fail.get(key) == "raise":
            raise OSError("command failed")
        if fail.get(key) == "rc":
            return subprocess.CompletedProcess(argv, 1, "", "boom")
        return subprocess.CompletedProcess(argv, 0, out[key], "")
    monkeypatch.setattr("atlas_core.platforms.NAME", "macos")          # its answers are those of macOS
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(shutil, "disk_usage", lambda p: SimpleNamespace(free=123_000_000_000))
    monkeypatch.setattr(os, "getloadavg", lambda: (8.0, 4.0, 2.0))
    monkeypatch.setattr(os, "cpu_count", lambda: 4)
    return SimpleNamespace(calls=calls, fail=fail, out=out)

def test_read_parses_every_value_and_runs_commands_safely(fake_system, tmp_path):
    rd = r.read(tmp_path, 1234.5)
    assert (rd.at, rd.pressure, rd.memory_free, rd.load_per_core) == (1234.5, 2, 37.0, 2.0)
    assert (rd.gpu, rd.disk_free_gb, rd.idle_seconds) == (43.0, 123.0, 15.0)
    assert len(fake_system.calls) == 4
    for argv, kw in fake_system.calls:
        assert isinstance(argv, list) and kw.get("timeout") == 5 and not kw.get("shell")

@pytest.mark.parametrize("key,field,mode", [
    ("kern.memorystatus_vm_pressure_level", "pressure", "raise"),
    ("kern.memorystatus_level", "memory_free", "raise"),
    ("IOAccelerator", "gpu", "raise"), ("IOHIDSystem", "idle_seconds", "raise"),
    ("IOAccelerator", "gpu", "rc"),
    ("kern.memorystatus_vm_pressure_level", "pressure", "bad"),
    ("IOAccelerator", "gpu", "bad"), ("IOHIDSystem", "idle_seconds", "bad")])
def test_read_bad_value_nulls_only_that_value(fake_system, tmp_path, key, field, mode):
    if mode == "bad":
        fake_system.out[key] = "not a number"
    else:
        fake_system.fail[key] = mode
    rd = r.read(tmp_path, 0.0)
    assert getattr(rd, field) is None
    assert all(getattr(rd, f) is not None for f in VALUED if f != field)

def test_read_load_and_disk_failures_null_only_themselves(fake_system, tmp_path, monkeypatch):
    def fail(*a): raise OSError("gone")
    monkeypatch.setattr(os, "getloadavg", fail)
    monkeypatch.setattr(shutil, "disk_usage", fail)
    rd = r.read(tmp_path, 0.0)
    assert rd.load_per_core is None and rd.disk_free_gb is None
    assert rd.pressure == 2 and rd.gpu == 43.0

def test_all_good_gives_no_blockers():
    assert r.blockers("gpu_exclusive", good(), S) == []

def test_blockers_unknown_class_raises_value_error():
    with pytest.raises(ValueError):
        r.blockers("medium", good(), S)

@pytest.mark.parametrize("level,cls,blocked", [
    (None, "light", False), (None, "build", True), (2, "light", False), (2, "local_llm", True),
    (2, "build", True), (2, "gpu_exclusive", True), (4, "light", True), (4, "build", True)])
def test_pressure_rules(level, cls, blocked):
    assert bool(r.blockers(cls, good(pressure=level), S)) is blocked

@pytest.mark.parametrize("cls,mem,blocked", [
    ("light", None, False), ("local_llm", None, False), ("build", None, True), ("gpu_exclusive", None, True),
    ("light", 4.9, True), ("light", 5.0, False), ("local_llm", 7.9, True),
    ("build", 20.0, False), ("gpu_exclusive", 24.9, True)])
def test_memory_rules(cls, mem, blocked):
    assert bool(r.blockers(cls, good(memory_free=mem), S)) is blocked

@pytest.mark.parametrize("cls,load,blocked", [
    ("light", 4.0, False), ("light", 4.1, True), ("build", 1.0, False),
    ("build", 1.1, True), ("build", None, False)])
def test_load_rules(cls, load, blocked):
    assert bool(r.blockers(cls, good(load_per_core=load), S)) is blocked

@pytest.mark.parametrize("cls", CLASSES)
@pytest.mark.parametrize("disk,blocked", [(None, True), (19.9, True), (20.0, False)])
def test_disk_rules(cls, disk, blocked):
    assert bool(r.blockers(cls, good(disk_free_gb=disk), S)) is blocked

@pytest.mark.parametrize("cls,gpu,blocked", [
    ("gpu_exclusive", None, True), ("gpu_exclusive", 30.1, True), ("gpu_exclusive", 30.0, False),
    ("light", None, False), ("build", None, False), ("build", 99.0, False)])
def test_gpu_rules(cls, gpu, blocked):
    assert bool(r.blockers(cls, good(gpu=gpu), S)) is blocked

@pytest.mark.parametrize("cls,idle,wants,blocked", [
    ("build", None, None, True), ("build", 599.0, None, True), ("build", 600.0, None, False),
    ("gpu_exclusive", None, None, True), ("gpu_exclusive", 600.0, None, False), ("light", None, None, False),
    ("light", 299.0, W300, True), ("light", None, W300, True), ("light", 300.0, W300, False),
    ("build", 800.0, {"only_when_idle_seconds": 1000}, True), ("build", 1000.0, {"only_when_idle_seconds": 1000}, False)])
def test_idle_rules(cls, idle, wants, blocked):
    assert bool(r.blockers(cls, good(idle_seconds=idle), S, wants)) is blocked

def test_blocker_sentence_shows_number_and_limit():
    b = r.blockers("light", good(disk_free_gb=10.0), S)
    assert b and all(isinstance(x, str) for x in b)
    assert any("10" in x and "20" in x for x in b)

def make_reader(*readings):
    q, calls = list(readings), []
    def reader(disk_path, now):
        calls.append(now)
        return q.pop(0) if q else good(at=now)
    reader.calls = calls
    return reader

def test_light_needs_one_good_reading(tmp_path):
    rd = make_reader(good())
    assert r.Gate(None, tmp_path, rd).check("light", 100.0) is None
    assert len(rd.calls) == 1

@pytest.mark.parametrize("over,wants", [(dict(pressure=4), None), (dict(idle_seconds=1.0), W300)])
def test_gate_returns_blocker_not_waiting(tmp_path, over, wants):
    g = r.Gate(None, tmp_path, make_reader(good(**over)))
    assert g.check("light", 0.0, wants) != WAIT

def test_reading_cached_for_two_seconds(tmp_path):
    rd = make_reader(good())
    g = r.Gate(None, tmp_path, rd)
    g.check("build", 0.0)
    g.check("build", 1.5)
    assert len(rd.calls) == 1
    g.check("build", 2.5)
    assert len(rd.calls) == 2

def test_build_waits_for_steady_seconds(tmp_path):
    g = r.Gate(None, tmp_path, make_reader(good(at=0.0)))
    assert g.check("build", 0.0) == WAIT
    assert g.check("build", 9.9) == WAIT
    assert g.check("build", 10.0) is None

def test_bad_reading_forgets_steady_time(tmp_path):
    rd = make_reader(good(at=0.0), good(at=5.0, memory_free=None), good(at=10.0))
    g = r.Gate(None, tmp_path, rd)
    assert g.check("build", 0.0) == WAIT
    assert g.check("build", 5.0) != WAIT
    assert g.check("build", 10.0) == WAIT
    assert g.check("build", 20.0) is None

def test_gap_over_120_seconds_forgets(tmp_path):
    g = r.Gate(None, tmp_path, make_reader(good(at=0.0), good(at=200.0)))
    assert g.check("build", 0.0) == WAIT
    assert g.check("build", 200.0) == WAIT

def test_steady_time_is_tracked_per_class(tmp_path):
    g = r.Gate(None, tmp_path, make_reader(good(at=0.0)))
    assert g.check("build", 0.0) == WAIT
    assert g.check("light", 1.0) is None
    assert g.check("build", 10.0) is None

def test_gate_settings_override_steady_seconds(tmp_path):
    assert r.Gate({"steady_seconds": 0}, tmp_path, make_reader(good())).check("build", 0.0) is None

def test_holds_table():
    assert r.HOLDS == {"build": ("build",), "gpu_exclusive": ("gpu", "build"),
                       "local_llm": (), "light": ()}

@pytest.fixture
def coord_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("ATLAS_COORDINATION_DIR", str(tmp_path / "coordination"))

@pytest.mark.parametrize("cls", CLASSES)
def test_held_none_without_holds(coord_dir, cls):
    assert r.held(cls) is None

def test_held_reports_owner_hold(coord_dir):
    coord.hold("build", reason="benchmark run")
    assert r.held("build") == "'build' is reserved: benchmark run"
    assert r.held("gpu_exclusive") == "'build' is reserved: benchmark run"
    assert r.held("light") is None and r.held("local_llm") is None

def test_held_checks_gpu_and_llm_resource(coord_dir):
    coord.hold("gpu", reason="driver update")
    coord.hold("llm", reason="fine tuning")
    assert r.held("local_llm") == "'gpu' is reserved: driver update"
    assert r.held("gpu_exclusive") == "'gpu' is reserved: driver update"
    assert r.held("local_llm", "llm") == "'llm' is reserved: fine tuning"
    assert r.held("gpu_exclusive", "llm") == "'llm' is reserved: fine tuning"
    assert r.held("build") is None
