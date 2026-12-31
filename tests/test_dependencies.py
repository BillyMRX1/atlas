"""Approved content of shared skills.

An apply records one fingerprint per declared shared skill and keeps the files; a worker gets the approved
content even when the installed one changed; dependencies and pins are reported and staged for the owner.
The real program runs, only the worker programs are stand-ins.
"""
import json
import re
import shutil

import pytest
import yaml
from test_delivery import add_skill, agent, refused, run, received, switch_off  # noqa: F401
from test_runner import api, env, set_yaml  # noqa: F401

HEX64 = re.compile(r"[0-9a-f]{64}")
NOTE_CHANGED = "the approved version was used, a different one is installed:"


def record(env, slug="whole"):
    return json.loads((env.paths.state / "agents" / f"{slug}.json").read_text())


def installed(env, name="shared-one"):
    return env.paths.global_skills / name


def skill_md(env, name="shared-one"):
    return installed(env, name) / "SKILL.md"


def versions(env, name="shared-one"):
    return env.paths.state / "versions" / "skills" / name


def approved_fp(env, slug="whole", name="shared-one"):
    return record(env, slug)["approved_dependencies"][f"skill:{name}"]


def change_installed(env, text, name="shared-one"):
    f = skill_md(env, name)
    f.write_text(f.read_text() + text)


def skill_row(r):
    """The delivered row of the agent's one shared skill (the own skill is kind private_skill)."""
    return next(p for p in api().job(r["job_id"])["delivery"]["parts"] if p["kind"] == "skill")


def dep_rows(env, **kw):
    return api().agent_dependencies(**kw)


def dep_row(env, slug="whole", skill="shared-one"):
    return next(r for r in dep_rows(env, slugs=[slug]) if r["skill"] == skill)


def strip_approvals(env, slug="whole"):
    """Simulate a record written by an older version: no approved_dependencies at all."""
    f = env.paths.state / "agents" / f"{slug}.json"
    d = json.loads(f.read_text())
    del d["approved_dependencies"]
    f.write_text(json.dumps(d))


def new_version(env, slug="whole", mutate=lambda d: None):
    """Edit an existing agent as an owner does: draft from it, change, apply."""
    api().create_draft(slug, from_agent=slug)
    f = env.paths.staging / "agents" / slug / "profile.yaml"
    d = yaml.safe_load(f.read_text())
    mutate(d)
    f.write_text(yaml.safe_dump(d))
    plan = api().stage_agent(slug)
    api().apply_change(plan["id"], channel="gui")
    return plan


def apply_pins(env, **kw):
    plan = api().stage_agent_pins(**kw)
    api().apply_change(plan["id"], channel="gui")
    return plan


# ------------------------------------------------------------------ 1

def test_apply_records_one_fingerprint_per_shared_skill(env):
    agent(env)
    fp = approved_fp(env)
    assert HEX64.fullmatch(fp)
    assert (versions(env) / fp / "SKILL.md").is_file()


# ------------------------------------------------------------------ 2

def test_worker_gets_the_approved_content_after_the_install_changed(env):
    agent(env)
    change_installed(env, "\nWORD-NEW\n")
    r = run(env)
    text = received(env)
    assert skill_row(r)["newer"] is True and skill_row(r)["fingerprint"] == approved_fp(env)
    assert "WORD-SHARED" in text and "WORD-NEW" not in text
    assert any(n.startswith(NOTE_CHANGED) for n in r["notes"])


def test_deleted_and_reimported_with_other_content_also_uses_the_approved_one(env):
    agent(env)
    shutil.rmtree(installed(env))
    add_skill(env, "shared-one", "WORD-NEW")
    r = run(env)
    text = received(env)
    assert skill_row(r)["newer"] is True and "WORD-SHARED" in text and "WORD-NEW" not in text


def test_without_a_change_there_is_no_newer_flag_and_no_note(env):
    agent(env)
    r = run(env)
    assert skill_row(r)["newer"] is False and not any("different one is installed" in n for n in r["notes"])


# ------------------------------------------------------------------ 3

