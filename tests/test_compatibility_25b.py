"""compatibility with the stable surfaces it must not break.

Covers 0.1.0/0.2.0 agent profiles without `required:`, 0.4.0 policy files without
`delivery.progressive`, `progressive: "off"` legacy omission behaviour, continuity
`mode: "off"` / `"manual"` with legacy 2.5A.4 checkpoints and the new 2.5B optional
task fields, shared-skill pinning, schema downgrade safety, the MCP registry loader,
empty skill selection and `system_checks()` on a fresh home.

Every test runs against a disposable tmp_path home (never the production ~/.atlas) and
synthetic projects; no hardcoded personal paths and no real harness binaries.
"""
import json
import re
import shutil
from pathlib import Path

import jsonschema
import pytest
import yaml

from atlas_core import config, continuity, continuity_tasks, delivery, dependencies, handoff, skills, verification
from conftest import write_skill
from test_continuity import _base_cp, enable_continuity  # noqa: F401
from test_runner import api, env, set_yaml  # noqa: F401

REPO = Path(__file__).resolve().parents[1]
# The optional task fields a later version added; an old checkpoint has none of them.
FIELDS_25B = ("delivery_manifest", "retry_budget", "verification_categories", "plan_ref", "contribution_ref")


def _policy_schema() -> dict:
    return json.loads((REPO / "schemas" / "policy.schema.json").read_text())


def _legacy_profile() -> dict:
    """An agent profile exactly as 0.1.0/0.2.0 wrote it: everything the current schema allows, no `required:`."""
    return {
        "schema_version": 1,
        "id": "legacy",
        "name": "Legacy specialist",
        "description": "Written before the required field existed.",
        "instructions": "AGENT.md",
        "skills": ["shared-one"],
        "private_skills": ["own-one"],
        "execution": {"provider": "inherit", "model": "inherit"},
        "permissions": {},
    }


def _agent_dir(tmp_path: Path) -> Path:
    """An agent folder with one private skill and one reference, each carrying its own word."""
    d = tmp_path / "agent"
    own = write_skill(d / "skills", "own-one")
    (own / "SKILL.md").write_text((own / "SKILL.md").read_text() + "\nWORD-OWN\n")
    refs = d / "references"
    refs.mkdir(parents=True)
    (refs / "limits.md").write_text("WORD-REFERENCE\n")
    return d


def _installed_skill(tmp_path: Path, name: str = "shared-one") -> Path:
    folder = write_skill(tmp_path / "installed", name)
    (folder / "SKILL.md").write_text((folder / "SKILL.md").read_text() + "\nWORD-SHARED\n")
    return folder


def _shared(folder: Path | None, *, enabled: bool = True):
    """A `dependencies.approved`-style callable over one installed shared skill (None: not installed)."""
    def shared_callable(sid: str) -> dict | None:
        if folder is None:
            return None
        return {"id": sid, "path": str(folder), "valid": True, "enabled": enabled,
                "fingerprint": dependencies.fingerprint(folder), "newer": False}
    return shared_callable


def _part(report: dict, kind: str) -> dict:
    return next(p for p in report["parts"] if p["kind"] == kind)


# ------------------------------------------------- 1: legacy profiles without `required:`

def test_legacy_profile_without_required_passes_the_current_schema(atlas_env):
    profile = _legacy_profile()
    assert "required" not in profile
    assert config.schema_errors(atlas_env, "agent-profile", profile) == []


def test_legacy_profile_delivers_complete_when_every_markdown_part_fits(atlas_env, tmp_path):
    rep = delivery.collect(_legacy_profile(), _agent_dir(tmp_path), _shared(_installed_skill(tmp_path)), role="role text")
    assert rep["state"] == "complete" and rep["mandatory_complete"] is True and rep["mandatory_bytes"] == 0
    assert {p["kind"]: p["state"] for p in rep["parts"]} == {
        "role": "delivered", "skill": "delivered", "private_skill": "delivered", "reference": "delivered"}
    assert all(word in rep["text"] for word in ("WORD-SHARED", "WORD-OWN", "WORD-REFERENCE"))


