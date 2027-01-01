"""Interoperability & ownership regression suite.

Covers real FastMCP Client (structured + text-only), real stdio MCP subprocesses,
short-lived subprocess session sharing via ATLAS_CONTINUITY_SESSION, redaction parity,
credential_redacted detection, stale-session revocation, CLI-to-MCP and MCP-to-CLI handoffs,
and the `atlas checkpoint` (no file arg) regression.
"""
from __future__ import annotations

import asyncio
import json
import os
import secrets
import subprocess
import sys
from pathlib import Path

import pytest
from fastmcp import Client
from fastmcp.client.transports import StdioTransport

from atlas_core import api as api_mod, gateway, redact
from test_runner import env, set_yaml  # noqa: F401


ROOT = Path(__file__).resolve().parents[1]
CORE = ROOT / "core"


def _enable_continuity(env, mode: str = "manual", lease_seconds: int = 1800) -> None:
    set_yaml(env.paths.config / "policy.yaml",
             lambda d: d.update(continuity={"mode": mode, "lease_seconds": lease_seconds, "compact_bytes": 6000}))


def _cp(title: str = "Interop objective", tasks: list[dict] | None = None) -> dict:
    return {
        "objective": {"original": title, "current": title, "revision": 1},
        "decisions": ["Keep edits inside project"],
        "tasks": tasks if tasks is not None else [
            {"id": "t1", "title": "Part 1", "kind": "local", "state": "executed", "process_exit": 0,
             "expected_artifacts": [{"path": "out.json", "format": "json", "expected_values": {"ok": True}}]},
            {"id": "t-pub", "title": "External publish", "kind": "external_action", "state": "unknown"},
        ],
        "next_action": "Finish remaining work",
    }


def _stdio_env(env, *, session_id: str | None = None) -> dict[str, str]:
    e = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "ATLAS_HOME": str(env.paths.root),
        "ATLAS_TARGET_HOME": str(env.paths.home),
        "PYTHONPATH": str(CORE),
        **{k: v for k, v in os.environ.items() if k.upper() == "SYSTEMROOT"},          # without it Windows starts no TLS
    }
    if session_id is not None:
        e["ATLAS_CONTINUITY_SESSION"] = session_id
    return e


def _mcp_transport(env, *, caller: str, mode: str = "direct", session_id: str | None = None) -> StdioTransport:
    return StdioTransport(
        command=sys.executable,
        args=["-P", "-m", "atlas_core.gateway", "--home", str(env.paths.root), "--caller", caller, "--mode", mode],
        env=_stdio_env(env, session_id=session_id),
    )


def _cli(env, caller: str, *args: str, session_id: str | None = None) -> subprocess.CompletedProcess:
    e = _stdio_env(env, session_id=session_id)
    return subprocess.run(
        [sys.executable, "-P", "-m", "atlas_core.cli", "--json", "--home", str(env.paths.root), "--caller", caller, *args],
        env=e, capture_output=True, text=True, timeout=30,
    )


def _text_json(res) -> dict:
    """Strictly parse ONLY TextContent (simulating a text-oriented MCP client)."""
    assert res.content and hasattr(res.content[0], "text")
    return json.loads(res.content[0].text)


def test_structured_and_text_redaction_parity_and_no_raw_token_leak(env):
    _enable_continuity(env)
    (env.proj / "out.json").write_text(json.dumps({"ok": True}))

    async def run():
        gw = gateway.build_gateway(caller="codex", mode="direct", paths=env.paths)
        async with Client(gw) as c:
            res = await c.call_tool("atlas_checkpoint", {
                "base_version": 0, "cwd": str(env.proj), "claim": True, "data": _cp(),
            })
            txt_obj = _text_json(res)
            sc_obj = res.structured_content
            assert sc_obj is not None
            assert txt_obj == sc_obj
            assert "lease_token" not in txt_obj and "lease_token" not in sc_obj
            assert "lt_" not in res.content[0].text and "lt_" not in json.dumps(sc_obj)
            assert txt_obj["lease_bound"] is True and txt_obj["lease_binding"] == "gateway_memory"
            assert txt_obj["ownership_status"] == "graceful_transfer_available"

    asyncio.run(run())

    # Direct parity check for arbitrary secret keys (no false positive on public keys)
    sample = {
        "api_token": "abc1234567890",
        "authorization_granted": False,
        "authoritative_planner": {"owner_harness": "codex"},
        "nested": [{"secret": "supersecret999"}],
    }
    red = redact.redact_like_text(sample)
    assert red["api_token"] == "[REDACTED]"
    assert red["nested"][0]["secret"] == "[REDACTED]"
    assert red["authorization_granted"] is False
    assert red["authoritative_planner"] == {"owner_harness": "codex"}