@pytest.mark.parametrize("junk", [".provenance.yaml", ".DS_Store"])
def test_housekeeping_files_do_not_count_for_the_fingerprint(env, junk):
    agent(env)
    (installed(env) / junk).write_text("noise\n")
    assert skill_row(run(env))["newer"] is False


def test_scripts_and_other_files_count_for_the_fingerprint(env):
    agent(env)
    (installed(env) / "helper.sh").write_text("#!/bin/sh\nexit 0\n")
    assert skill_row(run(env))["newer"] is True


# ------------------------------------------------------------------ 4

@pytest.mark.parametrize("what,state", [("remove", "missing"), ("off", "disabled")])
def test_a_withdrawn_skill_still_has_its_approved_copy(env, what, state):
    agent(env)
    if what == "remove":
        shutil.rmtree(installed(env))
    else:
        switch_off("shared-one")
    assert skill_row(run(env))["state"] == state
    assert any(versions(env).iterdir())


# ------------------------------------------------------------------ 5

def test_a_record_without_approvals_says_unapproved_but_still_runs(env):
    agent(env)
    strip_approvals(env)
    r = run(env)
    assert skill_row(r)["state"] == "unapproved"
    assert any("not approved for this agent" in n for n in r["notes"])


def test_a_required_skill_that_is_not_approved_refuses_the_run(env):
    agent(env, required={"skills": ["shared-one"]})
    strip_approvals(env)
    refused(env, "delivery_blocked")


# ------------------------------------------------------------------ 6

@pytest.mark.parametrize("what", ["changed", "removed"])
def test_a_damaged_approved_copy_marks_the_skill_invalid(env, what):
    agent(env)
    copy = versions(env) / approved_fp(env)
    if what == "changed":
        (copy / "SKILL.md").write_text("tampered\n")
    else:
        shutil.rmtree(copy)
    assert skill_row(run(env))["state"] == "invalid"


def test_a_damaged_approved_copy_of_a_required_skill_refuses(env):
    agent(env, required={"skills": ["shared-one"]})
    (versions(env) / approved_fp(env) / "SKILL.md").write_text("tampered\n")
    refused(env, "delivery_blocked")


# ------------------------------------------------------------------ 7

def test_the_live_policy_uses_the_installed_content(env):
    from atlas_core import config
    agent(env)
    set_yaml(env.paths.config / "policy.yaml", lambda d: d.update(delivery={"shared_skills": "live"}))
    assert "delivery.shared_skills" in config.policy(env.paths)["ignored"]
    api().apply_change(api().stage_policy_approval()["id"], channel="gui")
    assert "delivery.shared_skills" not in config.policy(env.paths)["ignored"]
    change_installed(env, "\nWORD-NEW\n")
    row = skill_row(run(env))
    assert "WORD-NEW" in received(env) and "newer" not in row and "fingerprint" not in row


# ------------------------------------------------------------------ 8

def test_dependencies_rows_describe_the_shared_skill(env):
    agent(env)
    row = dep_row(env)
    assert row["agent"] == "whole" and row["skill"] == "shared-one"
    assert (row["state"], row["enabled"], row["approved"], row["installed"], row["earlier"]) == ("approved", True, approved_fp(env), approved_fp(env), [])


def test_a_changed_install_shows_up_and_the_replaced_version_becomes_an_earlier_one(env):
    agent(env)
    old = approved_fp(env)
    change_installed(env, "\nWORD-NEW\n")
    row = dep_row(env)
    assert (row["state"], row["approved"], row["earlier"]) == ("changed", old, []) and row["installed"] != old
    apply_pins(env, slugs=["whole"])
    row = dep_row(env)
    assert (row["state"], row["earlier"]) == ("approved", [old])


def test_a_removed_install_shows_up_as_removed(env):
    agent(env)
    shutil.rmtree(installed(env))
    row = dep_row(env)
    assert row["state"] == "removed" and row["installed"] is None


def test_a_damaged_approved_copy_shows_up_as_damaged(env):
    agent(env)
    (versions(env) / approved_fp(env) / "SKILL.md").write_text("tampered\n")
    assert dep_row(env)["state"] == "damaged"