def test_legacy_profile_with_non_text_assets_excluded_is_partial_and_mandatory_complete(atlas_env, tmp_path):
    folder = _installed_skill(tmp_path)
    (folder / "picture.bin").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00")          # a script or image: never sent
    rep = delivery.collect(_legacy_profile(), _agent_dir(tmp_path), _shared(folder), role="role text")
    assert rep["state"] == "partial" and rep["mandatory_complete"] is True
    assert rep["non_text_omitted_count"] == 1
    assets = _part(rep, "skill_files")
    assert assets["state"] == "unsupported" and "not sent or auto-executed" in assets["reason"]
    assert "WORD-REFERENCE" in rep["text"]                                     # the markdown still arrives


@pytest.mark.parametrize("state", ["missing", "disabled"])
def test_legacy_profile_with_a_withdrawn_shared_skill_is_partial_not_blocked(atlas_env, tmp_path, state):
    folder = None if state == "missing" else _installed_skill(tmp_path)
    rep = delivery.collect(_legacy_profile(), _agent_dir(tmp_path), _shared(folder, enabled=state != "disabled"), role="role text")
    assert _part(rep, "skill")["state"] == state
    assert rep["state"] == "partial" and rep["mandatory_complete"] is True and rep["blocked"] == []


def test_legacy_profile_overflow_omits_optional_parts_without_blocking(atlas_env, tmp_path):
    rep = delivery.collect(_legacy_profile(), _agent_dir(tmp_path), _shared(_installed_skill(tmp_path)),
                           role="role text", max_bytes=10)
    assert rep["state"] == "partial" and rep["mandatory_complete"] is True
    assert {p["kind"]: p["state"] for p in rep["parts"] if p["kind"] != "role"} == {
        "skill": "omitted", "private_skill": "omitted", "reference": "omitted"}


# ------------------------------------------------- 2: legacy 0.4.0 policy without `delivery.progressive`

LEGACY_040_POLICY = """\
# A 0.4.0 policy: delivery exists, but it never knew a `progressive` key.
schema_version: 1
max_timeout_seconds: 900
delivery:
  max_bytes: 30000
  shared_skills: approved
"""


def test_legacy_040_policy_without_progressive_inherits_the_default(atlas_env):
    doc = yaml.safe_load(LEGACY_040_POLICY)
    assert config.schema_errors(atlas_env, "policy", doc) == []
    (atlas_env.config / "policy.yaml").write_text(LEGACY_040_POLICY)
    p = config.policy(atlas_env)
    assert p["delivery"]["progressive"] == "auto"          # inherited from the shipped default, no schema error
    assert p["delivery"]["max_bytes"] == 30000             # the home's tighter value stays
    assert p["ignored"] == []


def test_a_policy_without_any_delivery_section_inherits_auto(atlas_env):
    p = config.policy(atlas_env)                           # the fixture policy has no delivery block at all
    assert p["delivery"]["progressive"] == "auto" and p["delivery"]["max_bytes"] == 60000


# ------------------------------------------------- 3: `progressive: "off"` keeps the exact legacy behaviour

def test_progressive_off_preserves_the_exact_legacy_omitted_behavior(atlas_env, tmp_path):
    set_yaml(atlas_env.config / "policy.yaml", lambda d: d.update(delivery={"progressive": "off"}))
    pol = config.policy(atlas_env)
    assert pol["delivery"]["progressive"] == "off"
    # The runner's rule reads exactly this: "off" means collect() runs with progressive=False.
    assert (pol["delivery"].get("progressive", "auto") != "off") is False
    profile, agent_dir = _legacy_profile(), _agent_dir(tmp_path)
    shared = _shared(_installed_skill(tmp_path))
    legacy = delivery.collect(profile, agent_dir, shared, role="role text", max_bytes=10, progressive=False)
    assert "progressive_items" not in legacy               # the pre-2.5B report shape
    assert legacy["progressive_count"] == 0 and legacy["progressive_bytes"] == 0
    assert legacy["state"] == "partial" and legacy["mandatory_complete"] is True
    for kind in ("skill", "private_skill", "reference"):
        part = _part(legacy, kind)
        assert part["state"] == "omitted" and part["delivery_method"] == "none"
        assert re.fullmatch(r"\d+ bytes, \d+ left of 10", part["reason"])     # the exact legacy reason
    assert "WORD-" not in legacy["text"]
    # The same data with progressive=True exposes the overflow instead of losing it.
    prog = delivery.collect(profile, agent_dir, shared, role="role text", max_bytes=10, progressive=True)
    assert prog["progressive_count"] == 3 and len(prog["progressive_items"]) == 3
    assert all(_part(prog, k)["state"] == "available_on_demand" for k in ("skill", "private_skill", "reference"))