def test_text_only_mcp_client_full_lifecycle_without_tokens(env):
    _enable_continuity(env)
    (env.proj / "out.json").write_text(json.dumps({"ok": True}))

    async def run():
        gw1 = gateway.build_gateway(caller="codex", mode="direct", paths=env.paths)
        async with Client(gw1) as c1:
            r_init = _text_json(await c1.call_tool("atlas_handoff_resume", {"cwd": str(env.proj)}))
            assert r_init["ownership_status"] == "available"
            cp = _text_json(await c1.call_tool("atlas_checkpoint", {
                "base_version": 0, "cwd": str(env.proj), "claim": True, "data": _cp(),
            }))
            assert cp["version"] == 1 and cp["lease_bound"] is True
            r_own = _text_json(await c1.call_tool("atlas_handoff_resume", {"cwd": str(env.proj)}))
            assert r_own["ownership_status"] == "graceful_transfer_available"
            assert r_own["can_graceful_transfer"] is True
            ver = _text_json(await c1.call_tool("atlas_checkpoint", {
                "base_version": cp["version"], "cwd": str(env.proj), "action": "verify", "task_id": "t1",
            }))
            assert ver["task_state"] == "verified"
            acc = _text_json(await c1.call_tool("atlas_checkpoint", {
                "base_version": ver["version"], "cwd": str(env.proj), "action": "accept", "task_id": "t1",
            }))
            assert acc["task_state"] == "accepted"
            tr = _text_json(await c1.call_tool("atlas_checkpoint", {
                "base_version": acc["version"], "cwd": str(env.proj),
                "action": "transfer", "transfer_to": "antigravity", "reason": "done part1",
            }))
            assert tr["pending_acceptance"] is True and tr["ownership_status"] == "pending_acceptance"

            # Source gateway dropped its credential after transfer -> refused immediately
            with pytest.raises(Exception, match="pending acceptance"):
                await c1.call_tool("atlas_checkpoint", {
                    "base_version": tr["version"], "cwd": str(env.proj), "data": {"next_action": "stale"},
                })

        # Destination gateway accepts with zero tokens
        gw2 = gateway.build_gateway(caller="antigravity", mode="direct", paths=env.paths)
        async with Client(gw2) as c2:
            r_dest = _text_json(await c2.call_tool("atlas_handoff_resume", {"cwd": str(env.proj)}))
            assert r_dest["ownership_status"] == "pending_acceptance"
            cl = _text_json(await c2.call_tool("atlas_continuity_claim", {"cwd": str(env.proj)}))
            assert cl["accepted_handoff"] is True and "lease_token" not in cl and cl["lease_bound"] is True

    asyncio.run(run())


def test_persistent_gateway_isolates_competing_gateway_in_same_process(env, monkeypatch):
    _enable_continuity(env)
    monkeypatch.delenv("ATLAS_CONTINUITY_SESSION", raising=False)

    async def run():
        gw_a = gateway.build_gateway(caller="codex", mode="direct", paths=env.paths)
        gw_b = gateway.build_gateway(caller="codex", mode="direct", paths=env.paths)
        async with Client(gw_a) as ca, Client(gw_b) as cb:
            cp = _text_json(await ca.call_tool("atlas_checkpoint", {
                "base_version": 0, "cwd": str(env.proj), "claim": True, "data": _cp(),
            }))
            # Second gateway with SAME caller='codex' does NOT share gateway_memory credential
            r_b = _text_json(await cb.call_tool("atlas_handoff_resume", {"cwd": str(env.proj)}))
            assert r_b["ownership_status"] == "credential_unavailable"
            assert r_b["can_graceful_transfer"] is False
            assert "Do NOT wait" in r_b["recovery_guidance"]
            with pytest.raises(Exception, match="planner_conflict"):
                await cb.call_tool("atlas_checkpoint", {
                    "base_version": cp["version"], "cwd": str(env.proj), "data": {"next_action": "hijack"},
                })

    asyncio.run(run())


