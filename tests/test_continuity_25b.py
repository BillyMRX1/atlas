"""Continuity: handoff, recovery, failure, session-binding and task-link scenarios.

Every project is a disposable tmp_path fixture; jobs are fake on-disk records, never paid models
and never the production ~/.atlas home.
"""
import json
import secrets

import pytest

from atlas_core import continuity, continuity_lease, continuity_tasks, verification
from test_continuity import _base_cp, _now_iso, enable_continuity  # noqa: F401
from test_runner import api, env  # noqa: F401


def _sid() -> str:
    return "sess_" + secrets.token_hex(8)


def fake_job(paths, status: str, exit_code=None) -> str:
    """A job record that already ended; continuity only ever reads it for reconciliation."""
    jid = "j_" + secrets.token_hex(8)
    paths.jobs.mkdir(parents=True, exist_ok=True)
    (paths.jobs / f"{jid}.json").write_text(json.dumps(
        {"job_id": jid, "status": status, "exit_code": exit_code, "agent": "whole"}))
    return jid


# ------------------------------------------------------- 1 & 2: graceful transfer, zero pasted tokens

def test_scenario_1_antigravity_to_codex_session_bound_transfer(env):
    enable_continuity(env)
    sa, sc = _sid(), _sid()
    api().continuity_checkpoint(str(env.proj), 0, _base_cp("Init"), by="antigravity", owner_id="ag-1")
    cp = api().continuity_claim(str(env.proj), caller="antigravity", owner_id="ag-1", session_id=sa)
    assert cp["lease_bound"] is True and cp["lease_binding"] == "session_file"
    tok = cp["lease_token"]
    # Source transfers using only its session binding; no token is pasted into the call or the result.
    tr = api().continuity_transfer(str(env.proj), cp["version"], to_harness="codex", to_owner_id="cx-1",
                                   by="antigravity", session_id=sa, reason="quota limit")
    assert tr["pending_acceptance"] is True and tr["ownership_status"] == "pending_acceptance"
    assert "lease_token" not in tr and tok not in json.dumps(tr)
    assert continuity_lease.lookup_session_binding(env.paths, env.proj, sa) is None  # source session locked out
    cl = api().continuity_claim(str(env.proj), caller="codex", owner_id="cx-1", session_id=sc)
    assert cl["accepted_handoff"] is True and cl["lease_token"] != tok
    assert tok not in (env.proj / ".ai" / "tasks.json").read_text()
    res = api().continuity_resume(str(env.proj), caller="codex", owner_id="cx-1", session_id=sc)
    assert res["ownership_status"] == "graceful_transfer_available" and res["can_graceful_transfer"] is True


def test_scenario_2_codex_to_antigravity_session_bound_transfer(env):
    enable_continuity(env)
    sc, sa = _sid(), _sid()
    api().continuity_checkpoint(str(env.proj), 0, _base_cp("Init"), by="codex", owner_id="cx-1")
    cp = api().continuity_claim(str(env.proj), caller="codex", owner_id="cx-1", session_id=sc)
    tok = cp["lease_token"]
    tr = api().continuity_transfer(str(env.proj), cp["version"], to_harness="antigravity", to_owner_id="ag-1",
                                   by="codex", session_id=sc, reason="context window full")
    assert tr["planner"]["owner_harness"] == "antigravity" and "lease_token" not in tr
    cl = api().continuity_claim(str(env.proj), caller="antigravity", owner_id="ag-1", session_id=sa)
    assert cl["accepted_handoff"] is True and cl["lease_token"] != tok
    # Destination can now mutate with its binding only
    cp2 = api().continuity_checkpoint(str(env.proj), cl["version"], _base_cp("Init", next_action="keep going"),
                                      by="antigravity", owner_id="ag-1", session_id=sa)
    assert cp2["version"] == cl["version"] + 1 and tok not in json.dumps(cp2)


# ------------------------------------------------------- 3: interrupted planner, accurate remaining tasks