# ------------------------------------------------- 4: continuity.mode "off" (default) is inert

def test_continuity_off_creates_no_tasks_json_and_leaves_ordinary_handoff_alone(env):
    assert continuity_tasks.settings(env.paths)["mode"] == "off"
    h = handoff.update(env.paths, str(env.proj), 0, {"Objective": "ordinary handoff still works"}, by="claude")
    assert h["version"] == 1 and (env.proj / ".ai" / "handoff.md").is_file()
    res = continuity.resume(env.paths, str(env.proj), caller="claude")
    assert res["enabled"] is False and res["mode"] == "off" and res["authorization_granted"] is False
    assert res["handoff"]["exists"] is True and res["handoff"]["version"] == 1
    assert res["handoff"]["sections"]["Objective"] == "ordinary handoff still works"
    with pytest.raises(Exception) as ei:
        continuity.checkpoint(env.paths, str(env.proj), 0, _base_cp(), by="claude")
    assert ei.value.code == "continuity_disabled"
    with pytest.raises(Exception) as ei:
        continuity.verify_task(env.paths, str(env.proj), "t-x", by="claude")
    assert ei.value.code == "continuity_disabled"
    continuity_tasks.record_run(env.paths, str(env.proj), {"job_id": "j_" + "0" * 16, "status": "succeeded"})
    assert not (env.proj / ".ai" / "tasks.json").exists()  # zero writes, even through the auto-mode hook
    cdir = env.paths.state / "continuity"
    assert not cdir.exists() or not any(cdir.rglob("*.json"))


# ------------------------------------------------- 5: manual mode reads a legacy 2.5A.4 checkpoint

def test_manual_mode_resumes_and_verifies_a_legacy_25a4_checkpoint(env):
    enable_continuity(env)                                 # continuity.mode: manual
    assert continuity_tasks.settings(env.paths)["mode"] == "manual"
    cp = continuity.checkpoint(env.paths, str(env.proj), 0, _base_cp("Legacy 2.5A.4 plan", tasks=[
        {"id": "t-legacy", "title": "Write the artifact", "kind": "local", "state": "pending",
         "expected_artifacts": [{"path": "out.json", "format": "json"}]},
    ]), by="claude", owner_id="cl-1", claim=True)
    token = cp["lease_token"]
    (env.proj / "out.json").write_text(json.dumps({"ok": True}))
    # The document on disk is exactly what 2.5A.4 wrote: none of the optional 2.5B task fields.
    tp = env.proj / ".ai" / "tasks.json"
    doc = json.loads(tp.read_text())
    for field in FIELDS_25B:
        doc["tasks"][0].pop(field, None)
    tp.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n")
    res = continuity.resume(env.paths, str(env.proj), caller="claude")
    assert res["enabled"] is True and res["mode"] == "manual" and res["has_tasks"] is True
    assert res["ownership_inconsistent"] is False and res["version"] == 1
    task = res["tasks"][0]
    assert task["id"] == "t-legacy" and task["state"] == "pending"
    assert all(field not in task for field in FIELDS_25B)
    v = continuity.verify_task(env.paths, str(env.proj), "t-legacy", by="claude", lease_token=token)
    assert v["task_state"] == "verified" and v["verification"]["ok"] is True
    assert json.loads(tp.read_text())["tasks"][0]["state"] == "verified"


# ------------------------------------------------- 6: manual mode accepts and round-trips the 2.5B fields

