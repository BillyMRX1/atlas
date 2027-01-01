"""Atlas MCP gateway: policy middleware, Code Mode batches, registry proxies.

Uses a disposable Atlas root (atlas_env) with a synthetic downstream stdio MCP
server (tests/fixtures/mcp_fixture_server.py) that writes only into a temp dir.
No real harness config, keychain, or network is touched.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from fastmcp import Client
from fastmcp.client.transports import StdioTransport

from atlas_core import api, gateway, platforms
from atlas_core.gateway import ATLAS_TOOL_EFFECTS, GatewayError, build_gateway

REPO = Path(__file__).resolve().parents[1]
FIXTURE_SERVER = REPO / "tests" / "fixtures" / "mcp_fixture_server.py"
TOKEN = "ATLAS_DUMMY_SECRET_abc"
CALLER = "test-harness"
META = {"search", "get_schema", "execute"}
HANDLE_RE = re.compile(r"^r_[0-9a-f]{32}$")   # runner handle format; also [A-Za-z0-9_-]{16,}

FIX_TOOLS = {
    "list_items": {"effect": "read", "default_access": "allow"},
    "read_item": {"effect": "read", "default_access": "allow"},
    "write_item": {"effect": "write", "default_access": "ask"},
    "append_item": {"effect": "write", "default_access": "allow"},
    "touch_item": {"effect": "write", "default_access": "read_only"},
    "delete_all": {"effect": "destructive", "default_access": "deny"},
    "slow_echo": {"effect": "read", "default_access": "allow"},
    "big_output": {"effect": "read", "default_access": "allow"},
    "leak_token": {"effect": "read", "default_access": "allow"},
    "has_token": {"effect": "read", "default_access": "allow"},
    "fail": {"effect": "read", "default_access": "allow"},
}


def run(coro):
    return asyncio.run(coro)


def text(r) -> str:
    return "\n".join(getattr(c, "text", "") for c in r.content)


def schema_bytes(tools) -> int:
    return len(json.dumps([t.model_dump(by_alias=True, exclude_none=True, mode="json") for t in tools]).encode())


@pytest.fixture
def gw_env(atlas_env, tmp_path, monkeypatch):
    data = tmp_path / "fixture-data"
    data.mkdir()
    for n in ("alpha", "beta", "gamma"):
        (data / f"{n}.txt").write_text(f"contents of {n}")
    monkeypatch.setenv("ATLAS_TEST_FIXTURE_TOKEN", TOKEN)
    monkeypatch.delenv("ATLAS_MISSING_CRED_XYZ", raising=False)
    srv = {"transport": "stdio", "command": sys.executable}
    reg = {"schema_version": 1, "servers": {
        "fix": {**srv, "description": "fixture", "args": [str(FIXTURE_SERVER), "--dir", str(data)],
                "env_refs": {"FIXTURE_TOKEN": "env:ATLAS_TEST_FIXTURE_TOKEN"}, "exposure": "gateway",
                "data_locality": "local", "tools": FIX_TOOLS},
        "nat": {**srv, "args": [str(FIXTURE_SERVER), "--dir", str(tmp_path / "nat-data")], "exposure": "native",
                "data_locality": "local",
                "tools": {"list_items": {"effect": "read", "default_access": "allow"}}},
        "needcred": {**srv, "args": [str(FIXTURE_SERVER), "--dir", str(tmp_path / "cred-data")],
                     "env_refs": {"X_TOKEN": "env:ATLAS_MISSING_CRED_XYZ"}, "exposure": "gateway",
                     "data_locality": "local",
                     "tools": {"list_items": {"effect": "read", "default_access": "allow"}}},
    }}
    atlas_env.mcp_registry.write_text(yaml.safe_dump(reg, sort_keys=False))
    pf = atlas_env.config / "policy.yaml"
    pol = yaml.safe_load(pf.read_text())
    pol["code_mode"] = {**(pol.get("code_mode") or {}), "max_parallel": 2, "max_output_bytes": 2048,
                        "max_tool_calls": 30, "timeout_seconds": 30}
    pf.write_text(yaml.safe_dump(pol, sort_keys=False))
    return SimpleNamespace(paths=atlas_env, data=data, tmp=tmp_path)


def audit(env) -> list[str]:
    f = env.data / ".audit.log"
    return f.read_text().splitlines() if f.exists() else []


def items(env) -> list[str]:
    return sorted(p.stem for p in env.data.glob("*.txt"))


def assert_untouched(env):
    assert items(env) == ["alpha", "beta", "gamma"]
    assert not [a for a in audit(env) if a.startswith(("delete_all", "write_item", "touch_item"))], audit(env)


def make_active_agent(slug: str, mcp_tools: list[dict]) -> None:
    api.create_draft(slug, name=slug.title(), description="Fixture agent for gateway tests.", origin="test")
    d = api.P().staging / "agents" / slug
    prof = yaml.safe_load((d / "profile.yaml").read_text())
    prof["permissions"]["mcp_tools"] = mcp_tools
    api.update_draft(slug, {"profile.yaml": yaml.safe_dump(prof, sort_keys=False)})
    plan = api.stage_agent(slug, activate=True, origin="test")
    api.apply_change(plan["id"], channel="gui")   # owner channel (grants need approval)
    assert api.get_agent(slug)["status"] == "active"


# ---------------------------------------------------------------- listing

def test_codemode_lists_only_meta_tools_and_atlas_tools_reachable(gw_env):
    async def go():
        async with Client(build_gateway(caller=CALLER)) as c:
            assert {t.name for t in await c.list_tools()} == META
            st = (await c.call_tool("atlas_status", {})).structured_content
            servers = st["gateway"]["servers"]
            assert servers["fix"]["status"] == "mounted"
            assert servers["nat"]["status"] == "not_mounted" and "native" in servers["nat"]["reason"]
            assert servers["needcred"] == {"status": "credential_missing", "missing": ["X_TOKEN"]}
            assert st["gateway"]["caller"] == CALLER
            r = await c.call_tool("execute", {"code": "s = await call_tool('atlas_status', {})\n"
                                                      "l = await call_tool('atlas_list', {'kind': 'mcp'})\n"
                                                      "return [s['gateway']['mode'], l['count']]"})
            assert json.loads(text(r)) == ["codemode", 3]
            s = text(await c.call_tool("search", {"query": "delete all items write", "limit": 50}))
            assert "fix_list_items" in s or "fix_read_item" in s
            for hidden in ("fix_delete_all", "fix_write_item", "fix_touch_item", "nat_list_items", "needcred_list_items"):
                assert hidden not in s
            s2 = text(await c.call_tool("get_schema", {"tools": ["fix_delete_all", "fix_read_item"]}))
            assert "Tools not found: fix_delete_all" in s2 and "fix_read_item" in s2
            assert await c.list_resources() == [] and await c.list_prompts() == []
            with pytest.raises(Exception):
                await c.read_resource("resource://anything")
    run(go())


def test_all_atlas_tools_classified():
    assert set(ATLAS_TOOL_EFFECTS.values()) <= {"read", "write", "destructive"}
    assert ATLAS_TOOL_EFFECTS["atlas_apply_change"] == "destructive"


def test_direct_mode_filtered_and_schema_bytes(gw_env):
    async def go():
        sizes = {}
        for mode in ("codemode", "search", "direct"):
            async with Client(build_gateway(caller=CALLER, mode=mode)) as c:
                tools = await c.list_tools()
                sizes[mode] = (len(tools), schema_bytes(tools))
                if mode == "direct":
                    names = {t.name for t in tools}
                    assert set(ATLAS_TOOL_EFFECTS) <= names
                    assert {"fix_list_items", "fix_read_item", "fix_append_item"} <= names
                    assert not names & {"fix_delete_all", "fix_write_item", "fix_touch_item"}
                    assert not [n for n in names if n.startswith(("nat_", "needcred_"))]
                    r = await c.call_tool("nat_list_items", {}, raise_on_error=False)
                    assert r.is_error
        print("\nlist_tools schema bytes (fixture registry): " +
              ", ".join(f"{m}={n} tools/{b} bytes" for m, (n, b) in sizes.items()))
    run(go())


# ----------------------------------------------------------------- policy

@pytest.mark.parametrize("mode", ["codemode", "search", "direct"])
def test_policy_denies_without_side_effects(gw_env, mode):
    async def go():
        async with Client(build_gateway(caller=CALLER, mode=mode)) as c:
            r = await c.call_tool("fix_read_item", {"name": "alpha"}, raise_on_error=False)
            assert not r.is_error and "contents of alpha" in text(r)
            r = await c.call_tool("fix_delete_all", {}, raise_on_error=False)
            assert r.is_error and "Atlas policy denied" in text(r)
            r = await c.call_tool("fix_write_item", {"name": "evil", "text": "x"}, raise_on_error=False)
            assert r.is_error and "ask" in text(r)                     # ask -> deny non-interactively
            r = await c.call_tool("fix_touch_item", {"name": "evil"}, raise_on_error=False)
            assert r.is_error and "read-only" in text(r)               # read_only blocks write effect
            for bogus in ("__0123456789ab_delete_all", "atlas_nonexistent", "unknown_tool"):
                assert (await c.call_tool(bogus, {}, raise_on_error=False)).is_error
            if mode == "search":
                assert {t.name for t in await c.list_tools()} == {"search_tools", "call_tool"}
                s = text(await c.call_tool("search_tools", {"query": "delete all items"}))
                assert "fix_delete_all" not in s
                r = await c.call_tool("call_tool", {"name": "fix_delete_all", "arguments": {}}, raise_on_error=False)
                assert r.is_error
                r = await c.call_tool("call_tool", {"name": "fix_read_item", "arguments": {"name": "beta"}},
                                      raise_on_error=False)
                assert not r.is_error and "contents of beta" in text(r)
            if mode == "codemode":
                for tool, args in (("fix_delete_all", {}), ("fix_write_item", {"name": "evil", "text": "x"}),
                                   ("fix_touch_item", {"name": "evil"})):
                    code = f"return await call_tool({tool!r}, {args!r})"
                    r = await c.call_tool("execute", {"code": code}, raise_on_error=False)
                    assert r.is_error and tool in json.loads(text(r))["denied"]
                r = await c.call_tool("execute", {"code": "return await call_tool('execute', {'code': 'return 1'})"},
                                      raise_on_error=False)
                assert r.is_error
        assert_untouched(gw_env)
        assert "read_item:alpha" in audit(gw_env)
    run(go())


def test_middleware_denies_ask_inside_batch_even_if_visible(gw_env):
    """Defense in depth: even if a denied tool were visible in the catalog, the
    inner call is re-authorized by the middleware (ask -> deny inside execute)."""
    async def go():
        gw = build_gateway(caller=CALLER)

        async def unfiltered(context, call_next):
            return await call_next(context)
        gw.atlas_policy.on_list_tools = unfiltered
        async with Client(gw) as c:
            r = await c.call_tool("execute", {"code": "return await call_tool('fix_write_item', {'name': 'e', 'text': 'x'})"},
                                  raise_on_error=False)
            led = json.loads(text(r))
            assert r.is_error and led["denied"] == ["fix_write_item"]
            assert led["calls"][0]["decision"] == "deny" and "ask" in led["calls"][0]["reason"]
        assert_untouched(gw_env)
    run(go())


def test_agent_scoped_session_uses_agent_grants(gw_env):
    make_active_agent("fixture-reader", [{"tool": "fix.read_item", "access": "allow"},
                                         {"tool": "fix.append_item", "access": "read_only"}])

    async def go():
        async with Client(build_gateway(caller=CALLER, agent="fixture-reader", mode="direct")) as c:
            names = {t.name for t in await c.list_tools()}
            assert "fix_read_item" in names and "fix_list_items" not in names and "fix_append_item" not in names
            assert "atlas_list" in names and "atlas_draft_agent" not in names and "atlas_run_agent" not in names
            assert not (await c.call_tool("fix_read_item", {"name": "alpha"}, raise_on_error=False)).is_error
            assert (await c.call_tool("fix_list_items", {}, raise_on_error=False)).is_error   # no grant
            r = await c.call_tool("fix_append_item", {"name": "alpha", "text": "!"}, raise_on_error=False)
            assert r.is_error and "read-only" in text(r)          # read_only grant on write-effect tool
            r = await c.call_tool("atlas_draft_agent", {"slug": "x", "name": "x", "description": "x"},
                                  raise_on_error=False)
            assert r.is_error and "agent-scoped" in text(r)
        assert (gw_env.data / "alpha.txt").read_text() == "contents of alpha"
        # without --agent the registry default applies: append_item (write, allow) works
        async with Client(build_gateway(caller=CALLER, mode="direct")) as c:
            assert not (await c.call_tool("fix_list_items", {}, raise_on_error=False)).is_error
            assert not (await c.call_tool("fix_append_item", {"name": "alpha", "text": "!"},
                                          raise_on_error=False)).is_error
        assert (gw_env.data / "alpha.txt").read_text() == "contents of alpha!"
    run(go())
    with pytest.raises(GatewayError):
        build_gateway(caller=CALLER, agent="no-such-agent")


def test_bad_caller_rejected(gw_env):
    with pytest.raises(GatewayError):
        build_gateway(caller="Evil Caller; rm -rf")


def test_hosted_requires_explicit_project_and_project_policy_rechecks(gw_env, tmp_path):
    root = tmp_path / "hosted-project"
    root.mkdir()
    projects_file = gw_env.paths.config / "projects.yaml"
    projects = yaml.safe_load(projects_file.read_text())
    projects["projects"] = [{"id": "hosted-demo", "path": str(root), "access": "read_only"}]
    projects_file.write_text(yaml.safe_dump(projects))
    assert gateway._authorized_project(gw_env.paths, "hosted-demo")[0] is not None, gateway._authorized_project(gw_env.paths, "hosted-demo")
    registry_file = gw_env.paths.mcp_registry
    registry = yaml.safe_load(registry_file.read_text())
    registry["servers"]["remote"] = {
        "transport": "http", "url": "http://127.0.0.1:9/mcp", "exposure": "gateway",
        "project": "hosted-demo", "tools": {
            "read": {"effect": "read", "default_access": "allow"},
            "write": {"effect": "write", "default_access": "allow"},
        }}
    registry_file.write_text(yaml.safe_dump(registry))

    unbound = build_gateway(caller=CALLER)
    assert unbound.atlas_info["servers"]["remote"]["status"] == "not_mounted"
    assert "explicit --project" in unbound.atlas_info["servers"]["remote"]["reason"]
    assert "remote" not in unbound.atlas_policy.mounted

    bound = build_gateway(caller=CALLER, project="hosted-demo", mode="direct")
    assert bound.atlas_info["servers"]["remote"]["status"] == "mounted", bound.atlas_info["servers"]["remote"]
    assert bound.atlas_policy.decide("remote_read")[0] == "allow"
    decision = bound.atlas_policy.decide("remote_write")
    assert decision[0] == "deny" and "read-only" in decision[1]

    projects["projects"][0]["access"] = "never"
    projects_file.write_text(yaml.safe_dump(projects))
    decision = bound.atlas_policy.decide("remote_read")
    assert decision[0] == "deny" and "authorization changed" in decision[1]


def test_hosted_server_with_unregistered_project_never_mounts(gw_env):
    registry_file = gw_env.paths.mcp_registry
    registry = yaml.safe_load(registry_file.read_text())
    registry["servers"]["unbound"] = {"transport": "http", "url": "http://127.0.0.1:9/mcp",
                                        "exposure": "gateway", "project": "some-project", "tools": {}}
    registry_file.write_text(yaml.safe_dump(registry))
    gw = build_gateway(caller=CALLER, project="some-project")
    assert gw.atlas_info["servers"]["unbound"]["status"] == "not_mounted"
    assert "missing or ambiguous" in gw.atlas_info["servers"]["unbound"]["reason"]


def test_legacy_hosted_server_without_project_is_visible_but_unmounted(gw_env):
    registry_file = gw_env.paths.mcp_registry
    registry = yaml.safe_load(registry_file.read_text())
    registry["servers"]["legacy"] = {"transport": "http", "url": "http://127.0.0.1:9/mcp"}
    registry_file.write_text(yaml.safe_dump(registry))
    gw = build_gateway(caller=CALLER)
    assert "no owner-declared project" in gw.atlas_info["servers"]["legacy"]["reason"]
    assert "legacy" not in gw.atlas_policy.mounted


def test_hosted_fixture_dispatch_requires_matching_live_project(gw_env, tmp_path):
    project = tmp_path / "project-a"
    other = tmp_path / "project-b"
    project.mkdir()
    other.mkdir()
    projects_file = gw_env.paths.config / "projects.yaml"
    projects = {"schema_version": 1, "projects": [
        {"id": "project-a", "path": str(project), "access": "read_only"},
        {"id": "project-b", "path": str(other), "access": "write"},
    ]}
    projects_file.write_text(yaml.safe_dump(projects))
    registry_file = gw_env.paths.mcp_registry
    registry = yaml.safe_load(registry_file.read_text())
    # Synthetic stdio server marked remote exercises the hosted policy without external networking.
    registry["servers"]["fix"].update(data_locality="remote", project="project-a")
    registry_file.write_text(yaml.safe_dump(registry))
    make_active_agent("no-hosted-network", [{"tool": "fix.read_item", "access": "allow"}])
    scoped = build_gateway(project="project-a", agent="no-hosted-network")
    assert "no declared network grant" in scoped.atlas_info["servers"]["fix"]["reason"]

    async def exercise():
        async with Client(build_gateway(project="project-b", mode="direct")) as wrong:
            assert "fix_read_item" not in {tool.name for tool in await wrong.list_tools()}
            assert (await wrong.call_tool("fix_read_item", {"name": "alpha"}, raise_on_error=False)).is_error
        assert not audit(gw_env)
        async with Client(build_gateway(project="project-a", mode="codemode")) as match:
            allowed = await match.call_tool("execute", {"code": "await call_tool('fix_read_item', {'name': 'alpha'})"})
            assert "contents of alpha" in text(allowed)
            refused = await match.call_tool(
                "execute", {"code": "await call_tool('fix_append_item', {'name': 'alpha', 'text': 'no'})"},
                raise_on_error=False,
            )
            assert refused.is_error
            projects["projects"][0]["path"] = str(other / "alternate")
            (other / "alternate").mkdir()
            projects_file.write_text(yaml.safe_dump(projects))
            assert not await match.list_tools()
            revoked = await match.call_tool(
                "execute", {"code": "await call_tool('fix_read_item', {'name': 'beta'})"}, raise_on_error=False
            )
            assert revoked.is_error
        assert (gw_env.data / "alpha.txt").read_text() == "contents of alpha"
        assert not any("beta" in line for line in audit(gw_env))

    run(exercise())


# ------------------------------------------------------------- Code Mode

def test_parallel_batch_respects_cap(gw_env):
    async def go():
        gw = build_gateway(caller=CALLER)
        async with Client(gw) as c:
            code = ("import asyncio\n"
                    "r = await asyncio.gather(*[call_tool('fix_slow_echo', {'value': str(i), 'delay': 0.25})"
                    " for i in range(6)])\nreturn r")
            r = await c.call_tool("execute", {"code": code})
            assert [x["result"] for x in json.loads(text(r))] == [str(i) for i in range(6)]
        batch = gw.atlas_policy.last_batch
        assert batch.max_parallel == 2 and batch.peak == 2
        assert [e["status"] for e in batch.ledger] == ["ok"] * 6
        assert int((gw_env.data / ".peak").read_text()) <= 2
    run(go())


def test_partial_success_ledger(gw_env):
    async def go():
        async with Client(build_gateway(caller=CALLER)) as c:
            code = ("a = await call_tool('fix_list_items', {})\n"
                    "b = await call_tool('fix_read_item', {'name': 'alpha'})\n"
                    "try:\n    await call_tool('fix_fail', {})\nexcept Exception:\n    pass\n"
                    "d = await call_tool('fix_delete_all', {})\n"
                    "return 'unreachable'")
            r = await c.call_tool("execute", {"code": code}, raise_on_error=False)
            assert r.is_error
            led = json.loads(text(r))
            assert led["partial"] is True and led["code"] == "execute_failed"
            assert led["succeeded"] == ["fix_list_items", "fix_read_item"]
            assert led["denied"] == ["fix_delete_all"] and led["failed"] == ["fix_fail"]
            assert [e["tool"] for e in led["calls"]] == ["fix_list_items", "fix_read_item", "fix_fail", "fix_delete_all"]
            # caught denial inside the code: execute itself succeeds
            code2 = ("out = {'ok': await call_tool('fix_list_items', {})}\n"
                     "try:\n    await call_tool('fix_delete_all', {})\nexcept Exception as e:\n    out['denied'] = str(e)\n"
                     "return out")
            r = await c.call_tool("execute", {"code": code2})
            res = json.loads(text(r))
            assert res["ok"]["result"] == ["alpha", "beta", "gamma"] and "fix_delete_all" in res["denied"]
            # tool-call limit is reported in the ledger too
            code3 = "for i in range(40):\n    await call_tool('fix_list_items', {})\nreturn 1"
            led = json.loads(text(await c.call_tool("execute", {"code": code3}, raise_on_error=False)))
            assert len(led["succeeded"]) == 30 and led["failed"] == ["fix_list_items"]
        assert_untouched(gw_env)
    run(go())


def test_output_truncation_and_handle(gw_env):
    async def go():
        async with Client(build_gateway(caller=CALLER)) as c:
            code = "t = await call_tool('fix_leak_token', {})\nb = await call_tool('fix_big_output', {'size': 6000})\nreturn t['result'] + ' ' + b['result']"
            r = await c.call_tool("execute", {"code": code})
            out = json.loads(text(r))
            assert out["truncated"] is True and out["bytes"] > 6000 and HANDLE_RE.match(out["handle"])
            assert len(text(r).encode()) <= 2048
            f = gw_env.paths.results / f"{out['handle']}.txt"
            assert f.is_file() and (platforms.WINDOWS or stat.S_IMODE(f.stat().st_mode) == 0o600)      # Windows: the rights of the home folder
            stored = f.read_text()
            assert len(stored) > 6000 and TOKEN not in stored and "[REDACTED]" in stored
            small = await c.call_tool("execute", {"code": "return 'short'"})
            assert text(small) == "short"
            meta = json.loads((gw_env.paths.results / f"{out['handle']}.json").read_text())
            assert meta["expires_at"] and meta["bytes"] == len(stored.encode())
            try:
                import atlas_core.runner  # noqa: F401
            except ImportError:
                return
            rr = (await c.call_tool("atlas_result", {"handle": out["handle"], "offset": 0, "limit": 100})).structured_content
            assert rr["total_bytes"] == len(stored.encode()) and rr["content"] == stored[:100]
    run(go())


# ------------------------------------------------ Atlas tools over MCP

def test_apply_change_over_mcp_low_risk_vs_approval(gw_env):
    async def go():
        async with Client(build_gateway(caller=CALLER)) as c:
            r = await c.call_tool("atlas_draft_agent", {
                "slug": "low-risk", "name": "Low Risk", "description": "Reads and summarises.",
                "files": {"AGENT.md": "# Low Risk\n\nSummarise the files you are given.\n"}})
            assert "AGENT.md" in r.structured_content["files"]
            val = (await c.call_tool("atlas_validate_agent", {"slug": "low-risk"})).structured_content
            assert val["ok"], val
            st = (await c.call_tool("atlas_stage_agent", {"slug": "low-risk"})).structured_content
            assert st["plan"]["requires_owner_approval"] is False and "AGENT.md" in st["diff"]
            ap = (await c.call_tool("atlas_apply_change", {"change_id": st["plan"]["id"]})).structured_content
            assert ap["status"] == "applied"
            got = (await c.call_tool("atlas_get_agent", {"slug": "low-risk"})).structured_content
            assert got["status"] == "active"
            lst = (await c.call_tool("atlas_list", {"kind": "agents"})).structured_content
            assert [a["slug"] for a in lst["items"]] == ["low-risk"] and "profile" not in lst["items"][0]

            # permission expansion => owner approval required => refused over MCP
            await c.call_tool("atlas_draft_agent", {"slug": "writer", "name": "Writer", "description": "Edits files."})
            prof = yaml.safe_load((gw_env.paths.staging / "agents" / "writer" / "profile.yaml").read_text())
            prof["permissions"]["filesystem"] = "workspace_write"
            prof["requirements"] = ["filesystem_write"]
            await c.call_tool("atlas_update_draft", {"slug": "writer",
                                                     "files": {"profile.yaml": yaml.safe_dump(prof)}})
            st = (await c.call_tool("atlas_stage_agent", {"slug": "writer"})).structured_content
            assert st["plan"]["requires_owner_approval"] is True and gw_env.paths.command("changes apply " + st["plan"]["id"]) in st["next_step"]
            r = await c.call_tool("atlas_apply_change", {"change_id": st["plan"]["id"]}, raise_on_error=False)
            assert r.is_error and text(r).startswith("approval_required") and "terminal" in text(r) and gw_env.paths.command("changes apply ") in text(r)
            assert not (gw_env.paths.agents / "writer").exists()
            r = await c.call_tool("atlas_get_agent", {"slug": "nope"}, raise_on_error=False)
            assert r.is_error and ":" in text(r)
            sk = await c.call_tool("atlas_get_skill", {"skill_id": "atlas"}, raise_on_error=False)
            if not sk.is_error:
                full = await c.call_tool("atlas_get_skill", {"skill_id": "atlas", "full": True})
                assert len(text(full)) >= len(text(sk))
    run(go())


def test_caller_cannot_be_overridden(gw_env, monkeypatch):
    seen = []

    def fake_run(agent, task, **kw):
        seen.append(("run", kw["caller"]))
        return {"job": "j1", "caller": kw["caller"]}

    def fake_resolve(**kw):
        seen.append(("resolve", kw["caller"]))
        return {"caller": kw["caller"]}

    monkeypatch.setattr(api, "run", fake_run)
    monkeypatch.setattr(api, "resolve", fake_resolve)

    async def go():
        async with Client(build_gateway(caller=CALLER)) as c:
            r = await c.call_tool("atlas_run_agent", {"task": "x", "caller": "evil"}, raise_on_error=False)
            assert r.is_error
            r = await c.call_tool("atlas_resolve", {"caller": "evil"}, raise_on_error=False)
            assert r.is_error
            await c.call_tool("atlas_run_agent", {"task": "x", "provider": "codex"})
            await c.call_tool("atlas_resolve", {})
            await c.call_tool("execute", {"code": "return await call_tool('atlas_run_agent', {'task': 'y'})"})
            r = await c.call_tool("execute", {"code": "return await call_tool('atlas_run_agent', "
                                                      "{'task': 'y', 'caller': 'evil'})"}, raise_on_error=False)
            assert r.is_error
    run(go())
    assert seen == [("run", CALLER), ("resolve", CALLER), ("run", CALLER)]


def test_run_and_handoff_tools_when_modules_exist(gw_env, tmp_path):
    pytest.importorskip("atlas_core.runner")
    pytest.importorskip("atlas_core.handoff")

    async def go():
        async with Client(build_gateway(caller=CALLER, mode="direct")) as c:
            r = await c.call_tool("atlas_list", {"kind": "jobs"}, raise_on_error=False)
            assert not r.is_error, text(r)
            r = await c.call_tool("atlas_project_context", {"cwd": str(tmp_path)}, raise_on_error=False)
            assert r.is_error or isinstance(r.structured_content, dict)
    run(go())


# ------------------------------------------------------------- secrets

def test_env_ref_resolution(gw_env, tmp_path, monkeypatch):
    p = gw_env.paths
    (tmp_path / "cred").write_text(TOKEN + "\n")
    fake = tmp_path / "fake-security"
    fake.write_text("#!/bin/sh\n[ \"$3\" = atlas-test-svc ] && { echo " + TOKEN + "; exit 0; }\nexit 44\n")
    fake.chmod(0o700)
    monkeypatch.setattr(gateway, "SECURITY_BIN", str(fake))
    env, missing = gateway.resolve_env_refs(p, {
        "A": "env:ATLAS_TEST_FIXTURE_TOKEN", "B": f"file:{tmp_path / 'cred'}", "C": "keychain:atlas-test-svc",
        "D": "keychain:missing-svc", "E": "env:ATLAS_MISSING_CRED_XYZ", "F": f"file:{tmp_path / 'nope'}"})
    if platforms.WINDOWS:                                                   # no keychain, and this stand-in for it cannot start there
        assert env == {"A": TOKEN, "B": TOKEN} and sorted(missing) == ["C", "D", "E", "F"]
    else:
        assert env == {"A": TOKEN, "B": TOKEN, "C": TOKEN} and sorted(missing) == ["D", "E", "F"]


def test_no_secret_in_responses_or_logs(gw_env):
    async def go():
        async with Client(build_gateway(caller=CALLER)) as c:
            outs = []
            for name, args in (("fix_has_token", {}), ("fix_leak_token", {}), ("atlas_status", {}),
                               ("atlas_list", {"kind": "mcp"})):
                r = await c.call_tool(name, args, raise_on_error=False)
                assert not r.is_error, text(r)
                outs.append(text(r) + json.dumps(r.structured_content))
            assert outs[0].startswith("true")                       # credential was delivered
            assert "[REDACTED]" in outs[1]
            r = await c.call_tool("execute", {"code": "return await call_tool('fix_leak_token', {})"})
            outs.append(text(r))
            r = await c.call_tool("execute", {"code": "x = await call_tool('fix_leak_token', {})\n"
                                                      "await call_tool('fix_delete_all', {})"}, raise_on_error=False)
            outs.append(text(r))
            for o in outs:
                assert TOKEN not in o
    run(go())
    _assert_no_secret_on_disk(gw_env.paths.root)


def _assert_no_secret_on_disk(root: Path):
    for d in ("logs", "state"):
        for f in (root / d).rglob("*"):
            if f.is_file():
                assert TOKEN.encode() not in f.read_bytes(), f


# ------------------------------------------------------------- real stdio

def test_stdio_launch_through_bin_shim(gw_env):
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(gw_env.paths.home),
           "ATLAS_HOME": str(gw_env.paths.root), "ATLAS_TARGET_HOME": str(gw_env.paths.home),
           "ATLAS_TEST_FIXTURE_TOKEN": TOKEN, "FASTMCP_SHOW_SERVER_BANNER": "false",
           **{k: os.environ[k] for k in ("SystemRoot", "ComSpec", "PATHEXT") if platforms.WINDOWS}}
    shim = REPO / "bin" / ("atlas-mcp.cmd" if platforms.WINDOWS else "atlas-mcp")
    assert os.access(shim, os.X_OK)

    async def go():
        # as a harness starts it: no ATLAS_HOME, only the home named in the registration
        bare = {k: v for k, v in env.items() if k != "ATLAS_HOME"}
        t = StdioTransport(command=str(shim), args=["--caller", CALLER, "--home", str(gw_env.paths.root)], env=bare, cwd=str(gw_env.tmp),
                           keep_alive=False)
        async with Client(t) as c:
            assert {x.name for x in await c.list_tools()} == META
            code = ("s = await call_tool('atlas_status', {})\n"
                    "items = await call_tool('fix_list_items', {})\n"
                    "tok = await call_tool('fix_leak_token', {})\n"
                    "try:\n    await call_tool('fix_delete_all', {})\n    d = 'ran'\nexcept Exception:\n    d = 'denied'\n"
                    "return {'caller': s['gateway']['caller'], 'root': s['atlas_root'], 'items': items, 'd': d, 'tok': tok}")
            r = await c.call_tool("execute", {"code": code})
            out = json.loads(text(r))
            assert out["caller"] == CALLER and out["root"] == str(gw_env.paths.root)
            assert out["items"]["result"] == ["alpha", "beta", "gamma"] and out["d"] == "denied"
            assert TOKEN not in text(r)
            r = await c.call_tool("fix_delete_all", {}, raise_on_error=False)
            assert r.is_error
    run(go())
    assert_untouched(gw_env)
    evs = api.events(kind="mcp.tool", limit=500)
    assert any(e["tool"] == "fix.delete_all" and e["decision"] == "deny" and e["caller"] == CALLER for e in evs)
    assert all("arguments" not in e and "output" not in e for e in evs)
    _assert_no_secret_on_disk(gw_env.paths.root)

    bad = subprocess.run([str(shim), "--caller", CALLER, "--agent", "no-such-agent"], env=env, cwd=str(gw_env.tmp),
                         capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    assert bad.returncode == 2 and "no-such-agent" in bad.stderr and bad.stdout == ""