def test_scenario_3_interrupted_planner_resume_shows_accurate_remaining(env):
    enable_continuity(env)
    api().continuity_checkpoint(str(env.proj), 0, _base_cp("Mid plan", tasks=[
        {"id": "t-done", "title": "Done", "kind": "local", "state": "accepted"},
        {"id": "t-verified", "title": "Verified", "kind": "local", "state": "verified"},
        {"id": "t-active", "title": "Active", "kind": "local", "state": "in_progress"},
        {"id": "t-todo", "title": "Todo", "kind": "local", "state": "pending"},
        {"id": "t-ext", "title": "Publish", "kind": "external_action", "state": "unknown"},
        {"id": "t-skip", "title": "Skipped", "kind": "local", "state": "cancelled"},
    ]), by="claude", claim=True)
    res = api().continuity_resume(str(env.proj), caller="codex")
    assert res["completed_tasks"] == ["t-done", "t-verified"]
    assert res["remaining_tasks"] == ["t-active", "t-todo"]
    assert next(t for t in res["tasks"] if t["id"] == "t-ext")["do_not_replay"] is True


# ------------------------------------------------------- 4: expired lease recovery

def test_scenario_4_expired_lease_recovery(env):
    enable_continuity(env, lease_seconds=60)
    api().continuity_checkpoint(str(env.proj), 0, _base_cp("Crash recovery"), by="claude", owner_id="c1", claim=True)
    # While the authoritative lease is active, expired recovery is refused
    with pytest.raises(Exception) as ei:
        api().continuity_recover(str(env.proj), 1, mode="expired", to_harness="codex", by="codex")
    assert ei.value.code == "planner_conflict"
    # Expire the authoritative private state and mirror it into the public doc (no inconsistency)
    tp = env.proj / ".ai" / "tasks.json"
    doc = json.loads(tp.read_text())
    lf = continuity_lease.lease_file(env.paths, env.proj)
    priv = json.loads(lf.read_text())
    past = _now_iso(-120)
    priv["lease_until"] = past
    lf.write_text(json.dumps(priv))
    doc["planner"]["lease_until"] = past
    tp.write_text(json.dumps(doc))
    rec = api().continuity_recover(str(env.proj), 1, mode="expired", to_harness="codex", to_owner_id="cx-1",
                                   by="codex", reason="lease expired")
    assert rec["handoff_kind"] == "recovery_expired" and rec["pending_acceptance"] is True
    assert "lease_token" not in rec


# ------------------------------------------------------- 5: owner-authorized recovery

def test_scenario_5_owner_authorized_recovery_requires_approval(env):
    enable_continuity(env)
    cp = api().continuity_checkpoint(str(env.proj), 0, _base_cp("Hung planner"), by="claude", owner_id="c1", claim=True)
    with pytest.raises(Exception) as ei:
        api().continuity_recover(str(env.proj), 1, mode="owner_authorized", to_harness="codex",
                                 to_owner_id="cx-1", owner_approved=False)
    assert ei.value.code == "approval_required"
    rec = api().continuity_recover(str(env.proj), 1, mode="owner_authorized", to_harness="codex",
                                   to_owner_id="cx-1", by="owner", owner_approved=True, reason="planner hung")
    assert rec["handoff_kind"] == "recovery_owner" and rec["pending_acceptance"] is True and "lease_token" not in rec
    # The old planner's token is revoked immediately
    with pytest.raises(Exception) as ei:
        api().continuity_checkpoint(str(env.proj), 2, _base_cp("Late"), by="claude", owner_id="c1",
                                    lease_token=cp["lease_token"])
    assert ei.value.code == "planner_conflict"


# ------------------------------------------------------- 6: interrupted worker (lost/failed job)

