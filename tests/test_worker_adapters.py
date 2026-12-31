"""The contract between the execution engine and a harness: every harness keeps it, and a new one needs no change to the engine."""
import ast
import json
import sys
from pathlib import Path

import pytest

from atlas_core import capture, config, restrictions, runner, workers
from atlas_core.workers import contract
from fixtures import synthetic_harness
from test_runner import api, code_of, env, set_yaml  # noqa: F401

CORE = Path(workers.__file__).resolve().parents[1]
OUTSIDE = "outside the workers folder, ask workers.facts() or the adapter instead of naming a harness"


@pytest.mark.parametrize("name", sorted(workers.HARNESSES))
def test_every_harness_has_an_adapter_that_keeps_the_contract(name):
    a = workers.adapter(name)
    assert isinstance(a, contract.Adapter) and type(a).launch is not contract.Adapter.launch and type(a).parse is not contract.Adapter.parse
    for output in ("", "no json at all", "[1, 2]", '{"type": "unknown"}\n', '{"cut'):
        p = a.parse(output)
        assert {"text", "observed_model", "model_verification", "error", "parsed"} <= set(p) and not p["text"] and p["observed_model"] is None
    for output in ("", "no json at all"):
        assert a.parse(output)["parsed"] is False


def test_the_facts_use_only_known_words():
    for name, h in workers.HARNESSES.items():
        assert h.binary and h.isolation != "none", name
        assert set(h.keeps) <= set(restrictions.MEANING) and set(h.without_demand) <= set(h.keeps)
        assert set(h.keeps.values()) | set(h.without_demand.values()) <= {*restrictions.KEEPS, "partly", "none"}
        assert not h.confined or h.isolation == "kernel_sandbox"
        assert not h.local_only or h.key_env
    labels = [c for h in workers.HARNESSES.values() for c in h.callers]
    assert len(labels) == len(set(labels))
    assert workers.facts("nobody") == workers.UNKNOWN and workers.UNKNOWN.isolation == "none"
    with pytest.raises(KeyError):
        workers.adapter("nobody")


def test_the_engine_names_no_harness():
    """The branches `if executor == "pi"` stood in nine modules. One of them back here means a new harness changes the engine again."""
    found = []
    for f in sorted(CORE.rglob("*.py")):
        if f.parent.name == "workers":
            continue
        for n in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
            if isinstance(n, ast.Compare):
                left, *rest = (ast.unparse(x) for x in (n.left, *n.comparators))
                if "executor" in left + "".join(rest) and any(f"'{h}'" in left + "".join(rest) for h in workers.HARNESSES):
                    found.append(f"{f.name}:{n.lineno} {ast.unparse(n)}")
    assert not found, OUTSIDE


@pytest.fixture()
def synthetic(env, monkeypatch):  # noqa: F811
    monkeypatch.setitem(workers.HARNESSES, "synthetic", synthetic_harness.FACTS)
    monkeypatch.setitem(sys.modules, "atlas_core.workers.synthetic", synthetic_harness)
    set_yaml(env.paths.config / "providers.yaml", lambda d: d["providers"].update(synthetic=dict(synthetic_harness.PROVIDER)))
    program = env.fb / "synth"
    program.write_text(synthetic_harness.PROGRAM)
    program.chmod(0o755)
    return env


def test_a_new_harness_runs_through_the_unchanged_engine(synthetic):
    res = api().run(None, "hello", cwd=str(synthetic.proj), caller="synth")
    assert res["status"] == "succeeded" and res["provider"] == "synthetic", res
    assert (res["observed_model"], res["model_verification"], res["isolation"]) == ("synth-1", "reported by synth", "native_sandbox")
    assert "bytes" in res["result"]["compact"]
    kept = {r["id"]: r["kept_by"] for r in api().job(res["job_id"])["restrictions"]}
    assert kept["no_shell"] == "kernel" and kept["read_project_only"] == "unverified"        # not claimed, so not kept


def test_a_new_harness_gets_every_check_of_the_engine(synthetic):
    with pytest.raises(Exception) as e:
        runner.start(synthetic.paths, task="x", cwd=str(synthetic.proj), provider="synthetic", no_tools=True)
    assert code_of(e) == "no_tools_unsupported"
    with pytest.raises(Exception) as e:
        api().run(None, "x", cwd=str(synthetic.elsewhere), provider="synthetic")
    assert code_of(e) == "workspace_unauthorized"
    set_yaml(synthetic.paths.config / "providers.yaml", lambda d: d["providers"]["synthetic"].update(delegation_authorized=False))
    with pytest.raises(Exception) as e:
        api().run(None, "x", cwd=str(synthetic.proj), provider="synthetic")
    assert code_of(e) == "delegation_unauthorized"


def test_a_provider_cannot_name_an_unknown_harness_or_a_better_isolation(synthetic):
    f = synthetic.paths.config / "providers.yaml"
    set_yaml(f, lambda d: d["providers"]["synthetic"].update(isolation="kernel_sandbox"))
    with pytest.raises(config.ConfigError, match="isolation for executor 'synthetic' is native_sandbox"):
        config.providers(synthetic.paths)
    set_yaml(f, lambda d: d["providers"]["synthetic"].update(isolation="none", executor="something"))
    with pytest.raises(config.ConfigError, match="unknown executor 'something'"):
        config.providers(synthetic.paths)


def test_progress_lines_are_dropped_only_for_the_harness_that_repeats_them():
    line = b'{"type":"message_update","x":1}\n'
    done = json.dumps({"type": "message_end", "message": {}}, separators=(",", ":")).encode() + b"\n"
    for name in workers.HARNESSES:
        c = capture.Capture(name)
        c.feed(line + done)
        assert ("message_update" in c.close().log()) is (workers.facts(name).progress is None)
