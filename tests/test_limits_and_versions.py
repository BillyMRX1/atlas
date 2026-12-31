"""What older versions of Atlas make of new agents, and the limits that a harness keeps.

The helpers agent/run/refused are those of test_delivery; the workers are the stand-in programs of test_runner,
validation, approval, runner and kernel sandbox are the real ones.
"""
import json
from pathlib import Path

import pytest
from atlas_core import agents, fsutil, restrictions, workers
from test_delivery import agent, run, refused
from test_runner import api, code_of, env, last_call, make_agent, set_mode, set_yaml  # noqa: F401

ALL = ("read_project_only", "write_project_only", "no_shell", "no_network", "no_mcp")
VOCAB = ("kernel", "harness", "partly", "none", "unverified")
SATISFYING = ("kernel", "harness")
NEWER = "needs a newer Atlas"


def record(env, slug):
    """The owner-controlled record of an agent, as stored on disk."""
    f = env.paths.config.parent / "state" / "agents" / f"{slug}.json"
    return json.loads(f.read_text())


def rows(executor, required):
    """The report of one executor, checked for its shape, keyed by restriction id."""
    out = restrictions.report(executor, required)
    assert {r["id"] for r in out} == set(ALL)
    assert all({"id", "required", "kept_by"} <= set(r) and r["kept_by"] in VOCAB for r in out)
    return {r["id"]: r for r in out}


# ------------------------------------------------------------------ older versions are recorded, not blocked


def test_an_agent_with_required_is_stored_for_an_older_version_but_stays_active_and_runs(env):
    agent(env, required={"skills": ["own-one"]})
    assert record(env, "whole")["state"] == NEWER
    assert agents.lifecycle(env.paths, "whole")["state"] == "active"
    assert api().get_agent("whole")["status"] == "active"
    assert run(env)["status"] == "succeeded"


def test_an_agent_without_required_is_stored_as_active(env):
    make_agent("simple", lambda d: d["execution"].update(provider="pi-local", model="example-local"))
    assert record(env, "simple")["state"] == "active"


def test_disabling_stores_disabled_and_enabling_again_stores_the_older_version_marker(env):
    agent(env, required={"skills": ["own-one"]})
    api().apply_change(api().stage_agent_state("whole", "disabled")["id"], channel="gui")
    assert record(env, "whole")["state"] == "disabled"
    api().apply_change(api().stage_agent_state("whole", "active")["id"], channel="gui")
    assert record(env, "whole")["state"] == NEWER


def test_approving_a_new_skill_version_keeps_the_stored_state(env):
    agent(env, required={"skills": ["own-one"]})
    (env.paths.global_skills / "shared-one" / "SKILL.md").write_text("---\nname: shared-one\ndescription: Changed on disk.\n---\n\nBody.\n")
    plan = api().stage_agent_pins(slugs=["whole"])
    assert plan["requires_owner_approval"]
    api().apply_change(plan["id"], channel="gui")
    assert record(env, "whole")["state"] == NEWER


# ------------------------------------------------------------------ a field this version does not know


def test_an_unknown_profile_field_makes_the_approved_agent_unsupported(env):
    agent(env)
    folder = env.paths.agents / "whole"
    set_yaml(folder / "profile.yaml", lambda d: d.update(time_travel=True))
    f = env.paths.config.parent / "state" / "agents" / "whole.json"
    rec = json.loads(f.read_text())
    rec["approved_digest"] = fsutil.sha256_tree(folder)          # the folder still matches its digest
    f.write_text(json.dumps(rec))
    assert api().get_agent("whole")["status"] == "unsupported"
    refused(env, "not_invokable")


# ------------------------------------------------------------------ known restriction names only


@pytest.mark.parametrize("name", ALL)
def test_each_known_restriction_name_passes_validation(env, name):
    agent(env, required={"restrictions": [name]})


def test_an_unknown_restriction_name_fails_validation(env):
    with pytest.raises(Exception, match="validation|restriction|unknown"):
        agent(env, required={"restrictions": ["no_teleporting"]})


# ------------------------------------------------------------------ the report of an executor


def test_pi_keeps_all_five_and_needs_no_refusal():
    out = rows("pi", ALL)
    assert all(r["kept_by"] in SATISFYING for r in out.values())
    assert restrictions.refusal("pi", ALL) is None


def test_the_report_marks_which_demands_are_required():
    out = rows("pi", ["no_shell"])
    assert out["no_shell"]["required"] is True and out["no_network"]["required"] is False


def test_codex_does_not_keep_no_shell_and_its_refusal_names_only_that():
    out = rows("codex", ALL)
    assert all(out[k]["kept_by"] in SATISFYING for k in ALL if k != "no_shell")
    assert out["no_shell"]["kept_by"] not in SATISFYING
    msg = restrictions.refusal("codex", ALL)
    assert isinstance(msg, str) and "no_shell" in msg
    assert not any(name in msg for name in ALL if name != "no_shell")