def test_redacted_placeholder_fails_promptly_with_actionable_error(env):
    _enable_continuity(env)

    async def run():
        gw = gateway.build_gateway(caller="codex", mode="direct", paths=env.paths)
        async with Client(gw) as c:
            cp = _text_json(await c.call_tool("atlas_checkpoint", {
                "base_version": 0, "cwd": str(env.proj), "claim": True, "data": _cp(),
            }))
            with pytest.raises(Exception) as ei:
                await c.call_tool("atlas_checkpoint", {
                    "base_version": cp["version"], "cwd": str(env.proj),
                    "action": "transfer", "transfer_to": "antigravity", "lease_token": "[REDACTED]",
                })
            msg = str(ei.value)
            assert "credential_redacted" in msg
            assert "Do NOT wait for lease expiration" in msg
            assert "--recover owner" in msg

    asyncio.run(run())


def test_short_lived_stdio_mcp_subprocesses_share_session_and_reject_competing(env):
    _enable_continuity(env)
    (env.proj / "out.json").write_text(json.dumps({"ok": True}))
    sess_a = "cs_" + secrets.token_hex(16)
    sess_b = "cs_" + secrets.token_hex(16)

    async def run():
        # Subprocess 1: claim + checkpoint
        async with Client(_mcp_transport(env, caller="codex", session_id=sess_a)) as c1:
            cp = _text_json(await c1.call_tool("atlas_checkpoint", {
                "base_version": 0, "cwd": str(env.proj), "claim": True, "data": _cp(),
            }))
            assert cp["lease_bound"] is True and cp["lease_binding"] == "session_file"
            assert "lt_" not in json.dumps(cp)

        # Subprocess 2 (SAME session_id): verify succeeds with zero tokens
        async with Client(_mcp_transport(env, caller="codex", session_id=sess_a)) as c2:
            r2 = _text_json(await c2.call_tool("atlas_handoff_resume", {"cwd": str(env.proj)}))
            assert r2["ownership_status"] == "graceful_transfer_available"
            ver = _text_json(await c2.call_tool("atlas_checkpoint", {
                "base_version": cp["version"], "cwd": str(env.proj), "action": "verify", "task_id": "t1",
            }))
            assert ver["task_state"] == "verified"

        # Subprocess 3 (DIFFERENT session_id, SAME caller='codex'): rejected with session_disconnected
        async with Client(_mcp_transport(env, caller="codex", session_id=sess_b)) as c3:
            r3 = _text_json(await c3.call_tool("atlas_handoff_resume", {"cwd": str(env.proj)}))
            assert r3["ownership_status"] == "session_disconnected"
            with pytest.raises(Exception, match="planner_conflict"):
                await c3.call_tool("atlas_checkpoint", {
                    "base_version": ver["version"], "cwd": str(env.proj), "data": {"next_action": "bad"},
                })

        # Subprocess 4 (MISSING session_id, SAME caller='codex'): rejected with session_disconnected
        async with Client(_mcp_transport(env, caller="codex", session_id=None)) as c4:
            r4 = _text_json(await c4.call_tool("atlas_handoff_resume", {"cwd": str(env.proj)}))
            assert r4["ownership_status"] == "session_disconnected"
            with pytest.raises(Exception, match="planner_conflict"):
                await c4.call_tool("atlas_checkpoint", {
                    "base_version": ver["version"], "cwd": str(env.proj), "data": {"next_action": "bad2"},
                })

        # Subprocess 5 (SAME session_id): graceful transfer to antigravity succeeds
        async with Client(_mcp_transport(env, caller="codex", session_id=sess_a)) as c5:
            tr = _text_json(await c5.call_tool("atlas_checkpoint", {
                "base_version": ver["version"], "cwd": str(env.proj),
                "action": "transfer", "transfer_to": "antigravity", "reason": "quota",
            }))
            assert tr["pending_acceptance"] is True

        # Subprocess 6 (old session_id after transfer): stale binding cleared & rejected
        async with Client(_mcp_transport(env, caller="codex", session_id=sess_a)) as c6:
            with pytest.raises(Exception, match="pending acceptance"):
                await c6.call_tool("atlas_checkpoint", {
                    "base_version": tr["version"], "cwd": str(env.proj), "data": {"next_action": "stale"},
                })

        # Unauthorized wrong harness trying to claim pending handoff addressed to antigravity
        async with Client(_mcp_transport(env, caller="claude", session_id="cs_" + secrets.token_hex(16))) as c_bad:
            with pytest.raises(Exception, match="addressed to 'antigravity'"):
                await c_bad.call_tool("atlas_continuity_claim", {"cwd": str(env.proj)})

    asyncio.run(run())


