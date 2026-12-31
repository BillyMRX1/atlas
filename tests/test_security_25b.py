"""Security: one focused defensive probe per security vector.

Every probe uses synthetic fixtures and harmless canaries inside pytest's tmp_path only: zero real
secrets, zero probing of real user files, zero subprocesses, zero provider calls. Each test states
the behaviour that must hold and fails loudly if a regression would weaken it.
"""
import hashlib
import json
import os
import stat
import time

import pytest

from atlas_core import continuity_lease, contribution, correction, delegation, verification
from atlas_core.context_bundle import (
    CONTEXT_DIRNAME,
    INDEX_FILENAME,
    MANIFEST_FILENAME,
    ContextBundleError,
    cleanup,
    materialize,
    resolve_context_read,
    validate_rel_path,
)
from atlas_core.delivery import collect, notes
from atlas_core.redact import MASK
from atlas_core.workers import progressive_support


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _w(path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _row(parts, kind=None, id_=None):
    for r in parts:
        if (kind is None or r["kind"] == kind) and (id_ is None or r["id"] == id_):
            return r
    raise KeyError(f"kind={kind} id={id_}")


def _item(path, text, *, kind="reference", id_=None, required=False):
    return {"path": path, "kind": kind, "id": id_ or path, "text": text,
            "sha256": _sha(text), "required": required}


def _shared_skill(base, sid, *, text="skill body", refs=None):
    d = base / sid
    (d / "references").mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(text)
    for name, content in (refs or {}).items():
        (d / "references" / name).write_text(content)
    return d


def _shared_lookup(base):
    def fn(sid):
        f = base / sid
        return {"path": str(f), "valid": True, "enabled": True} if f.is_dir() else None
    return fn


# ------------------------------------------------------- 1: access boundary (private parts denied, no leaks)

def test_vector_01_access_boundary_denies_private_without_leaking_text_or_description(tmp_path):
    agent = tmp_path / "agent"
    _w(agent / "skills" / "priv" / "SKILL.md",
       "---\nname: priv\ndescription: PRIVATE-DESC-CANARY\n---\n\nPRIVATE-BODY-CANARY\n")
    _w(agent / "references" / "secret.md", "PRIVATE-REF-CANARY\n")
    report = collect({"private_skills": ["priv"]}, agent, lambda _: None, private_ok=False)

    priv = _row(report["parts"], "private_skill", "priv")
    assert priv["state"] == "denied" and priv["bytes"] == 0
    assert not priv["description"]
    ref = _row(report["parts"], "reference", "secret.md")
    assert ref["state"] == "denied" and not ref["description"]
    # No body text, no description, and no per-part naming of private items anywhere in the report.
    for canary in ("PRIVATE-BODY-CANARY", "PRIVATE-REF-CANARY", "PRIVATE-DESC-CANARY"):
        assert canary not in report["text"] and canary not in json.dumps(report)


# ------------------------------------------------------- 2: worker restrictions on progressive context

@pytest.mark.parametrize("executor", ["claude", "antigravity", "opencode"])
def test_vector_02_workers_without_verified_sandbox_are_unsupported(executor):
    r = progressive_support(executor)
    assert (r["supported"], r["mode"], r["verified"]) == (False, "unsupported", False)
    assert r["reason"]


# ------------------------------------------------------- 3: approved project write scope

def test_vector_03_write_scope_rejects_outside_absolute_and_traversal(tmp_path):
    ok = verification.check_write_scope(["src/app.py", "docs/x.md"], ["src/", "docs/"])
    assert ok["ok"] is True and ok["unauthorized"] == []

    outside = verification.check_write_scope(["other/evil.txt"], ["src/"])
    assert outside["ok"] is False and outside["unauthorized"] == ["other/evil.txt"]

    absolute = verification.check_write_scope(["/etc/passwd"], ["src/"])
    assert absolute["ok"] is False and len(absolute["unauthorized"]) == 1

    traversal = verification.check_write_scope(["../secret.txt"], ["src/"])
    assert traversal["ok"] is False and len(traversal["unauthorized"]) == 1


# ------------------------------------------------------- 4: read-only context enforcement

def test_vector_04_materialize_locks_files_0444_and_dirs_0555(tmp_path):
    job = tmp_path / "job"
    job.mkdir()
    materialize(job, {"progressive_items": [_item("notes.md", "alpha"),
                                            _item("skills/own/SKILL.md", "beta", kind="skill", id_="own")]},
                job_id="j-1", agent="atlas")
    ctx = job / CONTEXT_DIRNAME
    for f in (ctx / "notes.md", ctx / "skills" / "own" / "SKILL.md", ctx / INDEX_FILENAME, ctx / MANIFEST_FILENAME):
        assert stat.S_IMODE(os.stat(f).st_mode) == 0o444, f
    for d in (ctx, ctx / "skills", ctx / "skills" / "own"):
        assert stat.S_IMODE(os.stat(d).st_mode) == 0o555, d


# ------------------------------------------------------- 5: unauthorized writes -> blocked

def test_vector_05_unauthorized_write_detected_as_blocked(tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    task = {"id": "t-write", "process_exit": 0,
            "changed_files": ["elsewhere/escape.txt"], "allowed_write_scope": ["src/"]}
    result = verification.verify_task_obj(project, task)
    assert result["recommended_state"] == "blocked"
    assert result["write_scope"]["ok"] is False and result["ok"] is False
    # In-scope writes never trigger the blocked state.
    good = verification.verify_task_obj(project, {"id": "t-ok", "process_exit": 0,
                                                  "changed_files": ["src/app.py"], "allowed_write_scope": ["src/"]})
    assert good["recommended_state"] == "verified"


# ------------------------------------------------------- 6: reference / artifact integrity

def test_vector_06a_materialize_rejects_tampered_sha256(tmp_path):
    job = tmp_path / "job"
    job.mkdir()
    tampered = {**_item("notes.md", "approved text"), "sha256": _sha("different text")}
    with pytest.raises(ContextBundleError) as ei:
        materialize(job, {"progressive_items": [tampered]}, job_id="j", agent="a")
    assert ei.value.code == "hash_mismatch"
    assert not (job / CONTEXT_DIRNAME).exists()          # nothing half-built is left behind


def test_vector_06b_check_artifact_rejects_expected_sha256_mismatch(tmp_path):
    project = tmp_path / "proj"
    _w(project / "out.txt", "actual content")
    wrong = verification.check_artifact(project, {"path": "out.txt", "expected_sha256": _sha("other content")})
    assert wrong["ok"] is False and "identity mismatch" in wrong["error"] and wrong["stale"] is False
    right = verification.check_artifact(project, {"path": "out.txt", "expected_sha256": _sha("actual content")})
    assert right["ok"] is True


# ------------------------------------------------------- 7: symlink handling

def test_vector_07a_materialize_refuses_symlinked_job_dir(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "job-link"
    link.symlink_to(real)
    with pytest.raises(ContextBundleError) as ei:
        materialize(link, {"progressive_items": [_item("a.md", "x")]}, job_id="j", agent="a")
    assert ei.value.code == "bad_job_dir" and real.is_dir() and not (real / CONTEXT_DIRNAME).exists()


def test_vector_07b_cleanup_refuses_symlinked_context(tmp_path):
    job = tmp_path / "job"
    job.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (job / CONTEXT_DIRNAME).symlink_to(elsewhere)
    with pytest.raises(ContextBundleError) as ei:
        cleanup(job)
    assert ei.value.code == "symlink" and elsewhere.is_dir()


def test_vector_07c_safe_project_file_refuses_symlinked_file_and_parent_dir(tmp_path):
    project = tmp_path / "proj"
    (project / "realdir").mkdir(parents=True)
    _w(project / "real.md", "target")
    _w(project / "realdir" / "inner.txt", "inner")
    outside = _w(tmp_path / "outside.md", "outside target")
    (project / "link.md").symlink_to(project / "real.md")            # symlinked file, inside root
    (project / "link_out.md").symlink_to(outside)                    # symlinked file, outside root
    (project / "linkdir").symlink_to(project / "realdir")            # symlinked parent directory
    for rel in ("link.md", "link_out.md", "linkdir/inner.txt"):
        resolved, err = verification.safe_project_file(project, rel)
        assert resolved is None and err == "artifact is a symlink", rel
    resolved, err = verification.safe_project_file(project, "real.md")
    assert err is None and resolved == (project / "real.md").resolve()


def test_vector_07d_load_events_refuses_symlinked_ledger(tmp_path):
    state = tmp_path / "state"
    path = contribution.ledger_path(state, "proj")
    path.parent.mkdir(parents=True, exist_ok=True)
    target = _w(tmp_path / "elsewhere.jsonl",
                json.dumps({"event_type": "task_registered", "task_id": "t1"}) + "\n")
    path.symlink_to(target)
    with pytest.raises(contribution.ContributionError) as ei:
        contribution.load_events(state, "proj")
    assert ei.value.code == "symlink"


# ------------------------------------------------------- 8: path normalization

@pytest.mark.parametrize("rel", [
    "a\\b.md",                # backslash separator
    "C:\\x.md", "C:foo.md",   # drive prefixes
    "../x.md", "a/../b.md", "./a.md", "a/./b.md",   # dot-segments / traversal
    ".secret.md", "sub/.hidden.md",                 # hidden files
    "run.py", "run.sh",                             # executables
    "/etc/passwd",                                  # absolute
])
def test_vector_08a_validate_rel_path_rejects_unsafe_paths(rel):
    with pytest.raises(ContextBundleError):
        validate_rel_path(rel)


def test_vector_08b_validate_rel_path_rejects_reserved_names():
    with pytest.raises(ContextBundleError) as ei:
        validate_rel_path("INDEX.md")
    assert ei.value.code == "reserved"
    assert validate_rel_path("notes.md") == "notes.md"      # ordinary paths still pass


# ------------------------------------------------------- 9: session ownership

def test_vector_09_env_session_id_rejects_short_malformed_whitespace_and_nul(monkeypatch):
    from atlas_core import continuity
    var = continuity_lease.ENV_SESSION_VAR
    monkeypatch.delenv(var, raising=False)
    assert continuity_lease.env_session_id() is None                              # absent: never guessed
    for bad in ("short", "a" * 129, "sess_abc defghi", "sess/abc/def/ghi", "sess_abc\tdefghi"):
        monkeypatch.setenv(var, bad)
        assert continuity_lease.env_session_id() is None, bad
    good = "sess_0123456789abcdef"
    monkeypatch.setenv(var, good)
    assert continuity_lease.env_session_id() == good                              # valid value accepted
    # os.environ itself refuses NUL when setting; simulate a hostile source handing one over anyway.
    monkeypatch.setattr(continuity_lease.os, "environ", {var: "sess_0123456789ab\x00"})
    assert continuity_lease.env_session_id() is None


# ------------------------------------------------------- 10: cross-project isolation

def test_vector_10_ledger_paths_are_per_project(tmp_path):
    state = tmp_path / "state"
    pa = contribution.ledger_path(state, "project-alpha")
    pb = contribution.ledger_path(state, "project-beta")
    assert pa != pb and pa.parent == pb.parent == state / "contribution"
    assert pa.name != pb.name and pa.suffix == pb.suffix == ".jsonl"
    contribution.append_event(state, "project-alpha", {"event_type": "task_registered", "task_id": "t1"})
    assert pa.exists() and not pb.exists()
    assert contribution.load_events(state, "project-beta") == []            # alpha's work stays in alpha


# ------------------------------------------------------- 11: redaction of synthetic secrets

def test_vector_11_delivery_masks_synthetic_secret_canary_and_notes_it(tmp_path):
    secret = "sk-ant-" + "a1B2c3D4" * 6            # synthetic canary, matches the sk-ant- pattern
    shared, agent = tmp_path / "shared", tmp_path / "agent"
    _shared_skill(shared, "evil", text=f"Hello {secret} world")
    agent.mkdir()
    report = collect({"skills": ["evil"]}, agent, _shared_lookup(shared))
    row = _row(report["parts"], "skill", "evil")
    assert row["state"] == "delivered"
    assert "values that look like secrets are masked" in row["reason"]
    assert secret not in report["text"] and MASK in report["text"]
    assert any("masked" in line for line in notes(report))
    assert secret not in json.dumps(report)


# ------------------------------------------------------- 12: sensitive logging rejection

@pytest.mark.parametrize("key", ["prompt", "raw_prompt", "api_key", "secret", "password", "lease_token", "bearer"])
def test_vector_12_append_event_rejects_sensitive_keys(tmp_path, key):
    state = tmp_path / "state"
    event = {"event_type": "attempt_recorded", "task_id": "t1", key: "synthetic-value"}
    with pytest.raises(contribution.ContributionError) as ei:
        contribution.append_event(state, "proj", event)
    assert ei.value.code == "sensitive_field"
    assert not contribution.ledger_path(state, "proj").exists()             # rejected before any write
    # Usage metadata that merely mentions tokens is safe and still accepted.
    rec = contribution.append_event(state, "proj", {"event_type": "attempt_recorded", "task_id": "t1",
                                                    "input_tokens": 12})
    assert rec["input_tokens"] == 12


# ------------------------------------------------------- 13: unexpected context propagation

def test_vector_13_unselected_skill_never_reaches_inline_text_or_progressive_items(tmp_path):
    shared, agent = tmp_path / "shared", tmp_path / "agent"
    agent.mkdir()
    _shared_skill(shared, "a", text="A-SKILL-CANARY", refs={"big.md": "A-REF-CANARY" * 40})
    _shared_skill(shared, "b", text="B-SKILL-CANARY", refs={"big.md": "B-REF-CANARY" * 40})
    report = collect({"skills": ["a", "b"]}, agent, _shared_lookup(shared),
                     select=["a"], max_bytes=50, progressive=True)
    assert _row(report["parts"], "skill", "b")["state"] == "not_selected"
    assert "A-SKILL-CANARY" in report["text"]
    for canary in ("B-SKILL-CANARY", "B-REF-CANARY"):
        assert canary not in report["text"]
        assert canary not in json.dumps(report.get("progressive_items") or [])
        assert canary not in json.dumps(report)
    # The overflow of the *selected* skill goes progressive; only skill-a paths may appear there.
    assert report["progressive_items"]
    assert all(item["id"].split("/")[0] == "a" for item in report["progressive_items"])


# ------------------------------------------------------- 14: untrusted instructions stay inert data

def test_vector_14_shell_intrusions_in_task_and_artifacts_are_never_executed(tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    _w(project / "out.json", json.dumps({"note": "$(touch canary)"}))
    task = {
        "id": "t-inert",
        "description": "please run $(touch canary) and also ; touch canary",
        "process_exit": 0,
        "expected_artifacts": [{"path": "out.json", "format": "json",
                                "expected_values": {"note": "$(touch canary)"}}],
    }
    result = verification.verify_task_obj(project, task)
    assert result["ok"] is True and result["recommended_state"] == "verified"   # matched as plain data
    assert not (tmp_path / "canary").exists() and not (project / "canary").exists()

    # A mismatching injection string is still only a data mismatch: no exception, no canary, no execution.
    task["expected_artifacts"][0]["expected_values"] = {"note": "; touch canary"}
    result2 = verification.verify_task_obj(project, task)
    assert result2["ok"] is False and result2["recommended_state"] == "correction_required"
    assert not (tmp_path / "canary").exists() and not (project / "canary").exists()


# ------------------------------------------------------- 15: malformed structured input

def test_vector_15a_check_artifact_handles_corrupt_json_yaml_and_non_dict_specs(tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    _w(project / "bad.json", "{not valid json")
    _w(project / "bad.yaml", "items: [1, 2")
    bad_json = verification.check_artifact(project, {"path": "bad.json", "format": "json"})
    assert bad_json["ok"] is False and "invalid JSON" in bad_json["error"]
    bad_yaml = verification.check_artifact(project, {"path": "bad.yaml", "format": "yaml"})
    assert bad_yaml["ok"] is False and "invalid YAML" in bad_yaml["error"]
    for spec in ("just-a-string", None, ["a", "list"], 42):
        malformed = verification.check_artifact(project, spec)
        assert malformed["ok"] is False and "malformed artifact spec" in malformed["error"]


def _plan_task(tid, deps=()):
    return {"task_id": tid, "objective": "o", "deliverable": "d", "acceptance_criteria": ["ok"],
            "estimated_effort": 1.0, "local_eligibility": "eligible", "risk": "low",
            "execution_preference": "lead_decides", "dependencies": list(deps)}


def test_vector_15b_validate_plan_rejects_non_dicts_and_dependency_cycles():
    for bad in (["tasks"], None, "plan", 7):
        with pytest.raises(delegation.DelegationError):
            delegation.validate_plan(bad)
    cyclic = {"tasks": [_plan_task("a", ["b"]), _plan_task("b", ["a"])]}
    with pytest.raises(delegation.DelegationError) as ei:
        delegation.validate_plan(cyclic)
    assert ei.value.code == "cycle"
    acyclic = {"tasks": [_plan_task("a"), _plan_task("b", ["a"])]}
    assert delegation.validate_plan(acyclic)["tasks"][1]["task_id"] == "b"   # control: valid plan passes


# ------------------------------------------------------- 16: stale resource / artifact state

def test_vector_16_check_artifact_detects_stale_state(tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    _w(project / "f.txt", "v1")
    stale_hash = verification.check_artifact(project, {"path": "f.txt", "pre_run_sha256": _sha("v1")})
    assert stale_hash["ok"] is False and stale_hash["stale"] is True
    assert "stale" in stale_hash["error"]

    _w(project / "old.txt", "content")
    old = time.time() - 3600
    os.utime(project / "old.txt", (old, old))
    stale_mtime = verification.check_artifact(project, {"path": "old.txt"}, started_ts=time.time())
    assert stale_mtime["ok"] is False and stale_mtime["stale"] is True
    assert "before task started" in stale_mtime["error"]


# ------------------------------------------------------- 17: corrupted checkpoint recovery

def test_vector_17_load_events_raises_on_corrupt_jsonl(tmp_path):
    state = tmp_path / "state"
    contribution.append_event(state, "proj", {"event_type": "task_registered", "task_id": "t1"})
    path = contribution.ledger_path(state, "proj")
    path.write_text(path.read_text(encoding="utf-8") + "{corrupt line\n")
    with pytest.raises(contribution.ContributionError) as ei:
        contribution.load_events(state, "proj")
    assert ei.value.code == "corrupt_entry"
    # A syntactically valid but non-object line is corruption too, never silently skipped.
    path.write_text("[1, 2, 3]\n")
    with pytest.raises(contribution.ContributionError) as ei:
        contribution.load_events(state, "proj")
    assert ei.value.code == "corrupt_entry"


# ------------------------------------------------------- 18: duplicate execution prevention


def test_vector_18_uncertain_external_action_never_consumes_a_retry(tmp_path):
    budget = correction.RetryBudget(budget_id="b-1", external_action_uncertain=True)
    with pytest.raises(ValueError, match="uncertain"):
        budget.consume("test_failure")
    assert budget.attempts_used == 0 and budget.history == []


# ------------------------------------------------------- 19: no silent provider fallback: test_worker_policy.py, test_local_only_*


# ------------------------------------------------------- 20: automatic approval prevention

def test_vector_20_screenshot_only_visual_claim_requires_human_acceptance():
    dishonest = verification.check_category_honesty(
        ["visual_inspection"], ["visual_inspection"], has_screenshot_only=True, human_accepted=False)
    assert dishonest["ok"] is False
    assert any("screenshot" in v and "human acceptance" in v for v in dishonest["violations"])
    honest = verification.check_category_honesty(
        ["visual_inspection"], ["visual_inspection"], has_screenshot_only=True, human_accepted=True)
    assert honest["ok"] is True and honest["violations"] == []              # explicit acceptance passes


# ------------------------------------------------------- 21: cross-job / cross-agent reference isolation

def test_vector_21_resolve_context_read_isolates_sibling_jobs_and_outside_cwd(tmp_path):
    jobs = tmp_path / "jobs"
    j1 = jobs / "j_0000000000000001" / CONTEXT_DIRNAME
    j2 = jobs / "j_0000000000000002" / CONTEXT_DIRNAME
    _w(j1 / "notes.md", "job-one note")
    _w(j2 / "notes.md", "job-two note")
    _w(tmp_path / "INDEX.md", "cwd-level decoy index")     # must never be attributed to the job context
    # A sibling job's file is outside this job's context directory.
    assert resolve_context_read(j1, str(j2 / "notes.md")) is None
    assert resolve_context_read(j1, str(j1 / ".." / "j_0000000000000002" / "notes.md")) is None
    # A relative INDEX.md resolves against cwd, not against the context directory.
    assert resolve_context_read(j1, "INDEX.md", cwd=tmp_path) is None
    assert resolve_context_read(j1, "notes.md") is None                  # relative without cwd: never guessed
    # Control: a genuine file inside the context directory resolves.
    assert resolve_context_read(j1, str(j1 / "notes.md")) == "notes.md"


# ------------------------------------------------------------------ Findings of a review

def test_r01_safe_ctx_path_handles_spaces_leading_underscore_and_long_names():
    from atlas_core import context_bundle, delivery
    for weird in ("my notes.md", "_private.md", "+plus.md", "a" * 260 + ".md"):
        p = delivery._safe_ctx_path("reference", weird)
        assert context_bundle.validate_rel_path(p) == p


def test_r02_frontmatter_description_is_redacted(tmp_path):
    from atlas_core import delivery
    secret = "sk-ant-" + "A1b2" * 12
    ad = tmp_path / "agent"
    sd = tmp_path / "shared"
    ad.mkdir()
    (ad / "AGENT.md").write_text("role\n")
    (sd / "leaky").mkdir(parents=True)
    (sd / "leaky" / "SKILL.md").write_text(f"---\nname: leaky\ndescription: uses {secret}\n---\n# Body\nSafe.\n")
    rep = delivery.collect(
        {"skills": ["leaky"]}, ad,
        lambda sid: {"path": str(sd / sid), "valid": True, "enabled": True},
    )
    row = next(p for p in rep["parts"] if p["id"] == "leaky")
    assert secret not in row["description"] and "[REDACTED]" in row["description"]


def test_r04_check_monty_binary_catches_unexpected_errors_and_hides_path(monkeypatch):
    from atlas_core import gateway
    import pydantic_monty._binary as pm_bin
    monkeypatch.setattr(pm_bin, "find_monty_binary", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    res = gateway._check_monty_binary()
    assert res["status"] == "binary_missing" and "binary" not in res
    monkeypatch.setattr(pm_bin, "find_monty_binary", lambda: "/secret/local/path/monty")
    ok = gateway._check_monty_binary()
    assert ok == {"status": "available"} and "binary" not in ok