def test_manual_mode_25b_optional_fields_are_accepted_and_round_trip(env):
    enable_continuity(env)
    cats = list(verification.VERIFICATION_CATEGORIES[:2])
    task = {
        "id": "t-link", "title": "Linked task", "kind": "local", "state": "pending",
        "expected_artifacts": [{"path": "out.json", "format": "json"}],
        "delivery_manifest": {"artifacts": ["out.json"], "notes": "synthetic"},
        "retry_budget": {"max_retries": 3, "retries_used": 0},
        "verification_categories": cats,
        "plan_ref": "plan-25b", "contribution_ref": "contrib-25b",
    }
    cp = continuity.checkpoint(env.paths, str(env.proj), 0, _base_cp("2.5B links", tasks=[task]),
                               by="claude", owner_id="cl-1", claim=True)
    token = cp["lease_token"]
    tp = env.proj / ".ai" / "tasks.json"

    def stored_task() -> dict:
        return json.loads(tp.read_text())["tasks"][0]

    assert stored_task()["delivery_manifest"] == task["delivery_manifest"]
    assert stored_task()["retry_budget"] == task["retry_budget"]
    assert stored_task()["verification_categories"] == cats
    assert stored_task()["plan_ref"] == "plan-25b" and stored_task()["contribution_ref"] == "contrib-25b"
    # resume preserves every optional field for the next harness
    rt = continuity.resume(env.paths, str(env.proj), caller="claude")["tasks"][0]
    assert rt["delivery_manifest"] == task["delivery_manifest"] and rt["retry_budget"] == task["retry_budget"]
    assert rt["verification_categories"] == cats and rt["plan_ref"] == "plan-25b"
    assert rt["contribution_ref"] == "contrib-25b"
    # A second checkpoint under the lease keeps them untouched as well
    cp2 = continuity.checkpoint(env.paths, str(env.proj), cp["version"], _base_cp("2.5B links", tasks=[dict(task)]),
                                by="claude", owner_id="cl-1", lease_token=token)
    assert cp2["version"] == cp["version"] + 1
    again = stored_task()
    assert again["delivery_manifest"] == task["delivery_manifest"] and again["retry_budget"] == task["retry_budget"]
    assert again["verification_categories"] == cats
    assert again["plan_ref"] == "plan-25b" and again["contribution_ref"] == "contrib-25b"
    # Verification still works on top of the linked task
    (env.proj / "out.json").write_text(json.dumps({"ok": True}))
    v = continuity.verify_task(env.paths, str(env.proj), "t-link", by="claude",
                               lease_token=token, base_version=cp2["version"])
    assert v["task_state"] == "verified" and v["verification"]["ok"] is True


# ------------------------------------------------- 7: shared-skill pinning via dependencies.approved()

def _pin_shared_skill(atlas_env, name: str = "legacy-shared", extra: str = "") -> tuple[Path, str, Path]:
    """Install a shared skill in the home, then approve its current content the way `agents pin` does."""
    installed = write_skill(atlas_env.global_skills, name)
    if extra:
        (installed / "SKILL.md").write_text((installed / "SKILL.md").read_text() + extra)
    digest = dependencies.fingerprint(installed)
    at = dependencies.stored(atlas_env, name, digest)
    shutil.copytree(installed, at)
    return installed, digest, at


def _row(atlas_env, name: str = "legacy-shared") -> dict:
    return next(s for s in skills.list_skills(atlas_env) if s["id"] == name)


def test_a_missing_pin_is_reported_unapproved(atlas_env, tmp_path):
    write_skill(atlas_env.global_skills, "legacy-shared")
    row = _row(atlas_env)
    out = dependencies.approved(atlas_env, {}, row)        # a 0.1.0/0.2.0 record: no pins at all
    assert out["refused"] == ("unapproved", "this agent was approved without a fingerprint of it")
    assert "fingerprint" not in out and "newer" not in out
    assert dependencies.approved(atlas_env, None, row)["refused"][0] == "unapproved"
    # And the worker is told so, instead of silently getting the installed content.
    rep = delivery.collect({"skills": ["legacy-shared"]}, tmp_path / "no-agent",
                           lambda sid: dependencies.approved(atlas_env, {}, _row(atlas_env)))
    assert _part(rep, "skill")["state"] == "unapproved" and rep["state"] == "partial"