def test_codex_keeps_three_limits_only_on_demand():
    assert [rows("codex", ["no_shell"])[k]["kept_by"] for k in ("read_project_only", "write_project_only", "no_network", "no_mcp")] == ["none", "partly", "partly", "harness"]
    assert rows("codex", ALL)["read_project_only"]["kept_by"] in SATISFYING


@pytest.mark.parametrize("executor", ["antigravity", "some-new-harness"])
def test_antigravity_and_unknown_executors_keep_nothing_and_are_unverified(executor):
    out = rows(executor, ALL)
    assert all(r["kept_by"] == "unverified" for r in out.values())
    msg = restrictions.refusal(executor, ALL)
    assert msg and all(name in msg for name in ALL)


# ------------------------------------------------------------------ a demand the provider does not keep


def anywhere(d, _):
    d["execution"].update(provider="inherit", model="inherit")


def test_a_run_the_chosen_provider_cannot_keep_is_refused_before_any_worker(env):
    agent(env, required={"restrictions": ["no_shell"]}, change=anywhere)
    error, _ = refused(env, "restriction_unsupported", provider="codex")           # refused() also checks that no job started
    assert "pi-local" in str(error)                              # the message names the providers that would do
    assert not list(env.fb.glob("call-*.json"))                  # no other provider was touched either


def test_resolve_says_the_same_before_a_run(env):
    agent(env, required={"restrictions": ["no_shell"]}, change=anywhere)
    out = api().resolve(agent="whole", provider="codex")
    assert out["ok"] is False and out["errors"][0]["code"] == "restriction_unsupported"


def test_an_agent_tied_to_a_provider_that_cannot_keep_a_limit_is_not_approved(env):
    with pytest.raises(Exception, match="no_shell"):
        agent(env, required={"restrictions": ["no_shell"]}, change=lambda d, _: d["execution"].update(provider="codex", model="example-cloud"))


@pytest.mark.parametrize("demanded", [True, False])
def test_codex_reads_only_the_project_if_the_agent_demands_it(env, demanded):
    agent(env, required={"restrictions": ["read_project_only"]} if demanded else None, change=anywhere)
    r = run(env, provider="codex")
    argv = last_call(env, "codex")["argv"]
    assert ("default_permissions=\"atlas\"" in " ".join(argv), "-s" in argv) == (demanded, not demanded)
    kept = {x["id"]: x["kept_by"] for x in api().job(r["job_id"])["restrictions"]}
    assert kept["read_project_only"] == ("kernel" if demanded else "none")


def test_codex_gets_no_web_search_if_the_agent_demands_no_network(env):
    agent(env, required={"restrictions": ["no_network"]}, change=anywhere)
    run(env, provider="codex")
    assert 'web_search="disabled"' in last_call(env, "codex")["argv"]


@pytest.mark.parametrize("how", ["leaky", "leaky-write", "unrelated-fail"])
def test_codex_does_not_start_if_its_sandbox_leaks(env, how):
    agent(env, required={"restrictions": ["read_project_only"]}, change=anywhere)
    set_mode(env, codex=how)
    with pytest.raises(Exception) as e:
        run(env, provider="codex")
    assert code_of(e) == "isolation_unavailable" and not (env.fb / "call-codex.json").exists()


# ------------------------------------------------------------------ every job record carries the report


def test_every_job_carries_the_report_of_its_provider(env):
    agent(env, required={"restrictions": ["no_shell"]})
    job = api().job(run(env)["job_id"])
    assert job["restrictions"] == restrictions.report("pi", ["no_shell"])


def test_a_job_without_demands_still_carries_the_full_report(env):
    make_agent("simple", lambda d: d["execution"].update(provider="pi-local", model="example-local"))
    job = api().job(run(env, "simple")["job_id"])
    assert job["restrictions"] == restrictions.report("pi", [])
    assert all(r["required"] is False for r in job["restrictions"])


def test_the_documented_limits_are_the_ones_atlas_uses():
    """docs/compatibility.md, "Limits of each worker", says exactly what workers.HARNESSES says."""
    text = (Path(__file__).parents[1] / "docs/compatibility.md").read_text().split("## Limits of each worker")[1].split("\n## ")[0]
    rows = {cells[0].strip("`"): cells[1:] for line in text.splitlines() if line.startswith("| `") for cells in [[c.strip() for c in line.strip("|").split("|")]]}
    assert set(rows) == set(restrictions.MEANING)
    for name, cells in rows.items():
        for executor, cell in zip(("pi", "codex", "claude", "antigravity"), cells, strict=True):
            fact, other = workers.HARNESSES[executor].keeps.get(name, "unverified"), workers.HARNESSES[executor].without_demand.get(name)
            assert cell == (f"{fact}, only if required; otherwise {other}" if other else fact)