@pytest.mark.parametrize("status", ["lost", "failed"])
def test_scenario_6_interrupted_worker_never_reports_success(env, status):
    enable_continuity(env)
    jid = fake_job(env.paths, status)
    api().continuity_checkpoint(str(env.proj), 0, _base_cp("Worker died", tasks=[
        {"id": "t-w", "title": "Produce artifact", "kind": "local", "state": "executed", "job_id": jid,
         "expected_artifacts": [{"path": "never.json", "format": "json"}]},
    ]), by="claude")
    res = api().continuity_resume(str(env.proj), caller="codex")
    assert res["tasks"][0]["live_job"]["status"] == status
    assert res["tasks"][0]["verification"]["ok"] is False
    v = api().continuity_verify(str(env.proj), "t-w", by="claude")
    assert v["task_state"] == "failed" and v["verification"]["ok"] is False
    assert v["verification"]["process_ok"] is False and status in v["verification"]["process_error"]
    with pytest.raises(Exception) as ei:
        api().continuity_verify(str(env.proj), "t-w", accept=True, by="claude")
    assert ei.value.code == "verification_failed"


# ------------------------------------------------------- 7 & 10: exit 0 without verification / missing artifacts

def test_scenario_7_and_10_exit_zero_unverified_and_missing_artifacts(env):
    enable_continuity(env)
    api().continuity_checkpoint(str(env.proj), 0, _base_cp("Unverified", tasks=[
        {"id": "t-missing", "title": "Build bundle", "kind": "local", "state": "executed", "process_exit": 0,
         "expected_artifacts": [{"path": "missing.json", "format": "json"}]},
        {"id": "t-nochecks", "title": "Nothing declared", "kind": "local", "state": "executed", "process_exit": 0},
    ]), by="claude")
    # Read-only resume flags false success but never accepts the task
    res = api().continuity_resume(str(env.proj), caller="codex")
    by_id = {t["id"]: t for t in res["tasks"]}
    assert by_id["t-missing"]["state"] == "executed"
    assert by_id["t-missing"]["verification"]["ok"] is False
    assert by_id["t-missing"]["verification"]["false_success_detected"] is True
    # verify_task rejects the missing artifact outright (scenario 10)
    v = api().continuity_verify(str(env.proj), "t-missing", by="claude")
    assert v["task_state"] == "failed" and v["verification"]["ok"] is False
    # Exit 0 with no declared checks stays unaccepted and unverified
    v2 = api().continuity_verify(str(env.proj), "t-nochecks", by="claude")
    assert v2["task_state"] == "executed" and v2["verification"]["ok"] is False
    assert "no expected_artifacts" in v2["verification"]["reason"]
    with pytest.raises(Exception) as ei:
        api().continuity_verify(str(env.proj), "t-nochecks", accept=True, by="claude")
    assert ei.value.code == "invalid"


# ------------------------------------------------------- 8: duplicate claim rejected while lease active

def test_scenario_8_duplicate_claim_rejected(env):
    enable_continuity(env)
    s1, s2 = _sid(), _sid()
    api().continuity_checkpoint(str(env.proj), 0, _base_cp("Init"), by="antigravity", owner_id="ag-1")
    cp = api().continuity_claim(str(env.proj), caller="antigravity", owner_id="ag-1", session_id=s1)
    # A different harness without any credential cannot steal the lease
    with pytest.raises(Exception) as ei:
        api().continuity_claim(str(env.proj), caller="codex", owner_id="cx-1")
    assert ei.value.code == "planner_conflict"
    assert ei.value.details["ownership_status"] == "owner_recovery_required"
    # A second session of the SAME harness is also locked out (lease is bound to session s1)
    with pytest.raises(Exception) as ei:
        api().continuity_claim(str(env.proj), caller="antigravity", owner_id="ag-2", session_id=s2)
    assert ei.value.code == "planner_conflict"
    assert ei.value.details["ownership_status"] == "session_disconnected"
    res = api().continuity_resume(str(env.proj), caller="codex")
    assert res["ownership_status"] == "owner_recovery_required"
    assert cp["lease_token"] not in json.dumps(res)


# ------------------------------------------------------- 9 & 11: stale mutation and tampered public file

