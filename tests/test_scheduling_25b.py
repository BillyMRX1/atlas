"""Scheduling surfaces: queue snapshots, per-project fairness in _enter, Monty runtime checks.

Every test points ATLAS_COORDINATION_DIR at tmp_path (never the real home) and
releases every lock, ticket and fd in finally blocks. The Monty checks stub
pydantic_monty._binary in sys.modules so no real binary or install is needed.
"""
from __future__ import annotations

import contextlib
import sys
import types
from pathlib import Path

import pytest

from atlas_core import api, coordination as coord
from atlas_core import gateway


@pytest.fixture
def cdir(tmp_path, monkeypatch) -> Path:
    d = tmp_path / "coord"
    monkeypatch.setenv("ATLAS_COORDINATION_DIR", str(d))
    return d


def _fake_monty(monkeypatch, finder) -> None:
    """Install a stub pydantic_monty package whose find_monty_binary is `finder`."""
    pkg = types.ModuleType("pydantic_monty")
    mod = types.ModuleType("pydantic_monty._binary")
    mod.find_monty_binary = finder
    pkg._binary = mod
    monkeypatch.setitem(sys.modules, "pydantic_monty", pkg)
    monkeypatch.setitem(sys.modules, "pydantic_monty._binary", mod)


def _turn_ns(ticket: Path) -> int:
    return int(ticket.name.split("-", 1)[0])


# ------------------------------------------------------------------ queue_status

def test_queue_status_of_an_idle_resource(cdir):
    st = coord.queue_status("idle-res")
    assert st["resource"] == "idle-res"
    assert st["state"] == "idle"
    assert st["queue_depth"] == 0
    assert st["estimated_wait_s"] == 0.0
    assert st["active_holders"] == [] and st["waiting"] == [] and st["hold"] is None


def test_queue_status_with_a_real_holder(cdir):
    fh = None
    try:
        fh = coord.acquire("gpu", label="train", project="proj-a")
        assert fh is not None
        st = coord.queue_status("gpu")
        assert st["state"] == "busy"
        assert st["active_holders"][0]["project"] == "proj-a"
        assert st["active_holders"][0]["label"] == "train"
        assert st["estimated_wait_s"] is None
        assert "avg_duration_s" not in st
        st = coord.queue_status("gpu", avg_duration_s=30.0)
        assert isinstance(st["estimated_wait_s"], float) and st["estimated_wait_s"] > 0
        assert st["estimate_basis"] == "avg_duration_s=30.0"
    finally:
        coord.release(fh)


def test_queue_status_tells_holds_apart(cdir):
    assert coord.queue_status("res")["state"] == "idle"
    try:
        coord.hold("res", reason="benchmark run")
        st = coord.queue_status("res")
        assert st["state"] == "held" and st["hold"]["reason"] == "benchmark run"
        assert coord.unhold("res") is True
        coord.hold("res", reason="on-demand model", kind=coord.SWITCH)
        st = coord.queue_status("res")
        assert st["state"] == "switch_in_progress" and st["hold"]["kind"] == coord.SWITCH
    finally:
        coord.unhold("res")


def test_api_resource_queue_wraps_queue_status(cdir):
    fh = None
    try:
        fh = coord.acquire("gpu", project="proj-a")
        assert fh is not None
        rows = api.resource_queue("gpu", avg_duration_s=30.0)
        assert len(rows) == 1
        assert rows[0] == coord.queue_status("gpu", avg_duration_s=30.0)
        assert rows[0]["state"] == "busy" and rows[0]["active_holders"][0]["project"] == "proj-a"
    finally:
        coord.release(fh)


# ------------------------------------------------------------- fairness in _enter

def test_project_fairness_delays_repeat_ticket_bounded_by_aging(cdir):
    holder = None
    tickets = []
    try:
        holder = coord.acquire("fair", project="proj-a")          # proj-a already holds a slot
        assert holder is not None
        t_a, l_a = coord._enter("fair", "normal", "a-second", "", project="proj-a")
        tickets += [(t_a, l_a)]
        t_b, l_b = coord._enter("fair", "normal", "b-first", "", project="proj-b")
        tickets += [(t_b, l_b)]
        # proj-a's equal-priority ticket is pushed behind proj-b's, by at most AGING // 2 seconds
        assert _turn_ns(t_a) > _turn_ns(t_b)
        assert _turn_ns(t_a) - _turn_ns(t_b) <= (coord.AGING // 2) * 10**9
        # and the urgency order survives the penalty: interactive still beats background
        t_i, l_i = coord._enter("fair", "interactive", "a-urgent", "", project="proj-a")
        tickets += [(t_i, l_i)]
        t_g, l_g = coord._enter("fair", "background", "bg", "", project="proj-b")
        tickets += [(t_g, l_g)]
        assert _turn_ns(t_i) < _turn_ns(t_g)
        assert [w["label"] for w in coord.waiting("fair")] == ["a-urgent", "b-first", "a-second", "bg"]
    finally:
        for path, lock in tickets:
            with contextlib.suppress(OSError):
                path.unlink()
            lock.close()
        coord.release(holder)


# ------------------------------------------------------------------ Monty checks

def test_system_checks_flags_a_missing_monty_binary(atlas_env, monkeypatch):
    def missing():
        raise FileNotFoundError("monty not on disk")
    _fake_monty(monkeypatch, missing)
    row = next(c for c in api.system_checks() if c["check"] == "code_mode_runtime")
    assert row["state"] == "problem"
    assert "monty" in row["detail"] and "MONTY_BIN" in row["detail"]   # actionable: names the fix


def test_system_checks_reports_monty_when_present(atlas_env, monkeypatch):
    _fake_monty(monkeypatch, lambda: Path("/opt/atlas/bin/monty"))
    row = next(c for c in api.system_checks() if c["check"] == "code_mode_runtime")
    assert row["state"] == "ok"
    assert "/opt/atlas/bin/monty" in row["detail"]


def test_gateway_check_monty_binary_never_crashes(monkeypatch):
    _fake_monty(monkeypatch, lambda: Path("/opt/atlas/bin/monty"))
    res = gateway._check_monty_binary()
    assert res == {"status": "available"}
    assert "binary" not in res

    def missing():
        raise FileNotFoundError("monty not on disk")
    _fake_monty(monkeypatch, missing)
    res = gateway._check_monty_binary()
    assert res["status"] == "binary_missing" and "binary" not in res
    assert "monty" in res["detail"] and "MONTY_BIN" in res["detail"]