def test_stale_session_rejected_after_owner_recovery(env):
    _enable_continuity(env)
    sess_a = "cs_" + secrets.token_hex(16)

    async def phase1():
        async with Client(_mcp_transport(env, caller="codex", session_id=sess_a)) as c:
            return _text_json(await c.call_tool("atlas_checkpoint", {
                "base_version": 0, "cwd": str(env.proj), "claim": True, "data": _cp(),
            }))

    cp = asyncio.run(phase1())
    rec = api_mod.continuity_recover(
        str(env.proj), cp["version"], mode="owner_authorized",
        to_harness="antigravity", by="owner", reason="planner crashed", owner_approved=True,
    )
    assert rec["pending_acceptance"] is True
    # Destination accepts via API
    cl = api_mod.continuity_claim(str(env.proj), caller="antigravity", session_id="env:cs_" + secrets.token_hex(16))
    assert cl["accepted_handoff"] is True

    async def phase2():
        async with Client(_mcp_transport(env, caller="codex", session_id=sess_a)) as c:
            r = _text_json(await c.call_tool("atlas_handoff_resume", {"cwd": str(env.proj)}))
            assert r["ownership_status"] == "owner_recovery_required"
            with pytest.raises(Exception, match="planner_conflict"):
                await c.call_tool("atlas_checkpoint", {
                    "base_version": cl["version"], "cwd": str(env.proj), "data": {"next_action": "zombie"},
                })

    asyncio.run(phase2())


def test_mcp_to_cli_handoff_and_codemode_zero_tokens(env):
    """Exact Test B topology: Codex uses short-lived stdio MCP (direct + codemode) -> Antigravity uses CLI."""
    _enable_continuity(env)
    (env.proj / "out.json").write_text(json.dumps({"ok": True}))
    codex_sess = "cs_" + secrets.token_hex(16)
    agy_sess = "cs_" + secrets.token_hex(16)

    async def codex_side():
        # Step 1: claim + checkpoint via codemode execute()
        async with Client(_mcp_transport(env, caller="codex", mode="codemode", session_id=codex_sess)) as cm:
            r_cm = await cm.call_tool("execute", {
                "code": (
                    f'return await call_tool("atlas_checkpoint", '
                    f'{{"base_version": 0, "cwd": {repr(str(env.proj))}, "claim": True, '
                    f'"data": {repr(_cp())}}})'
                )
            })
            assert "lt_" not in r_cm.content[0].text
            cm_data = json.loads(r_cm.content[0].text)
            assert cm_data["lease_bound"] is True and cm_data["lease_binding"] == "session_file"
        # Step 2: separate direct subprocess gracefully transfers to antigravity with zero tokens
        async with Client(_mcp_transport(env, caller="codex", mode="direct", session_id=codex_sess)) as cd:
            r_res = _text_json(await cd.call_tool("atlas_handoff_resume", {"cwd": str(env.proj)}))
            assert r_res["ownership_status"] == "graceful_transfer_available"
            tr = _text_json(await cd.call_tool("atlas_checkpoint", {
                "base_version": r_res["version"], "cwd": str(env.proj),
                "action": "transfer", "transfer_to": "antigravity", "reason": "Test B handoff",
            }))
            assert tr["pending_acceptance"] is True
            return tr["version"]

    v_tr = asyncio.run(codex_side())

    # Antigravity side (real CLI subprocesses, zero tokens passed!)
    r_show = _cli(env, "antigravity", "handoff", "resume", "--cwd", str(env.proj), session_id=agy_sess)
    assert r_show.returncode == 0, r_show.stderr
    assert json.loads(r_show.stdout)["ownership_status"] == "pending_acceptance"

    r_cl = _cli(env, "antigravity", "handoff", "resume", "--cwd", str(env.proj), "--claim", session_id=agy_sess)
    assert r_cl.returncode == 0, r_cl.stderr
    v_cl = json.loads(r_cl.stdout)["version"]
    assert v_cl == v_tr + 1

    # Verify + accept via CLI without passing --lease-token (session binding carries it!)
    r_acc = _cli(env, "antigravity", "checkpoint", "--cwd", str(env.proj),
                 "--accept-task", "t1", "--base-version", str(v_cl), session_id=agy_sess)
    assert r_acc.returncode == 0, r_acc.stderr
    assert json.loads(r_acc.stdout)["task_state"] == "accepted"


