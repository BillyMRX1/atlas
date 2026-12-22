"""MCP tools that could hide other operations, execute code or reach unintended targets."""
import pytest
import yaml
from fastmcp import Client
from fastmcp.exceptions import ToolError

from atlas_core import api, gateway, policy
from test_gateway import assert_untouched, gw_env, items, make_active_agent, run, text  # noqa: F401  (fixture)


def _edit(env, fn):
    reg = yaml.safe_load(env.paths.mcp_registry.read_text())
    fn(reg["servers"])
    env.paths.mcp_registry.write_text(yaml.safe_dump(reg, sort_keys=False))


def _call(tool, args=None, **kw):
    async def go():
        async with Client(gateway.build_gateway(caller="t", mode=kw.pop("mode", "direct"), **kw)) as c:
            return text(await c.call_tool(tool, args or {}))
    return run(go())


@pytest.mark.parametrize("name", ["mobile_batch_commands", "batch_run", "multi_call", "run_script", "exec", "call_pipeline",
                                  "BulkX_bulk", "tool_dispatch"])
def test_undeclared_dispatcher_names_fail_closed(name):
    assert policy.is_composite(name, {"effect": "write", "default_access": "allow"})
    assert not policy.is_composite(name, {"composite": False})


def test_ordinary_names_are_not_composite():
    for n in ("mobile_take_screenshot", "list_items", "description", "executive_summary", "dart_format"):
        assert not policy.is_composite(n, {})


def test_composite_tool_refused_for_session_agent_and_code_mode(gw_env):
    _edit(gw_env, lambda s: s["fix"]["tools"]["append_item"].update(composite=True, default_access="allow"))
    make_active_agent("wide", [{"tool": "fix.*", "access": "allow"}, {"tool": "fix.append_item", "access": "allow"}])
    for kw in ({}, {"agent": "wide"}):
        with pytest.raises(ToolError, match="denied"):
            _call("fix_append_item", {"name": "alpha", "content": "x"}, **kw)
    out = ""
    try:
        out = _call("execute", {"code": "return await call_tool('fix_append_item', {'name': 'alpha', 'content': 'x'})"},
                    mode="codemode")
    except ToolError as e:
        out = str(e)
    assert "denied" in out.lower()
    assert_untouched(gw_env)
    assert (gw_env.data / "alpha.txt").read_text() == "contents of alpha"


def test_execute_effect_is_never_automatic(gw_env):
    _edit(gw_env, lambda s: s["fix"]["tools"]["slow_echo"].update(effect="execute", default_access="allow"))
    grants = [{"tool": "fix.slow_echo", "access": "allow"}]
    for g in (None, grants):
        d = policy.authorize_tool(gw_env.paths, "fix.slow_echo", agent_grants=g)
        assert d.decision == "deny" and "approval" in d.reason


def test_argument_limits_block_unlisted_targets(gw_env):
    _edit(gw_env, lambda s: s["fix"].update(require_args={"name": "alpha|beta"}))
    assert "contents of alpha" in _call("fix_read_item", {"name": "alpha"})
    for bad in ("gamma", "alpha\n", "alphabeta", ["alpha"]):
        with pytest.raises(ToolError):
            _call("fix_read_item", {"name": bad})


def test_project_scoped_agent_needs_a_matching_project_session(gw_env, monkeypatch):
    make_active_agent("scoped", [{"tool": "fix.list_items", "access": "allow"}])
    for n in ("a", "b"):
        (gw_env.tmp / n).mkdir()
    (gw_env.paths.config / "projects.yaml").write_text(yaml.safe_dump({"schema_version": 1, "projects": [
        {"id": n, "path": str(gw_env.tmp / n), "access": "write"} for n in ("a", "b")]}))
    real = api.get_agent

    def scoped(slug, *a, **k):
        r = real(slug, *a, **k)
        r["profile"] = {**r["profile"], "scope": {"availability": "project", "projects": ["a"]}}
        return r
    monkeypatch.setattr(gateway.api, "get_agent", scoped)
    assert "alpha" in _call("fix_list_items", agent="scoped", project="a")
    for kw in ({}, {"project": "b"}):
        with pytest.raises(ToolError):
            _call("fix_list_items", agent="scoped", **kw)


@pytest.mark.parametrize("cmd,args,blocked", [
    ("npx", ["-y", "pkg@1.0.0"], True), ("/usr/bin/env", ["A=1", "npx", "-y", "pkg"], True),
    ("/opt/homebrew/bin/npx", ["pkg"], True), ("uvx", ["pkg"], True), ("pipx", ["run", "pkg"], True),
    ("npm", ["exec", "pkg"], True), ("pnpm", ["dlx", "pkg"], True), ("uv", ["run", "--with", "pkg", "x"], True),
    ("npx", ["--no-install", "pkg"], False), ("/opt/tools/mobile-mcp/node_modules/.bin/mobile-mcp", [], False),
    ("/usr/local/bin/dart", ["mcp-server"], False)])
def test_launchers_that_download_code_are_not_mounted(atlas_env, cmd, args, blocked):
    spec = {"transport": "stdio", "command": cmd, "args": args, "data_locality": "local"}
    cfg, st = gateway._proxy_config(atlas_env, "x", spec)
    assert (cfg is None) == blocked, st
    if blocked:
        with pytest.raises(api.AtlasError):
            api.stage_mcp_upsert("x", spec)
        assert api.stage_mcp_upsert("x", {**spec, "enabled": False})["id"]


def test_staging_names_executing_and_composite_tools(atlas_env):
    plan = api.stage_mcp_upsert("x", {"transport": "stdio", "command": "/bin/true", "data_locality": "local", "tools": {
        "run_tests": {"effect": "execute", "default_access": "ask"}, "do_batch": {"effect": "write"}}})
    assert any("run_tests" in r for r in plan["approval_reasons"])
    assert plan["meta"]["always_refused_composite_tools"] == ["do_batch"]