def test_a_valid_pin_returns_the_approved_copy_with_the_newer_flag(atlas_env):
    installed, digest, at = _pin_shared_skill(atlas_env, extra="\nWORD-OLD\n")
    rec = {dependencies.KEY: {"skill:legacy-shared": digest}}
    out = dependencies.approved(atlas_env, rec, _row(atlas_env))
    assert out["valid"] is True and out["fingerprint"] == digest
    assert out["path"] == str(at) != _row(atlas_env)["path"] and out["newer"] is False
    assert (at / "SKILL.md").read_text() == (installed / "SKILL.md").read_text()
    # A newer install never replaces the approved copy; the flag says so.
    (installed / "SKILL.md").write_text((installed / "SKILL.md").read_text() + "\nWORD-NEW\n")
    out2 = dependencies.approved(atlas_env, rec, _row(atlas_env))
    assert out2["newer"] is True and out2["path"] == str(at)
    assert "WORD-NEW" not in (at / "SKILL.md").read_text()
    # The worker receives the approved content, not the installed one.
    rep = delivery.collect({"skills": ["legacy-shared"]}, atlas_env.root / "no-agent",
                           lambda sid: dependencies.approved(atlas_env, rec, _row(atlas_env)))
    assert _part(rep, "skill")["state"] == "delivered"
    assert "WORD-OLD" in rep["text"] and "WORD-NEW" not in rep["text"]


def test_a_disabled_skill_is_withheld_regardless_of_its_pin(atlas_env, tmp_path):
    _installed, digest, _at = _pin_shared_skill(atlas_env, extra="\nWORD-OLD\n")
    rec = {dependencies.KEY: {"skill:legacy-shared": digest}}
    (atlas_env.config / "skills.yaml").write_text(yaml.safe_dump({"disabled": ["legacy-shared"]}))
    row = _row(atlas_env)
    assert row["enabled"] is False and dependencies.intact(atlas_env, "legacy-shared", digest)
    out = dependencies.approved(atlas_env, rec, row)      # returned as-is: no approved-copy path is offered
    assert out is row and "fingerprint" not in out and "newer" not in out
    rep = delivery.collect({"skills": ["legacy-shared"]}, tmp_path / "no-agent",
                           lambda sid: dependencies.approved(atlas_env, rec, row))
    assert _part(rep, "skill")["state"] == "disabled" and rep["state"] == "partial"
    assert rep["mandatory_complete"] is True and "WORD-OLD" not in rep["text"]


# ------------------------------------------------- 8: downgrade safety of the policy schema

def test_a_downgrade_to_010_020_rejects_new_policy_sections_explicitly():
    shipped = _policy_schema()
    # 0.1.0/0.2.0 shipped the policy schema before `delivery` existed, with additionalProperties: false.
    legacy = json.loads(json.dumps(shipped))
    del legacy["properties"]["delivery"]
    assert legacy["additionalProperties"] is False
    new_policy = {"schema_version": 1, "delivery": {"progressive": "auto", "max_bytes": 30000}}
    errs = [e.message for e in jsonschema.Draft202012Validator(legacy).iter_errors(new_policy)]
    assert errs and any("delivery" in m for m in errs)    # refused, never silently ignored
    # Even a 2.5A-era schema that knows `delivery` but not `progressive` rejects the new key.
    mid = json.loads(json.dumps(shipped))
    del mid["properties"]["delivery"]["properties"]["progressive"]
    assert not jsonschema.Draft202012Validator(mid).is_valid(new_policy)
    # The shipped 2.5B schema accepts it, and still refuses anything it does not know: a downgrade
    # requires removing the block explicitly (see the rollback note in docs/releasing.md and CHANGELOG).
    assert jsonschema.Draft202012Validator(shipped).is_valid(new_policy)
    assert shipped["additionalProperties"] is False
    assert shipped["properties"]["delivery"]["additionalProperties"] is False
    assert not jsonschema.Draft202012Validator(shipped).is_valid({"schema_version": 1, "future_section": {}})


# ------------------------------------------------- 9: unknown `delivery.progressive` values

@pytest.mark.parametrize("value", ["unsafe", "AUTO", "", 1, True, None, ["auto"]])
def test_an_unknown_progressive_value_is_rejected_by_the_shipped_schema(value):
    data = {"schema_version": 1, "delivery": {"progressive": value}}
    assert not jsonschema.Draft202012Validator(_policy_schema()).is_valid(data)


def test_an_unknown_progressive_value_refuses_the_whole_policy(atlas_env):
    errs = config.schema_errors(atlas_env, "policy", {"schema_version": 1, "delivery": {"progressive": "unsafe"}})
    assert errs and any("progressive" in e for e in errs)
    (atlas_env.config / "policy.yaml").write_text(
        yaml.safe_dump({"schema_version": 1, "delivery": {"progressive": "unsafe"}}))
    with pytest.raises(config.ConfigError):
        config.policy(atlas_env)                           # a typo can never pass unnoticed