def test_cli_to_mcp_handoff_and_same_session_interop(env):
    _enable_continuity(env)
    (env.proj / "out.json").write_text(json.dumps({"ok": True}))
    agy_sess = "cs_" + secrets.token_hex(16)
    codex_sess = "cs_" + secrets.token_hex(16)
    cp_file = env.tmp / "cp.json"
    cp_file.write_text(json.dumps(_cp()))

    # Planner 1 (Antigravity CLI) claims & checkpoints
    r1 = _cli(env, "antigravity", "checkpoint", "--cwd", str(env.proj), "--base-version", "0",
              "--file", str(cp_file), "--claim", session_id=agy_sess)
    assert r1.returncode == 0, r1.stderr
    v1 = json.loads(r1.stdout)["version"]

    # Same-session interop: Antigravity MCP sharing agy_sess can verify t1 with zero tokens
    async def same_session_verify():
        async with Client(_mcp_transport(env, caller="antigravity", session_id=agy_sess)) as c:
            res = _text_json(await c.call_tool("atlas_checkpoint", {
                "base_version": v1, "cwd": str(env.proj), "action": "verify", "task_id": "t1",
            }))
            assert res["task_state"] == "verified"
            return res["version"]

    v2 = asyncio.run(same_session_verify())

    # Antigravity CLI gracefully transfers to codex (no --lease-token needed!)
    r_tr = _cli(env, "antigravity", "handoff", "resume", "--cwd", str(env.proj),
                "--base-version", str(v2), "--transfer", "codex", session_id=agy_sess)
    assert r_tr.returncode == 0, r_tr.stderr

    # Planner 2 (Codex MCP stdio) resumes, claims, and accepts with zero tokens
    async def codex_accept():
        async with Client(_mcp_transport(env, caller="codex", session_id=codex_sess)) as c:
            r0 = _text_json(await c.call_tool("atlas_handoff_resume", {"cwd": str(env.proj)}))
            assert r0["pending_handoff_acceptance"] is True
            cl = _text_json(await c.call_tool("atlas_continuity_claim", {"cwd": str(env.proj)}))
            assert cl["accepted_handoff"] is True and "lease_token" not in cl
            acc = _text_json(await c.call_tool("atlas_checkpoint", {
                "base_version": cl["version"], "cwd": str(env.proj), "action": "accept", "task_id": "t1",
            }))
            assert acc["task_state"] == "accepted"

    asyncio.run(codex_accept())


def test_cli_checkpoint_without_file_regression(env):
    """Regression for cli.py:634 passing unsupported lease_token kwarg to continuity_resume."""
    _enable_continuity(env)
    r = _cli(env, "codex", "checkpoint", "--cwd", str(env.proj))
    assert r.returncode == 0, r.stderr
    data = json.loads(r.stdout)
    assert data["enabled"] is True and data["ownership_status"] == "available"