def test_a_record_without_approvals_shows_up_as_unapproved(env):
    agent(env)
    strip_approvals(env)
    row = dep_row(env)
    assert row["state"] == "unapproved" and row["approved"] is None


def test_skill_shows_every_agent_that_uses_it(env):
    agent(env)
    agent(env, "other")
    assert {r["agent"] for r in dep_rows(env, skill="shared-one")} == {"whole", "other"}


def test_an_unknown_agent_raises(env):
    with pytest.raises(Exception):
        api().agent_dependencies(slugs=["nope"])


# ------------------------------------------------------------------ 9

def test_pins_approve_the_installed_content_and_need_the_owner(env):
    agent(env)
    old = approved_fp(env)
    change_installed(env, "\nWORD-NEW\n")
    plan = api().stage_agent_pins(slugs=["whole"])
    assert plan["requires_owner_approval"] is True
    with pytest.raises(Exception):
        api().apply_change(plan["id"], channel="mcp")
    early = run(env)                                            # until applied, workers keep the old content
    assert "WORD-NEW" not in received(env) and skill_row(early)["newer"] is True
    api().apply_change(plan["id"], channel="gui")
    assert approved_fp(env) != old
    after = run(env)
    assert "WORD-NEW" in received(env) and skill_row(after)["newer"] is False


def test_approval_reasons_name_agent_skill_files_and_new_tool_asks(env):
    agent(env)
    f = skill_md(env)
    f.write_text(f.read_text().replace("name: shared-one", "name: shared-one\nallowed-tools: Bash") + "\nWORD-NEW\n")
    (installed(env) / "helper.sh").write_text("#!/bin/sh\nexit 0\n")
    plan = api().stage_agent_pins(slugs=["whole"])
    text = json.dumps(plan["approval_reasons"])
    assert "whole" in text and "shared-one" in text and "helper.sh" in text
    assert "changed" in text and "added" in text
    assert "it now asks a harness for these tools:" in text


def test_the_preview_diff_shows_the_old_and_the_new_text(env):
    agent(env)
    f = skill_md(env)
    f.write_text(f.read_text().replace("WORD-SHARED", "WORD-NEW"))
    diff = api().preview_change(api().stage_agent_pins(slugs=["whole"])["id"])["diff"]
    assert "-WORD-SHARED" in diff and "+WORD-NEW" in diff


def test_pins_with_nothing_to_change_error(env):
    agent(env)
    with pytest.raises(Exception):
        api().stage_agent_pins(slugs=["whole"])


def test_skill_limits_the_pins_to_one_skill(env):
    agent(env)
    agent(env, "other")
    change_installed(env, "\nWORD-NEW\n")
    apply_pins(env, slugs=["whole"], skill="shared-one")
    assert approved_fp(env) != approved_fp(env, "other")
    with pytest.raises(Exception):
        api().stage_agent_pins(slugs=["whole"])


def test_pins_can_go_back_to_earlier_approved_content(env):
    agent(env)
    old = approved_fp(env)
    change_installed(env, "\nWORD-NEW\n")
    apply_pins(env, slugs=["whole"], skill="shared-one")
    apply_pins(env, slugs=["whole"], skill="shared-one", to=old[:8])
    assert approved_fp(env) == old
    run(env)
    assert "WORD-SHARED" in received(env) and "WORD-NEW" not in received(env)


@pytest.mark.parametrize("to", ["zzzzzzzz", "0000"])
def test_an_unknown_or_too_short_target_fingerprint_errors(env, to):
    agent(env)
    with pytest.raises(Exception):
        api().stage_agent_pins(slugs=["whole"], skill="shared-one", to=to)


def test_a_target_without_skill_errors(env):
    agent(env)
    with pytest.raises(Exception):
        api().stage_agent_pins(slugs=["whole"], to=approved_fp(env)[:8])


# ------------------------------------------------------------------ 10

def test_approving_content_leaves_the_agent_untouched(env):
    from atlas_core.fsutil import sha256_tree
    agent(env)
    folder = env.paths.agents / "whole"
    before_dir, before = sha256_tree(folder), record(env)
    change_installed(env, "\nWORD-NEW\n")
    apply_pins(env, slugs=["whole"])
    after = record(env)
    assert before["approved_dependencies"] != after["approved_dependencies"]
    assert sha256_tree(folder) == before_dir
    for key in ("version", "approved_signature"):
        if key in before:
            assert after[key] == before[key]