# ------------------------------------------------- 10: MCP registry backward compatibility

def test_usable_mcp_servers_loads_valid_and_isolates_malformed_entries(atlas_env):
    reg = atlas_env.mcp_registry
    reg.parent.mkdir(parents=True, exist_ok=True)
    reg.write_text(yaml.safe_dump({"schema_version": 1, "servers": {
        "notes": {"transport": "stdio", "command": "/usr/bin/true", "tools": {"read": {}}},
        "broken-transport": {"transport": "carrier-pigeon", "command": "/usr/bin/true"},
        "missing-transport": {"command": "/usr/bin/true"},
        "old-style": {"transport": "stdio", "command": "/usr/bin/true", "legacy_key": "kept by 0.1.0, unknown now"},
    }}))
    good, bad = config.usable_mcp_servers(atlas_env)
    assert set(good) == {"notes"} and good["notes"]["transport"] == "stdio"
    assert set(bad) == {"broken-transport", "missing-transport", "old-style"}
    assert "transport" in bad["broken-transport"] and "transport" in bad["missing-transport"]
    assert "legacy_key" in bad["old-style"]
    # One bad entry never poisons the valid ones: the gateway keeps working with `good` alone.
    assert config.schema_errors(atlas_env, "mcp-registry", {"schema_version": 1, "servers": good}) == []


def test_usable_mcp_servers_on_an_empty_or_malformed_registry(atlas_env):
    good, bad = config.usable_mcp_servers(atlas_env)       # the initialized home ships an empty registry
    assert good == {} and bad == {}
    atlas_env.mcp_registry.write_text(yaml.safe_dump({"schema_version": 1, "servers": []}))
    with pytest.raises(config.ConfigError):
        config.usable_mcp_servers(atlas_env)


# ------------------------------------------------- 11: delivery.collect() with select=[]

def test_empty_selection_delivers_role_and_references_and_stays_complete(atlas_env, tmp_path):
    folder = _installed_skill(tmp_path)
    ad = _agent_dir(tmp_path)
    rep = delivery.collect(_legacy_profile(), ad, _shared(folder), role="role text", select=[])
    assert rep["state"] == "complete" and rep["selection"] == []
    assert rep["mandatory_complete"] is True and rep["blocked"] == []
    assert _part(rep, "role")["state"] == "delivered"
    assert _part(rep, "reference")["state"] == "delivered" and "WORD-REFERENCE" in rep["text"]
    for kind in ("skill", "private_skill"):
        part = _part(rep, kind)
        assert part["state"] == "not_selected" and part["selection_reason"] == "not_selected"
        assert part["reason"] == "the caller chose other skills"
    assert "WORD-SHARED" not in rep["text"] and "WORD-OWN" not in rep["text"]
    # The default (select=None) still delivers everything.
    full = delivery.collect(_legacy_profile(), ad, _shared(folder), role="role text")
    assert full["state"] == "complete" and full["selection"] is None


# ------------------------------------------------- 12: system_checks() on a fresh disposable home

def test_system_checks_on_a_fresh_disposable_home(tmp_path, monkeypatch):
    home = tmp_path / "fresh-home"
    home.mkdir()
    monkeypatch.setenv("ATLAS_HOME", str(tmp_path / "fresh-atlas"))
    monkeypatch.setenv("ATLAS_TARGET_HOME", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("ATLAS_COORDINATION_DIR", str(tmp_path / "coordination"))
    monkeypatch.delenv("ATLAS_DELEGATION_DEPTH", raising=False)
    a = api()
    a.init_home()
    p = a.P()
    assert str(p.root).startswith(str(tmp_path)) and str(p.home).startswith(str(tmp_path))
    assert a.list_agents() == [] and config.projects(p) == [] and not p.schedules.exists()
    rows = a.system_checks()
    assert rows and all(c["state"] in ("ok", "info", "problem") for c in rows)
    by_check = {c["check"]: c for c in rows}
    assert by_check["home"]["state"] == "ok" and by_check["home"]["detail"] == str(p.root)
    assert by_check["projects"]["state"] == "info" and "none registered" in by_check["projects"]["detail"]
    assert by_check["agents"]["state"] == "info" and "none yet" in by_check["agents"]["detail"]
    assert by_check["providers"]["state"] == "info" and "none is authorized" in by_check["providers"]["detail"]