def test_scenario_9_stale_planner_mutation_rejected(env):
    enable_continuity(env)
    cp = api().continuity_checkpoint(str(env.proj), 0, _base_cp("Owned"), by="claude", owner_id="c1", claim=True)
    api().continuity_checkpoint(str(env.proj), 1, _base_cp("Owned"), by="claude", owner_id="c1",
                                lease_token=cp["lease_token"])
    # base_version mismatch is a plain optimistic-concurrency conflict
    with pytest.raises(Exception) as ei:
        api().continuity_checkpoint(str(env.proj), 1, _base_cp("Owned"), by="claude", owner_id="c1",
                                    lease_token=cp["lease_token"])
    assert ei.value.code == "conflict" and ei.value.details["current_version"] == 2
    # Tampered public planner (different harness) without matching private lease state is rejected
    tp = env.proj / ".ai" / "tasks.json"
    doc = json.loads(tp.read_text())
    doc["planner"]["owner_harness"] = "mallory"
    tp.write_text(json.dumps(doc))
    with pytest.raises(Exception) as ei:
        api().continuity_checkpoint(str(env.proj), 2, _base_cp("Owned"), by="claude", owner_id="c1",
                                    lease_token=cp["lease_token"])
    assert ei.value.code == "ownership_inconsistency"


def test_scenario_11_tampered_public_tasks_json_caught(env):
    enable_continuity(env)
    api().continuity_checkpoint(str(env.proj), 0, _base_cp("Authority"), by="antigravity", owner_id="ag-1", claim=True)
    tp = env.proj / ".ai" / "tasks.json"
    doc = json.loads(tp.read_text())
    priv = continuity_lease.read_private_lease(env.paths, env.proj)
    # Direct unit check: any planner field diverging from private state is an inconsistency
    tampered = {**doc["planner"], "owner_harness": "mallory"}
    assert continuity_lease.ownership_inconsistency(priv, tampered)
    assert continuity_lease.ownership_inconsistency(None, doc["planner"])  # public-only active lease claim
    # End to end: resume reports it, claim and checkpoint fail closed
    doc["planner"]["owner_harness"] = "mallory"
    tp.write_text(json.dumps(doc))
    res = api().continuity_resume(str(env.proj), caller="codex")
    assert res["ownership_inconsistent"] is True and "owner_harness" in res["ownership_inconsistency_reason"]
    with pytest.raises(Exception) as ei:
        api().continuity_claim(str(env.proj), caller="codex")
    assert ei.value.code == "ownership_inconsistency"
    with pytest.raises(Exception) as ei:
        api().continuity_checkpoint(str(env.proj), 1, _base_cp("Bypass"), by="antigravity")
    assert ei.value.code == "ownership_inconsistency"
    # Deleting private state while the public file claims an active lease also fails closed
    lf = continuity_lease.lease_file(env.paths, env.proj)
    lf.unlink()
    doc["planner"]["status"] = "active"
    tp.write_text(json.dumps(doc))
    assert api().continuity_resume(str(env.proj), caller="codex")["ownership_inconsistent"] is True
    with pytest.raises(Exception) as ei:
        api().continuity_claim(str(env.proj), caller="codex")
    assert ei.value.code == "ownership_inconsistency"


# ------------------------------------------------------- 12: lost MCP gateway process

def test_scenario_12_lost_mcp_gateway_diagnosis_never_crashes(env):
    enable_continuity(env)
    api().continuity_checkpoint(str(env.proj), 0, _base_cp("Init"), by="codex", owner_id="cx-1")
    cp = api().continuity_claim(str(env.proj), caller="codex", owner_id="cx-1")
    tok = cp["lease_token"]
    priv = continuity_lease.read_private_lease(env.paths, env.proj)
    doc_planner = json.loads((env.proj / ".ai" / "tasks.json").read_text())["planner"]
    # Gateway alive: the in-memory credential resolves ownership without exposing it
    d = continuity_lease.diagnose_ownership(env.paths, env.proj, priv, doc_planner, caller="codex", bound_token=tok)
    assert d["ownership_status"] == "graceful_transfer_available" and d["lease_binding"] == "gateway_memory"
    # Gateway process died: the in-memory lease is gone -> actionable diagnosis, no crash
    d2 = continuity_lease.diagnose_ownership(env.paths, env.proj, priv, doc_planner, caller="codex")
    assert d2["ownership_status"] == "credential_unavailable" and d2["can_graceful_transfer"] is False
    assert "Do NOT wait" in d2["recovery_guidance"]
    # A stale session binding (lease rotated away) is diagnosed as session_disconnected
    stale = _sid()
    continuity_lease.bind_session(env.paths, env.proj, stale, caller="codex", lease_id="ls_old",
                             generation=1, lease_token="lt_rotated_away", lease_until=priv["lease_until"])
    d3 = continuity_lease.diagnose_ownership(env.paths, env.proj, priv, doc_planner, caller="codex", session_id=stale)
    assert d3["ownership_status"] == "session_disconnected" and d3["caller_holds_bound_lease"] is False
    # Mutating without the lost credential fails cleanly with a planner conflict
    with pytest.raises(Exception) as ei:
        api().continuity_checkpoint(str(env.proj), cp["version"], _base_cp("Init"), by="codex", owner_id="cx-1")
    assert ei.value.code == "planner_conflict"
    assert tok not in json.dumps(d) + json.dumps(d2) + json.dumps(d3)