# ------------------------------------------------------------------ 11

def test_a_new_agent_version_keeps_the_approvals_of_the_skills_it_had(env):
    agent(env)
    old = approved_fp(env)
    change_installed(env, "\nWORD-NEW\n")
    new_version(env)
    assert approved_fp(env) == old and record(env)["version"] == 2
    r = run(env)
    assert skill_row(r)["newer"] is True and "WORD-NEW" not in received(env)


def test_a_new_agent_version_approves_a_newly_declared_skill(env):
    add_skill(env, "new-skill", "WORD-NEW")
    agent(env)
    old = approved_fp(env)
    plan = new_version(env, mutate=lambda d: d.update(skills=["shared-one", "new-skill"]))
    deps = record(env)["approved_dependencies"]
    assert deps["skill:shared-one"] == old and HEX64.fullmatch(deps["skill:new-skill"])
    assert any("new-skill" in r for r in plan["approval_reasons"])
    run(env)
    text = received(env)
    assert "WORD-SHARED" in text and "WORD-NEW" in text


# ------------------------------------------------------------------ 12

def test_a_pin_becomes_stale_when_the_install_changes_in_between(env):
    agent(env)
    change_installed(env, "\nWORD-NEW\n")
    plan = api().stage_agent_pins(slugs=["whole"])
    change_installed(env, "\nWORD-MORE\n")
    with pytest.raises(Exception) as e:
        api().apply_change(plan["id"], channel="gui")
    assert "stale" in str(e.value).lower()


# ------------------------------------------------------------------ no way around the approval

def test_an_approved_copy_replaced_by_a_link_is_not_followed(env):
    """Even to a folder with exactly the approved content: whoever owns the target could change it later."""
    agent(env)
    copy = versions(env) / approved_fp(env)
    elsewhere = env.paths.state / "elsewhere"
    shutil.move(copy, elsewhere)
    copy.symlink_to(elsewhere)
    r = run(env)
    assert skill_row(r)["state"] == "invalid" and dep_row(env)["state"] == "damaged"


def test_new_skill_content_that_asks_for_tools_changes_no_permission(env):
    agent(env)
    before = api().get_agent("whole")["profile"]
    f = skill_md(env)
    f.write_text(f.read_text().replace("---\n", "---\nallowed-tools: Bash, WebFetch\n", 1))
    plan = apply_pins(env, slugs=["whole"])
    assert any("Bash, WebFetch" in r for r in plan["approval_reasons"])
    after = api().get_agent("whole")
    assert after["profile"] == before and after["status"] == "active" and after["version"] == 1


def test_a_symlinked_installed_skill_is_refused_for_pinning(env):
    agent(env)
    target = env.tmp / "linked-skill"
    shutil.copytree(installed(env), target)
    (target / "SKILL.md").write_text((target / "SKILL.md").read_text() + "\nWORD-LINKED\n")
    shutil.rmtree(installed(env))
    installed(env).symlink_to(target)
    with pytest.raises(Exception, match="symbolic link"):
        api().stage_agent_pins(slugs=["whole"])
    assert not any(p.name.startswith("symlink:") for p in versions(env).iterdir())


def test_a_symlinked_versions_skill_parent_is_not_trusted(env):
    agent(env)
    vdir = versions(env)
    elsewhere = env.paths.state / "elsewhere-skill"
    shutil.move(vdir, elsewhere)
    vdir.symlink_to(elsewhere)
    r = run(env)
    assert skill_row(r)["state"] == "invalid" and dep_row(env)["state"] == "damaged"


def test_pinning_refuses_a_modified_agent(env):
    agent(env)
    change_installed(env, "\nWORD-NEW\n")
    prof = env.paths.agents / "whole" / "profile.yaml"
    prof.write_text(prof.read_text() + "\n# tampered\n")
    with pytest.raises(Exception, match="modified"):
        api().stage_agent_pins(slugs=["whole"])
