"""A harness may be a worker only on a system where its isolation was tested."""
import pytest

from atlas_core import api, config, platforms, resolver, runner, workers
from test_runner import env  # noqa: F401


def on(monkeypatch, name, refusal=None):
    monkeypatch.setattr(platforms, "NAME", name)
    monkeypatch.setattr(platforms, "sandbox_refusal", lambda: refusal)


def test_the_table():
    assert workers.facts("pi").systems == ("macos", "linux", "windows")
    assert workers.facts("codex").systems == ("macos", "linux")             # with its own proof before every run: tests/test_codex_linux.py
    assert all(h.systems == ("macos",) for n, h in workers.HARNESSES.items() if n not in ("pi", "codex")) and workers.UNKNOWN.systems == ("macos",)


@pytest.mark.parametrize("name, refused", [("linux", ["claude"]), ("windows", ["codex", "claude"])])
def test_refused_where_it_was_not_tested(env, monkeypatch, name, refused):
    on(monkeypatch, name)
    provs = config.providers(env.paths)
    for pid in refused:
        got = resolver.delegation(env.paths, pid, provs[pid], sandbox_required=False)
        assert not got["eligible"] and any(b["code"] == "isolation_unavailable" and name in b["reason"] and "tested" in b["reason"] for b in got["blockers"]), got
        monkeypatch.setattr(runner.subprocess, "Popen", lambda *a, **k: pytest.fail("a process was started"))
        with pytest.raises(api.AtlasError) as e:
            api.run(None, "x", cwd=str(env.proj), provider=pid)
        assert e.value.code == "isolation_unavailable"
    assert not [b for b in resolver.delegation(env.paths, "pi-local", provs["pi-local"])["blockers"] if b["code"] == "isolation_unavailable"]


@pytest.mark.parametrize("name, pid", [("linux", "claude"), ("windows", "codex"), ("windows", "claude")])
def test_no_setting_opens_it(env, monkeypatch, name, pid):
    on(monkeypatch, name)
    monkeypatch.setattr(config, "policy", lambda p, _real=config.policy: {**_real(p), "allow_unsandboxed_cloud_runs": True})
    with pytest.raises(api.AtlasError) as e:
        api.run(None, "x", cwd=str(env.proj), provider=pid)
    assert e.value.code == "isolation_unavailable"


def test_the_state_of_a_provider_asks_the_sandbox_and_not_one_program(env, monkeypatch):
    prov = config.providers(env.paths)["pi-local"]
    on(monkeypatch, "linux")
    assert resolver.provider_live("pi-local", prov)["state"] == "ready"
    on(monkeypatch, "linux", "no user namespaces here")
    live = resolver.provider_live("pi-local", prov)
    assert live["state"] == "sandbox_missing" and live["sandbox_exec_present"] is False


def test_the_doctor_names_the_reason_of_this_system(env, monkeypatch):
    on(monkeypatch, "macos", "sandbox-exec is not on this Mac")
    monkeypatch.setattr(resolver, "delegation", lambda *a, **k: {"eligible": True, "blockers": []})
    rows = {r["check"]: r["detail"] for r in api.system_checks()}
    assert "sandbox-exec is not on this Mac" in rows["provider pi-local"]