# ------------------------------------------------------- 13: short-lived CLI sessions share the env session

def test_scenario_13_short_lived_cli_sessions_share_env_session(env, monkeypatch):
    enable_continuity(env)
    sid = "cli_" + secrets.token_hex(8)
    monkeypatch.setenv(continuity_lease.ENV_SESSION_VAR, sid)
    assert continuity_lease.env_session_id() == sid
    # Malformed/short env values are rejected, never silently trusted
    monkeypatch.setenv(continuity_lease.ENV_SESSION_VAR, "short")
    assert continuity_lease.env_session_id() is None
    monkeypatch.setenv(continuity_lease.ENV_SESSION_VAR, sid)
    bound = continuity_lease.resolve_cli_session_id("claude")
    assert bound == f"env:{sid}"
    # Invocation 1: seed, claim and bind
    api().continuity_checkpoint(str(env.proj), 0, _base_cp("Init"), by="claude", owner_id="cl-1")
    c1 = api().continuity_claim(str(env.proj), caller="claude", owner_id="cl-1", session_id=bound)
    assert c1["lease_bound"] is True and c1["lease_binding"] == "session_file"
    tok = c1["lease_token"]
    # Invocation 2 (a fresh process, same env session): renew WITHOUT passing any token
    (env.proj / "ok.json").write_text(json.dumps({"ok": True}))
    c2 = api().continuity_checkpoint(str(env.proj), c1["version"], _base_cp("Init", tasks=[
        {"id": "t1", "title": "Check", "kind": "local", "state": "executed", "process_exit": 0,
         "expected_artifacts": [{"path": "ok.json", "format": "json", "expected_values": {"ok": True}}]},
    ]), by="claude", owner_id="cl-1", claim=True, session_id=bound)
    assert c2["lease_renewed"] is True and c2["lease_token"] == tok
    # Invocation 3: verify through the binding alone
    v = api().continuity_verify(str(env.proj), "t1", by="claude", session_id=bound)
    assert v["task_state"] == "verified"
    # A different CLI process (different session id) cannot take over
    with pytest.raises(Exception) as ei:
        api().continuity_claim(str(env.proj), caller="claude", owner_id="cl-2", session_id=_sid())
    assert ei.value.code == "planner_conflict"
    assert tok not in (env.proj / ".ai" / "tasks.json").read_text()


# ------------------------------------------------------- 14: mixed CLI + MCP usage, no raw token exposure

