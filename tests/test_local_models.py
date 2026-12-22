"""Focused regressions for the new shared model lifecycle."""
import io
from pathlib import Path
from unittest.mock import Mock

import pytest

from atlas_core import coordination, local_models


@pytest.fixture
def model(monkeypatch):
    spec = {"model": "second-model", "resource": "local-llm:127.0.0.1:18080", "job": "j_test",
            "primary_endpoint": "http://127.0.0.1:18080/v1", "endpoint": "http://127.0.0.1:18081/v1",
            "control": "/fake/control", "argv": ["/fake/server"], "files": ["/fake/model"]}
    events, state = [], {"primary": True}
    proc = Mock(pid=123, **{"poll.return_value": None})
    def control(_, action, log, timeout):
        events.append(action)
        state["primary"] = action == "start"
    monkeypatch.setattr(local_models, "files_ready", lambda s: True)
    monkeypatch.setattr(local_models, "_primary_ready", lambda s: state["primary"])
    monkeypatch.setattr(local_models, "_http", lambda *a: None)
    monkeypatch.setattr(local_models, "_control", control)
    monkeypatch.setattr(local_models, "_empty_models", lambda extra=(): events.append("empty"))
    monkeypatch.setattr(local_models, "_memory_ready", lambda v: events.append("memory"))
    monkeypatch.setattr(local_models.subprocess, "Popen", lambda *a, **k: (events.append("launch"), proc)[1])
    monkeypatch.setattr(local_models, "_stop", lambda p: events.append("unload") if p else None)
    monkeypatch.setattr(local_models, "_ready", lambda s: True)
    return spec, events, state, proc


def test_guard_switch_and_restore(atlas_env, monkeypatch, model):
    spec, events, state, _ = model
    reports = []
    monkeypatch.setattr(local_models, "_closed", Mock(side_effect=[False, True]))
    assert local_models._guard(spec, io.BytesIO(), io.BytesIO(), reports.append)
    assert events == ["stop", "empty", "memory", "launch", "unload", "empty", "start"]
    assert state["primary"] and coordination.active_hold(spec["resource"]) is None
    assert reports == [{"ready": True, "pid": 123, "model": "second-model"}, {"restored": True}]


def test_guard_cancel_during_startup_restores(atlas_env, monkeypatch, model):
    spec, events, state, _ = model
    reports = []
    monkeypatch.setattr(local_models, "_closed", Mock(return_value=True))
    assert not local_models._guard(spec, io.BytesIO(), io.BytesIO(), reports.append)
    assert "launch" not in events and state["primary"]
    assert coordination.active_hold(spec["resource"]) is None
    assert reports[-1] == {"restored": True}


def test_guard_failed_restore_keeps_hold(atlas_env, monkeypatch, model):
    spec, events, state, _ = model
    reports = []
    def control(_, action, log, timeout):
        if action == "start":
            raise local_models.SwitchError("restore failed")
        state["primary"] = False
    monkeypatch.setattr(local_models, "_control", control)
    monkeypatch.setattr(local_models, "_closed", Mock(side_effect=[False, True]))
    assert not local_models._guard(spec, io.BytesIO(), io.BytesIO(), reports.append)
    assert coordination.active_hold(spec["resource"])["by"] == "j_test"
    assert reports[-1]["restored"] is False


def test_guard_honours_manual_reservation(atlas_env, monkeypatch, model):
    spec, events, state, _ = model
    coordination.hold(spec["resource"], reason="owner benchmark")
    reports = []
    assert not local_models._guard(spec, io.BytesIO(), io.BytesIO(), reports.append)
    assert not events and state["primary"]
    assert coordination.active_hold(spec["resource"])["reason"] == "owner benchmark"