def test_scenario_14_mixed_cli_and_mcp_shares_session_without_lease_token(env, monkeypatch):
    enable_continuity(env)
    sid_cli = _sid()
    monkeypatch.setenv(continuity_lease.ENV_SESSION_VAR, sid_cli)
    # CLI side claims with a session binding
    cp = api().continuity_checkpoint(str(env.proj), 0, _base_cp("Mixed usage"), by="antigravity",
                                     owner_id="ag-1", claim=True, session_id=continuity_lease.env_session_id())
    tok = cp["lease_token"]
    # MCP gateway side holds the same credential in memory; resume sees it without a token
    r = api().continuity_resume(str(env.proj), caller="antigravity", bound_token=tok)
    assert r["ownership_status"] == "graceful_transfer_available" and r["lease_binding"] == "gateway_memory"
    # Graceful transfer from the MCP side using the session-bound credential; no token in the result
    tr = api().continuity_transfer(str(env.proj), cp["version"], to_harness="codex", to_owner_id="cx-1",
                                   by="antigravity", session_id=continuity_lease.env_session_id(), reason="switch")
    assert tr["pending_acceptance"] is True
    assert "lease_token" not in tr and "lt_" not in json.dumps(tr) and tok not in json.dumps(tr)
    # Destination MCP session accepts with its own binding, zero pasted tokens
    sid_mcp = _sid()
    cl = api().continuity_claim(str(env.proj), caller="codex", owner_id="cx-1", session_id=sid_mcp)
    assert cl["accepted_handoff"] is True and cl["lease_bound"] is True
    res = api().continuity_resume(str(env.proj), caller="codex", session_id=sid_mcp)
    assert res["ownership_status"] == "graceful_transfer_available" and res["can_graceful_transfer"] is True
    # The raw token never lands in the untrusted public file
    assert tok not in (env.proj / ".ai" / "tasks.json").read_text()


# ------------------------------------------------------- 15: optional 2.5B task links

def test_scenario_15_task_links_accepted_and_invalid_rejected(env):
    enable_continuity(env)
    cats = list(verification.VERIFICATION_CATEGORIES[:2])
    api().continuity_checkpoint(str(env.proj), 0, _base_cp("2.5B links", tasks=[{
        "id": "t-link", "title": "Linked task", "kind": "local", "state": "pending",
        "delivery_manifest": {"artifacts": ["out.json"], "notes": "synthetic"},
        "retry_budget": {"max_retries": 3, "retries_used": 0},
        "verification_categories": cats,
        "plan_ref": "plan-25b", "contribution_ref": "contrib-25b",
    }]), by="claude")
    t = json.loads((env.proj / ".ai" / "tasks.json").read_text())["tasks"][0]
    assert t["delivery_manifest"] == {"artifacts": ["out.json"], "notes": "synthetic"}
    assert t["retry_budget"] == {"max_retries": 3, "retries_used": 0}
    assert t["verification_categories"] == cats
    assert t["plan_ref"] == "plan-25b" and t["contribution_ref"] == "contrib-25b"
    for bad, why in (
        ({"verification_categories": ["not_a_category"]}, "verification_categories"),
        ({"delivery_manifest": ["not", "a", "dict"]}, "delivery_manifest"),
        ({"plan_ref": ""}, "plan_ref"),
    ):
        with pytest.raises(Exception) as ei:
            api().continuity_checkpoint(str(env.proj), 1, _base_cp("2.5B links", tasks=[
                {"id": "t-bad", "title": "Bad", "kind": "local", "state": "pending", **bad}]), by="claude")
        assert ei.value.code == "invalid" and why in str(ei.value)
    # The rejected checkpoint left the valid v1 document untouched
    assert json.loads((env.proj / ".ai" / "tasks.json").read_text())["version"] == 1


# ------------------------------------------------------- 16: continuity.mode = "off" is completely inert

def test_scenario_16_off_mode_is_completely_inert(env):
    assert continuity_tasks.settings(env.paths)["mode"] == "off"
    res = api().continuity_resume(str(env.proj), caller="claude")
    assert res["enabled"] is False and res["mode"] == "off" and res["authorization_granted"] is False
    with pytest.raises(Exception) as ei:
        api().continuity_checkpoint(str(env.proj), 0, _base_cp("Inert"), by="claude", claim=True)
    assert ei.value.code == "continuity_disabled"
    # Even the auto-mode record hook stays silent when continuity is off
    continuity_tasks.record_run(env.paths, str(env.proj), {"job_id": "j_" + "0" * 16, "status": "succeeded"})
    assert not (env.proj / ".ai" / "tasks.json").exists()
    cdir = env.paths.state / "continuity"
    assert not cdir.exists() or not any(cdir.rglob("*.json"))
