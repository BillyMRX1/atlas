"""Atlas MCP gateway (`bin/atlas-mcp`), built on FastMCP 4.2.7.

* Atlas management tools are thin async wrappers over `atlas_core.api` (no
  business logic here); `api.AtlasError` becomes a ToolError "<code>: <message>".
* Registry servers with `exposure: gateway` are mounted as proxies under their
  server name (`server.tool` in the registry == `server_tool` on the wire).
  Secret references are resolved only when the proxy config is built and are
  never logged or returned.
* One policy middleware is the only middleware and runs on every call: direct
  tools/call, the search transform's `call_tool`, and every `call_tool()` made
  inside a Code Mode `execute` (CodeMode re-enters `FastMCP.call_tool` with
  middleware). Default deny; 'ask' is always denied (non-interactive); denied
  tools are hidden from listings, search and get_schema.
* Code Mode batches: a semaphore caps parallel inner calls, a ledger records
  every inner call, a failed `execute` returns a structured partial-success
  error, and oversized output is stored under state/results/<handle>.txt.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from fastmcp import FastMCP
from fastmcp.exceptions import PromptError, ResourceError, ToolError
from fastmcp.experimental.transforms.code_mode import CodeMode, GetSchemas, MontySandboxProvider, Search
from fastmcp.server import create_proxy
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.server.transforms.search import BM25SearchTransform
from mcp_types import TextContent

from . import agents, api, config, continuity_lease, events, policy
from .fsutil import atomic_write, read_json, write_json
from .sched import service
from .paths import AtlasPaths, PathError, resolve_user_path, use_home
from .redact import redact, redact_like_text

MODES = ("codemode", "search", "direct")
CALLER_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,40}$")
SECURITY_BIN = "/usr/bin/security"
CODE_MODE_MEMORY_BYTES = 64 * 1024 * 1024
RESERVED_SERVER_NAMES = {"atlas"}

# Effect class of every Atlas management tool. Anything named atlas_* that is
# not listed here is denied. In an agent-scoped session (--agent) only 'read'
# tools are allowed: delegated workers cannot draft, apply, run or hand off.
ATLAS_TOOL_EFFECTS: dict[str, str] = {
    "atlas_status": "read",
    "atlas_list": "read",
    "atlas_get_agent": "read",
    "atlas_get_skill": "read",
    "atlas_resolve": "read",
    "atlas_load_agent": "read",
    "atlas_context_preview": "read",
    "atlas_job": "read",
    "atlas_result": "read",
    "atlas_project_context": "read",
    "atlas_handoff_resume": "read",     # strictly read-only inspection
    "atlas_continuity_claim": "write",  # claims lease / accepts pending handoff / renews lease
    "atlas_schedule_list": "read",
    "atlas_schedule_show": "read",
    "atlas_schedule_history": "read",
    "atlas_worker_policy": "read",
    "atlas_set_worker_policy": "write",  # session policy; denied to --agent workers and depth > 0
    "atlas_draft_agent": "write",       # private staging only
    "atlas_update_draft": "write",      # private staging only
    "atlas_validate_agent": "write",    # writes the validation report into staging
    "atlas_stage_agent": "write",       # stages a plan; nothing is committed
    "atlas_stage_schedule": "write",    # stages a schedule; nothing runs until the owner approves
    "atlas_run_agent": "write",         # starts a job; api enforces provider authorization/isolation
    "atlas_cancel": "write",            # only Atlas-owned process groups (runner)
    "atlas_handoff_update": "write",    # .ai/ bundle, optimistic concurrency
    "atlas_checkpoint": "write",        # optional .ai/tasks.json continuity checkpoint
    "atlas_apply_change": "destructive",  # api refuses approval-required plans on channel 'mcp'
}

META_TOOLS = {
    "codemode": {"search", "get_schema", "execute"},
    "search": {"search_tools", "call_tool"},
    "direct": set(),
}
DISPATCH_TOOLS = {"execute", "call_tool"}
SESSION_PRIVATE_TOOLS = {"atlas_job", "atlas_project_context"}

# Set while a Code Mode execute() runs; inherited by every inner call_tool().
_BATCH: ContextVar["_Batch | None"] = ContextVar("atlas_batch", default=None)
# Set while a dispatching meta tool (execute / call_tool) runs.
_DISPATCH: ContextVar[bool] = ContextVar("atlas_dispatch", default=False)
# The ledger entry of the inner call currently being dispatched.
_ENTRY: ContextVar[dict | None] = ContextVar("atlas_ledger_entry", default=None)


class GatewayError(RuntimeError):
    pass


# --------------------------------------------------------------- secret refs

def resolve_env_refs(paths: AtlasPaths, refs: dict[str, str]) -> tuple[dict[str, str], list[str]]:
    """Resolve `env:`/`file:`/`keychain:` references. Returns (env, missing names).
    Values are only ever placed in the child-process environment."""
    env: dict[str, str] = {}
    missing: list[str] = []
    for name, ref in (refs or {}).items():
        kind, _, target = str(ref).partition(":")
        value: str | None = None
        try:
            if kind == "env":
                value = os.environ.get(target)
            elif kind == "file":
                p = resolve_user_path(target, paths.home)
                value = p.read_text(encoding="utf-8").rstrip("\r\n") if p.is_file() else None
            elif kind == "keychain":
                proc = subprocess.run([SECURITY_BIN, "find-generic-password", "-s", target, "-w"],
                                      stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                      timeout=15, shell=False, encoding="utf-8")
                value = proc.stdout.rstrip("\r\n") if proc.returncode == 0 else None
        except (OSError, subprocess.SubprocessError, UnicodeDecodeError):
            value = None
        if value:
            env[name] = value
        else:
            missing.append(name)
    return env, missing


def _arg_denial(spec: dict, args: dict) -> str | None:
    for key, pattern in (spec.get("require_args") or {}).items():
        if key in args:
            try:
                ok = isinstance(args[key], str) and re.fullmatch(pattern, args[key]) is not None
            except re.error:
                ok = False
            if not ok:
                return f"argument '{key}' is outside the values the owner allows for this server"
    return None


def _is_hosted(spec: dict) -> bool:
    """HTTP is always hosted; stdio is local only when explicitly declared so."""
    return spec.get("transport") == "http" or (
        spec.get("transport") == "stdio" and spec.get("data_locality") != "local")


def _hosted_agent_denial(name: str, spec: dict, permissions: dict | None) -> str | None:
    if permissions is None:
        return None
    destination = spec.get("url") if spec["transport"] == "http" else f"mcp:{name}"
    if permissions.get("network") != "declared" or destination not in (permissions.get("external_destinations") or []):
        return "agent has no declared network grant for this hosted destination"
    return None


def _authorized_project(paths: AtlasPaths, project_id: str) -> tuple[dict | None, str | None]:
    """Resolve exactly one declared project ID through the workspace policy."""
    try:
        matches = [p for p in config.projects(paths) if p.get("id") == project_id]
        if len(matches) != 1:
            return None, f"project '{project_id}' is missing or ambiguous"
        root = resolve_user_path(matches[0]["path"], paths.home).resolve()
        if not root.is_dir():
            return None, "project root is unavailable"
        resolved, reason = policy.authorize_workspace(paths, root, need_write=False)
        if resolved is None:
            return None, reason
        if resolved.get("id") != project_id or Path(resolved["root"]) != root:
            return None, f"project '{project_id}' does not resolve to its unique authorized root"
        return resolved, None
    except Exception as e:  # broken project policy is default deny
        return None, f"project policy error: {_short(str(e), 120)}"


def _proxy_config(paths: AtlasPaths, name: str, spec: dict, *, project: dict | None = None) -> tuple[dict | None, dict]:
    """Return (MCPConfig server entry | None, public status)."""
    if name in RESERVED_SERVER_NAMES:
        return None, {"status": "not_mounted", "reason": f"'{name}' is a reserved name"}
    if not spec.get("enabled", True):
        return None, {"status": "disabled"}
    exposure = spec.get("exposure", "gateway")
    if exposure != "gateway":
        return None, {"status": "not_mounted", "reason": f"exposure '{exposure}'"}
    if _is_hosted(spec):
        declared = spec.get("project")
        if not declared:
            return None, {"status": "not_mounted", "reason": "hosted server has no owner-declared project binding"}
        if project is None:
            return None, {"status": "not_mounted", "reason": "hosted server requires explicit --project selection"}
        if project.get("_denied"):
            return None, {"status": "not_mounted", "reason": project["_denied"]}
        if declared != project.get("id"):
            return None, {"status": "not_mounted", "reason": "hosted server is bound to a different project"}
        authorized, reason = _authorized_project(paths, declared)
        if authorized is None:
            return None, {"status": "not_mounted", "reason": reason or "project authorization denied"}
        if project != authorized:
            return None, {"status": "not_mounted", "reason": "selected project authorization changed"}
    if spec["transport"] == "stdio":
        if not spec.get("command"):
            return None, {"status": "not_mounted", "reason": "stdio server without command"}
        if fetcher := policy.runtime_download(spec):
            return None, {"status": "not_mounted", "reason": f"'{fetcher}' can download code at launch; install a pinned "
                                                             "version locally and register its path"}
        env, missing = resolve_env_refs(paths, spec.get("env_refs") or {})
        if missing:
            return None, {"status": "credential_missing", "missing": sorted(missing)}
        return {"command": spec["command"], "args": list(spec.get("args") or []), "env": env}, {"status": "mounted"}
    if spec.get("env_refs"):
        return None, {"status": "not_mounted", "reason": "env_refs are not supported for http servers"}
    if not spec.get("url"):
        return None, {"status": "not_mounted", "reason": "http server without url"}
    return {"url": spec["url"], "transport": "http"}, {"status": "mounted"}


# ----------------------------------------------------------- result helpers


def _redact_result(result: Any) -> Any:
    content = getattr(result, "content", None)
    if content is None:
        return result
    new = [c.model_copy(update={"text": redact(c.text)}) if isinstance(c, TextContent) else c for c in content]
    sc = result.structured_content
    return result.model_copy(update={"content": new,
                                     "structured_content": redact_like_text(sc) if sc is not None else None})


def _short(msg: str, n: int = 300) -> str:
    msg = redact(msg)
    return msg if len(msg) <= n else msg[: n - 3] + "..."


@dataclass
class _Batch:
    max_parallel: int
    sem: asyncio.Semaphore
    ledger: list[dict] = field(default_factory=list)
    active: int = 0
    peak: int = 0

    def payload(self, error: str) -> dict:
        for e in self.ledger:
            if e["status"] == "pending":
                e["status"] = "cancelled"
        return {
            "error": error, "code": "execute_failed", "partial": True,
            "note": "Calls listed as 'ok' ran and their side effects stand; their outputs are not repeated here.",
            "calls": self.ledger,
            "succeeded": [e["tool"] for e in self.ledger if e["status"] == "ok"],
            "denied": [e["tool"] for e in self.ledger if e["status"] == "denied"],
            "failed": [e["tool"] for e in self.ledger if e["status"] in ("error", "limit", "cancelled")],
        }


def _check_monty_binary() -> dict[str, Any]:
    """Check whether the pydantic-monty runtime binary is discoverable without leaking paths or crashing."""
    if config.code_mode_binary():
        return {"status": "available"}
    return {
        "status": "binary_missing",
        "detail": "CodeMode sandbox binary 'monty' not found; install pydantic-monty or set MONTY_BIN",
    }


class _LedgerSandbox(MontySandboxProvider):
    """Monty provider that records every sandbox `call_tool()` in the batch
    ledger — including calls refused before policy (unknown/hidden tools,
    call-count limit) that never reach the middleware. Those pre-policy
    refusals are also written to the event log, so a denied attempt is never
    invisible in Activity."""

    audit: Any = None   # callable(tool, reason) set by build(); logs a deny event

    async def run(self, code: str, *, inputs: dict[str, Any] | None = None,
                  external_functions: dict[str, Any] | None = None) -> Any:
        batch = _BATCH.get()
        inner = (external_functions or {}).get("call_tool")
        if batch is not None and inner is not None:
            async def call_tool(*args: Any, **kwargs: Any) -> Any:
                name = args[0] if args else kwargs.get("tool_name")
                entry = {"tool": str(name), "decision": None, "status": "pending"}
                batch.ledger.append(entry)
                token = _ENTRY.set(entry)
                try:
                    res = await inner(*args, **kwargs)
                    entry["status"] = "ok"
                    return res
                except asyncio.CancelledError:
                    entry["status"] = "cancelled"
                    raise
                except Exception as e:  # noqa: BLE001 — recorded, then re-raised to the sandbox
                    msg = str(e)
                    if entry["status"] == "pending":
                        if "Tool call limit exceeded" in msg:
                            entry["status"] = "limit"
                        elif entry["decision"] is None and "Unknown tool" in msg:
                            entry.update(decision="deny", status="denied",
                                         reason="not visible to this session (unknown or denied by policy)")
                            if self.audit is not None:
                                self.audit(str(name), entry["reason"])
                        else:
                            entry["status"] = "error"
                    entry.setdefault("error", _short(msg, 200))
                    raise
                finally:
                    _ENTRY.reset(token)
            external_functions = {**external_functions, "call_tool": call_tool}
        if _check_monty_binary()["status"] != "available":
            raise GatewayError(
                "CodeMode sandbox binary 'monty' not found; install pydantic-monty or set MONTY_BIN "
                "(or switch gateway mode to 'direct'/'search')"
            )
        return await super().run(code, inputs=inputs, external_functions=external_functions)


# ---------------------------------------------------------------- middleware

class AtlasPolicyMiddleware(Middleware):
    def __init__(self, paths: AtlasPaths, *, mode: str, caller: str | None, agent: str | None,
                 agent_grants: list[dict] | None, agent_version: int | None, mounted: dict, code_mode: dict,
                 project: dict | None = None, agent_permissions: dict | None = None):
        self.paths = paths
        self.mode = mode
        self.caller = caller
        self.agent = agent
        self.agent_grants = agent_grants
        self.agent_version = agent_version
        self.mounted = mounted
        self.project = project
        self.agent_permissions = agent_permissions
        self.meta = META_TOOLS[mode]
        self.prefixes = sorted(mounted, key=len, reverse=True)
        self.max_parallel = int(code_mode.get("max_parallel", 4))
        self.max_output_bytes = int(code_mode.get("max_output_bytes", 16384))
        self.last_batch: _Batch | None = None
        self._result_owner = secrets.token_hex(16)
        self._cache: dict[str, tuple] = {}
        self._stamp: tuple | None = None

    # -- naming -------------------------------------------------------------
    def registry_id(self, name: str) -> str | None:
        """`server_tool` -> `server.tool` for mounted servers only."""
        for server in sorted(self.prefixes, key=len, reverse=True):
            if name.startswith(server + "_") and len(name) > len(server) + 1:
                return f"{server}.{name[len(server) + 1:]}"
        return None

    # -- decisions ----------------------------------------------------------
    def _config_stamp(self) -> tuple:
        out = []
        for f in (self.paths.mcp_registry, self.paths.tools_registry, self.paths.config / "policy.yaml",
                  self.paths.config / "projects.yaml"):
            try:
                out.append(f.stat().st_mtime_ns)
            except OSError:
                out.append(None)
        return tuple(out)

    def _hosted_scope(self) -> tuple[dict | None, str | None]:
        if self.project is None:
            return None, "no hosted project was selected"
        current, reason = _authorized_project(self.paths, self.project["id"])
        if current is None:
            return None, f"hosted project authorization changed: {reason}"
        if current["root"] != self.project["root"]:
            return None, "hosted project root changed; reconnect to Atlas"
        if why := self._agent_scope_denial(current):
            return None, why
        return current, None

    def _agent_scope_denial(self, project: dict | None) -> str | None:
        """An agent tied to certain projects may use MCP tools only in a session opened for one of them."""
        if not self.agent:
            return None
        try:
            profile = api.get_agent(self.agent).get("profile") or {}
        except api.AtlasError as e:
            return f"agent scope unavailable: {_short(str(e), 120)}"
        if project is None:
            scope = profile.get("scope") or {}
            if scope.get("availability") == "project" or scope.get("projects"):
                return f"agent '{self.agent}' is project-scoped: start the gateway with --project"
            return None
        return policy.authorize_agent_project(self.agent, profile, project)

    def _discovery_denial(self) -> str | None:
        hosted = {name: spec for name, spec in self.mounted.items() if _is_hosted(spec)}
        if not hosted:
            return None
        _, reason = self._hosted_scope()
        if reason:
            return reason
        registry = config.usable_mcp_servers(self.paths)[0]
        if any(registry.get(name) != spec for name, spec in hosted.items()):
            return "hosted MCP registration changed; reconnect to Atlas"
        if self.agent:
            current = agents.status_of(self.paths, self.agent)
            if not current["invokable"] or current["version"] != self.agent_version:
                return "agent changed or is no longer active; reconnect to Atlas"
        return None

    def decide(self, name: str, *, nested: bool = False) -> tuple[str, str, str | None, str]:
        """(decision, reason, registry id, effect). decision is 'allow' or 'deny'."""
        if name in self.meta:
            if nested:
                return "deny", "meta tools cannot be called from inside a dispatch", None, "meta"
            if name == "execute" and not config.policy(self.paths)["code_mode"].get("enabled", True):
                return "deny", "Code Mode was disabled by policy", None, "meta"
            if reason := self._discovery_denial():
                return "deny", reason, None, "meta"
            return "allow", "discovery/dispatch tool (inner calls are checked)", None, "meta"
        if self.agent:
            current = agents.status_of(self.paths, self.agent)
            if not current["invokable"] or current["version"] != self.agent_version:
                return "deny", "agent changed or is no longer active; reconnect to Atlas", None, "unknown"
            return self._decide_uncached(name)
        if self.project is not None:
            return self._decide_uncached(name)
        stamp = self._config_stamp()
        if stamp != self._stamp:
            self._cache.clear()
            self._stamp = stamp
        if name in self._cache:
            return self._cache[name]
        out = self._decide_uncached(name)
        self._cache[name] = out
        return out

    def _decide_uncached(self, name: str) -> tuple[str, str, str | None, str]:
        if name in ATLAS_TOOL_EFFECTS:
            effect = ATLAS_TOOL_EFFECTS[name]
            if self.agent and (effect != "read" or name in SESSION_PRIVATE_TOOLS):
                return "deny", f"agent-scoped session cannot access {name}", None, effect
            return "allow", f"Atlas tool ({effect}); api enforces its own checks", None, effect
        if name.startswith("atlas_"):
            return "deny", "unknown Atlas tool", None, "destructive"
        tid = self.registry_id(name)
        if tid is None:
            return "deny", "unknown tool (not a mounted registry tool)", None, "destructive"
        try:
            server = tid.split(".", 1)[0]
            current = config.usable_mcp_servers(self.paths)[0].get(server)
            if current != self.mounted[server]:
                return "deny", "MCP registration changed; reconnect to Atlas", tid, "unknown"
            ceiling = "allow"
            if self.agent:
                here = None
                if self.project is not None:
                    here, reason = _authorized_project(self.paths, self.project["id"])
                    if here is None:
                        return "deny", reason or "project authorization denied", tid, "unknown"
                if reason := self._agent_scope_denial(here):
                    return "deny", reason, tid, "unknown"
            if _is_hosted(current):
                if self.project is None or current.get("project") != self.project["id"]:
                    return "deny", "hosted MCP server is not bound to the selected project", tid, "unknown"
                authorized, reason = self._hosted_scope()
                if authorized is None:
                    return "deny", reason, tid, "unknown"
                if reason := _hosted_agent_denial(server, current, self.agent_permissions):
                    return "deny", reason, tid, "unknown"
                if "read_only" in (authorized["access"], self.project["access"]):
                    ceiling = "read_only"
            d = policy.authorize_tool(self.paths, tid, agent_grants=self.agent_grants,
                                      session_ceiling=ceiling, interactive=False)
        except Exception as e:  # noqa: BLE001 — broken config => deny
            return "deny", f"policy error: {_short(str(e), 120)}", tid, "destructive"
        decision = d.decision if d.decision in ("allow", "deny") else "deny"   # 'ask' => deny
        return decision, d.reason, tid, d.layers.get("effect", "destructive")

    def _log(self, name: str, decision: str, reason: str, tid: str | None, in_batch: bool) -> None:
        try:
            events.log_event(self.paths, "mcp.tool", tool=tid or name, gateway_name=name, decision=decision,
                             reason=reason, caller=self.caller, agent=self.agent, mode=self.mode, in_batch=in_batch)
        except OSError:
            pass

    # -- hooks --------------------------------------------------------------
    async def on_call_tool(self, context: MiddlewareContext, call_next: CallNext):
        batch = _BATCH.get()
        if batch is not None and context.message.name not in self.meta:
            async with batch.sem:
                batch.active += 1
                batch.peak = max(batch.peak, batch.active)
                try:
                    return await self._dispatch(context, call_next)
                finally:
                    batch.active -= 1
        return await self._dispatch(context, call_next)

    async def _dispatch(self, context: MiddlewareContext, call_next: CallNext):
        name = context.message.name
        batch = _BATCH.get()
        decision, reason, tid, _effect = self.decide(name, nested=_DISPATCH.get())
        args = context.message.arguments or {}
        if self.agent and name == "atlas_list" and args.get("kind") in {"jobs", "changes"}:
            decision, reason = "deny", "agent-scoped session cannot list owner jobs or changes"
        if self.agent and name == "atlas_result":
            handle = args.get("handle")
            meta = {}
            if isinstance(handle, str) and re.fullmatch(r"r_[a-f0-9]{32}", handle):
                meta = read_json(self.paths.results / f"{handle}.json", {}) or {}
            if meta.get("gateway_owner") != self._result_owner:
                decision, reason = "deny", "result is not owned by this Atlas gateway"
        if decision == "allow" and tid and "." in tid:
            if why := _arg_denial(self.mounted.get(tid.split(".", 1)[0]) or {}, args):
                decision, reason = "deny", why
        entry = _ENTRY.get() if batch is not None else None
        if entry is not None:
            entry["decision"] = decision
        self._log(name, decision, reason, tid, batch is not None)
        if decision != "allow":
            if entry is not None:
                entry.update(status="denied", reason=reason)
            raise ToolError(f"Atlas policy denied '{name}': {reason}")
        if name == "execute" and self.mode == "codemode":
            return await self._execute(context, call_next)
        if name in self.meta:
            token = _DISPATCH.set(True) if name in DISPATCH_TOOLS else None
            try:
                return _redact_result(await call_next(context))
            finally:
                if token is not None:
                    _DISPATCH.reset(token)
        return await self._call_real(context, call_next)

    async def _call_real(self, context: MiddlewareContext, call_next: CallNext):
        try:
            result = await call_next(context)
        except ToolError as e:
            raise ToolError(redact(str(e))) from None
        return _redact_result(result)

    async def _execute(self, context: MiddlewareContext, call_next: CallNext):
        batch = _Batch(max_parallel=self.max_parallel, sem=asyncio.Semaphore(self.max_parallel))
        self.last_batch = batch
        t_batch, t_dispatch = _BATCH.set(batch), _DISPATCH.set(True)
        try:
            result = await call_next(context)
        except Exception as e:  # noqa: BLE001 — every failure becomes a structured partial result
            payload = batch.payload(_short(str(e), 600))
            self._log("execute", "failed", f"{len(payload['succeeded'])} ok, {len(payload['denied'])} denied, "
                      f"{len(payload['failed'])} failed", None, False)
            raise ToolError(json.dumps(payload)) from None
        finally:
            _DISPATCH.reset(t_dispatch)
            _BATCH.reset(t_batch)
        return self._budget(_redact_result(result))

    def _budget(self, result: Any) -> Any:
        texts = [c.text for c in result.content if isinstance(c, TextContent)]
        full = "\n".join(texts) if texts else json.dumps(result.structured_content)
        size = len(full.encode())
        if size <= self.max_output_bytes:
            return result
        handle = self._store_result(redact(full))
        preview = full.encode()[: max(0, self.max_output_bytes - 600)].decode(errors="ignore")
        payload = {"truncated": True, "bytes": size, "handle": handle, "preview": preview,
                   "hint": f"output exceeded {self.max_output_bytes} bytes; read the rest with "
                           f"atlas_result(handle='{handle}', offset=..., limit=...)"}
        return result.model_copy(update={"content": [TextContent(type="text", text=json.dumps(payload))],
                                         "structured_content": None})

    def _store_result(self, text: str) -> str:
        """Same layout as runner results (`r_<hex>.txt` + `.json` meta with
        expiry), so `atlas_result` / `api.result` can page through it."""
        rdir = self.paths.results
        rdir.mkdir(parents=True, exist_ok=True)
        os.chmod(rdir, 0o700)
        handle = "r_" + secrets.token_hex(16)
        try:
            hours = int((config.policy(self.paths).get("results") or {}).get("retention_hours", 72))
        except config.ConfigError:
            hours = 72
        created = datetime.now(timezone.utc)
        atomic_write(rdir / f"{handle}.txt", text, 0o600)
        write_json(rdir / f"{handle}.json", {
            "handle": handle, "job_id": None, "source": "mcp.execute", "caller": self.caller,
            "gateway_owner": self._result_owner,
            "created_at": created.isoformat(timespec="seconds"),
            "expires_at": (created + timedelta(hours=hours)).isoformat(timespec="seconds"),
            "bytes": len(text.encode())}, 0o600)
        return handle

    async def on_list_tools(self, context: MiddlewareContext, call_next: CallNext):
        if self._discovery_denial():
            return []
        tools = await call_next(context)
        return [t for t in tools if self.decide(t.name)[0] == "allow"]

    # Proxied resources/prompts are not exposed (default deny); Atlas has none.
    async def on_list_resources(self, context: MiddlewareContext, call_next: CallNext):
        return []

    async def on_list_resource_templates(self, context: MiddlewareContext, call_next: CallNext):
        return []

    async def on_list_prompts(self, context: MiddlewareContext, call_next: CallNext):
        return []

    async def on_read_resource(self, context: MiddlewareContext, call_next: CallNext):
        self._log(f"resource:{getattr(context.message, 'uri', '?')}", "deny", "resources not exposed", None, False)
        raise ResourceError("Atlas policy: resources are not exposed through the gateway")

    async def on_get_prompt(self, context: MiddlewareContext, call_next: CallNext):
        self._log(f"prompt:{getattr(context.message, 'name', '?')}", "deny", "prompts not exposed", None, False)
        raise PromptError("Atlas policy: prompts are not exposed through the gateway")


# ------------------------------------------------------------ Atlas tools

async def _api(fn_name: str, *args: Any, **kwargs: Any) -> Any:
    fn = getattr(api, fn_name, None)
    if fn is None:
        raise ToolError(f"unavailable: api.{fn_name} is not implemented")
    try:
        return await asyncio.to_thread(fn, *args, **kwargs)
    except api.AtlasError as e:
        raise ToolError(f"{e.code}: {redact(str(e))}") from None
    except ImportError as e:
        raise ToolError(f"unavailable: {_short(str(e), 200)}") from None
    except ToolError:
        raise
    except Exception as e:  # noqa: BLE001
        raise ToolError(f"internal_error: {type(e).__name__}: {_short(str(e), 300)}") from None


async def _sched(fn: Any, *args: Any, **kwargs: Any) -> Any:
    """Run a sched.service function in a thread; same error mapping as `_api`."""
    try:
        return await asyncio.to_thread(fn, *args, **kwargs)
    except api.AtlasError as e:
        raise ToolError(f"{e.code}: {redact(str(e))}") from None
    except ToolError:
        raise
    except Exception as e:  # noqa: BLE001
        raise ToolError(f"internal_error: {type(e).__name__}: {_short(str(e), 300)}") from None


_AGENT_FIELDS = ("slug", "name", "description", "status", "invokable", "reason", "version", "category", "tags")


def _register_atlas_tools(gw: FastMCP, *, caller: str | None, gateway_info: dict,
                          session_id: str | None = None, persist_session: bool = False,
                          binding_scope: str = "gateway_memory") -> None:
    registered: list[str] = []
    # Trusted in-memory lease credentials owned by THIS gateway instance; never returned in model text.
    session_leases: dict[str, str] = {}

    def _canon_cwd(target: str) -> str:
        try:
            return str(Path(target).resolve())
        except OSError:
            return target

    def _bound_token(target: str, explicit: str | None) -> str | None:
        if explicit is not None:
            return explicit
        return session_leases.get(_canon_cwd(target))

    def _bind_result(target: str, res: dict) -> dict:
        out = dict(res)
        issued = out.pop("lease_token", None)
        canon = _canon_cwd(target)
        if issued:
            session_leases[canon] = issued
            out["lease_bound"] = True
            out["lease_binding"] = binding_scope
            if out.get("ownership_status") in (None, "active"):
                out["ownership_status"] = "graceful_transfer_available"
        return out

    def tool(fn):
        effect = ATLAS_TOOL_EFFECTS[fn.__name__]   # unclassified tools fail at build time
        registered.append(fn.__name__)
        gw.tool(fn, annotations={"readOnlyHint": effect == "read", "destructiveHint": effect == "destructive"})
        return fn

    @tool
    async def atlas_status() -> dict:
        """Atlas overview: agents, skills, MCP servers (incl. gateway mount status), pending changes, policy."""
        return {**await _api("status"), "gateway": gateway_info}

    @tool
    async def atlas_list(kind: Literal["agents", "skills", "mcp", "models", "tools", "harnesses", "changes", "jobs"],
                         status: str | None = None) -> dict:
        """List Atlas items of one kind. `status` filters changes (pending/applied/...)."""
        if kind == "agents":
            items = [{k: a.get(k) for k in _AGENT_FIELDS} for a in await _api("list_agents")]
        elif kind == "changes":
            items = await _api("list_changes", status)
        else:
            fn = {"skills": "list_skills", "mcp": "list_mcp", "models": "list_models", "tools": "list_tools",
                  "harnesses": "harnesses", "jobs": "list_jobs"}[kind]
            items = await _api(fn)
        return {"kind": kind, "count": len(items), "items": items}

    @tool
    async def atlas_get_agent(slug: str, instructions: bool = False) -> dict:
        """Get one agent or draft (status, profile; instructions text if requested)."""
        return await _api("get_agent", slug, with_instructions=instructions)

    @tool
    async def atlas_get_skill(skill_id: str, full: bool = False) -> dict:
        """Get a skill's description; full=true includes the SKILL.md body."""
        return await _api("get_skill", skill_id, full=full)

    @tool
    async def atlas_draft_agent(slug: str, name: str, description: str,
                                files: dict[str, str] | None = None) -> dict:
        """Create a private draft agent. `files` maps relative paths (AGENT.md, profile.yaml, ...) to text you wrote."""
        return await _api("create_draft", slug, name=name, description=description, files=files, origin="mcp")

    @tool
    async def atlas_update_draft(slug: str, files: dict[str, str]) -> dict:
        """Write files into an existing draft (relative paths -> text)."""
        return await _api("update_draft", slug, files)

    @tool
    async def atlas_validate_agent(slug: str) -> dict:
        """Run deterministic validation on the staged draft."""
        return await _api("validate_draft", slug)

    @tool
    async def atlas_stage_agent(slug: str, activate: bool = True) -> dict:
        """Stage a validated draft as a change plan; returns the plan and its diff for review."""
        plan = await _api("stage_agent", slug, activate=activate, origin="mcp")
        prev = await _api("preview_change", plan["id"])
        nxt = (f"Owner approval required ({'; '.join(plan['approval_reasons'])}): ask the user to run "
               f"`{api.P().command('changes apply ' + plan['id'])}` in a terminal or approve it in the Atlas GUI."
               if plan.get("requires_owner_approval") else
               f"Low-risk plan: after the user confirms, call atlas_apply_change(change_id='{plan['id']}').")
        return {"plan": plan, "diff": prev.get("diff", ""), "diff_truncated": prev.get("diff_truncated", False),
                "stale": prev.get("stale", False), "next_step": nxt}

    @tool
    async def atlas_apply_change(change_id: str) -> dict:
        """Apply a staged low-risk change. Plans that need owner approval are refused here."""
        try:
            return await _api("apply_change", change_id, channel="mcp", reviewed_id=change_id)
        except ToolError as e:
            if str(e).startswith("approval_required"):
                raise ToolError(f"{e} It cannot be applied over MCP; ask the user to approve it in a terminal "
                                f"(`{api.P().command('changes apply ' + change_id)}`) or in the Atlas GUI.") from None
            raise

    @tool
    async def atlas_load_agent(slug: str, cwd: str | None = None) -> dict:
        """Load an active agent's instructions and skill references into this session (no isolation)."""
        return await _api("load_agent", slug, caller=caller, cwd=cwd or os.getcwd())

    @tool
    async def atlas_resolve(agent: str | None = None, provider: str | None = None, model: str | None = None,
                            mode: Literal["run", "load"] = "run", cwd: str | None = None,
                            worker_policy: dict | None = None) -> dict:
        """Explain which provider/model a run would use under the active worker policy, without running."""
        return await _api("resolve", agent=agent, provider=provider, model=model, caller=caller, mode=mode,
                          cwd=cwd or os.getcwd(), worker_policy=worker_policy)

    @tool
    async def atlas_worker_policy(cwd: str | None = None) -> dict:
        """Show the active effective worker policy (session, project, and default) and enforcement scope."""
        return await _api("get_worker_policy", caller=caller, cwd=cwd or os.getcwd())

    @tool
    async def atlas_set_worker_policy(
        mode: Literal["inherit", "local_only", "fixed_worker", "approved_pool", "direct_only"],
        provider: str | None = None,
        model: str | None = None,
        allowed_workers: list[str] | None = None,
        on_unavailable: Literal["refuse", "ask_leader", "direct_leader"] = "refuse",
    ) -> dict:
        """Set or reset (mode='inherit') this session's worker execution policy. Refused for delegated workers."""
        pol = {
            "mode": mode,
            "provider": provider,
            "model": model,
            "allowed_workers": allowed_workers or [],
            "on_unavailable": on_unavailable,
        }
        return await _api("set_worker_policy", pol, caller=caller, by=caller or "mcp")

    @tool
    async def atlas_run_agent(task: str, agent: str | None = None, cwd: str | None = None,
                              provider: str | None = None, model: str | None = None, readonly: bool = True,
                              wait: bool = True, timeout: int | None = None,
                              worker_policy: dict | None = None, skills: list[str] | None = None) -> dict:
        """Run an isolated worker for a task (optionally as an agent) under the active worker policy.
        `skills` picks among the agent's own skills (default: all; 'a/references/x.md': skill a with only this extra file); `delivery` in the answer says what the worker did not get.
        Process success needs independent acceptance. For bounded repair use CLI run --verify with an explicit --max-repairs. A busy local model is waited for up to 45 seconds if the home's policy allows; `concurrency_limit` means: try again."""
        return await _api("run", agent, task, cwd=cwd or os.getcwd(), provider=provider, model=model,
                          caller=caller, readonly=readonly, wait=wait, timeout=timeout,
                          worker_policy=worker_policy, queue_limit=45, skills=skills)

    @tool
    async def atlas_job(job_id: str) -> dict:
        """Status of a run job."""
        return await _api("job", job_id)

    @tool
    async def atlas_cancel(job_id: str) -> dict:
        """Cancel a running Atlas job."""
        return await _api("cancel", job_id)

    @tool
    async def atlas_result(handle: str, offset: int = 0, limit: int = 20000) -> dict:
        """Read a stored result by handle (paged)."""
        return await _api("result", handle, offset, limit)

    @tool
    async def atlas_project_context(cwd: str | None = None) -> dict:
        """Read the project's .ai/ handoff (information, not authorization)."""
        return await _api("handoff_read", cwd or os.getcwd())

    @tool
    async def atlas_handoff_update(base_version: int, sections: dict[str, str], cwd: str | None = None) -> dict:
        """Update handoff sections; base_version must match the current version."""
        return await _api("handoff_update", cwd or os.getcwd(), base_version, sections, by=caller or "mcp")

    @tool
    async def atlas_handoff_resume(cwd: str | None = None, compact: bool = False) -> dict:
        """Strictly read-only. Use this first when asked to continue previous work (e.g. 'Use Atlas. Continue my previous task.').
        Reconciles authoritative private lease state, live jobs, approvals, deps, git refs and schedules."""
        target = cwd or os.getcwd()
        canon = _canon_cwd(target)
        return await _api("continuity_resume", target, caller=caller or "mcp", compact=compact,
                          session_id=session_id if persist_session else None,
                          bound_token=session_leases.get(canon))

    @tool
    async def atlas_continuity_claim(cwd: str | None = None, owner_id: str | None = None,
                                     lease_token: str | None = None) -> dict:
        """Write operation. Claims an available project lease, accepts a pending handoff addressed to this
        harness without needing a pasted token, or renews an owned lease. Ownership credentials are kept
        inside the trusted Atlas MCP session (never returned in model-visible responses)."""
        target = cwd or os.getcwd()
        canon = _canon_cwd(target)
        eff_tok = _bound_token(target, lease_token)
        try:
            res = await _api("continuity_claim", target, caller=caller or "mcp",
                             owner_id=owner_id, lease_token=eff_tok,
                             session_id=session_id if persist_session else None)
        except ToolError as e:
            if lease_token is None and str(e).startswith("planner_conflict:"):
                session_leases.pop(canon, None)
            raise
        return _bind_result(target, res)

    @tool
    async def atlas_checkpoint(base_version: int, data: dict | None = None, cwd: str | None = None,
                               owner_id: str | None = None, claim: bool = False,
                               lease_token: str | None = None,
                               action: Literal["checkpoint", "verify", "accept", "transfer"] = "checkpoint",
                               task_id: str | None = None, transfer_to: str | None = None,
                               to_owner_id: str | None = None, reason: str = "") -> dict:
        """Write operation for optional .ai/tasks.json continuity (checkpoint, verify, accept, or graceful transfer).
        Ownership credentials are retained automatically by the Atlas MCP session; do NOT pass lease_token manually."""
        target = cwd or os.getcwd()
        canon = _canon_cwd(target)
        actor = caller or "mcp"
        eff_tok = _bound_token(target, lease_token)
        sid = session_id if persist_session else None
        try:
            if action in ("verify", "accept"):
                if not task_id:
                    raise ToolError("task_id is required for action='verify' or 'accept'")
                return await _api("continuity_verify", target, task_id, accept=(action == "accept"), by=actor,
                                  base_version=base_version, lease_token=eff_tok, owner_id=owner_id, session_id=sid)
            if action == "transfer":
                if not transfer_to:
                    raise ToolError("transfer_to is required for action='transfer'")
                res = await _api("continuity_transfer", target, base_version, to_harness=transfer_to,
                                 to_owner_id=to_owner_id, by=actor, owner_id=owner_id,
                                 lease_token=eff_tok, reason=reason, session_id=sid)
                session_leases.pop(canon, None)
                return res
            res = await _api("continuity_checkpoint", target, base_version, data or {},
                             by=actor, owner_id=owner_id, claim=claim, lease_token=eff_tok, session_id=sid)
            return _bind_result(target, res)
        except ToolError as e:
            if lease_token is None and str(e).startswith("planner_conflict:"):
                session_leases.pop(canon, None)
            raise

    @tool
    async def atlas_context_preview(agent: str, skills: list[str] | None = None,
                                    max_bytes: int | None = None, provider: str | None = None,
                                    progressive: bool = True) -> dict:
        """Read-only preview of what a delegated worker would receive for this agent before spending model tokens."""
        res = await _api("preview_delivery", agent, skills=skills, max_bytes=max_bytes,
                         provider=provider, progressive=progressive)
        return {k: v for k, v in res.items() if k != "markdown"}

    @tool
    async def atlas_schedule_list() -> dict:
        """List all schedules with their state, plus scheduler daemon status."""
        return {"schedules": await _sched(service.list_schedules),
                "scheduler": (await _sched(service.status))["daemon"]}

    @tool
    async def atlas_schedule_show(schedule_id: str) -> dict:
        """Show one schedule: definition, activation status, next due times and cursor row."""
        return await _sched(service.show, schedule_id)

    @tool
    async def atlas_schedule_history(schedule_id: str | None = None, execution_id: str | None = None,
                                     limit: int = 20) -> dict:
        """Execution history: one execution by id, else executions of one schedule (newest first)."""
        if execution_id is not None:
            return {"execution": await _sched(service.execution, execution_id)}
        return {"executions": await _sched(service.executions, schedule_id, limit=min(limit, 100))}

    @tool
    async def atlas_stage_schedule(definition: dict, activate: bool = False) -> dict:
        """Stage a schedule. Nothing runs until the owner approves the change in a terminal or the Atlas GUI."""
        return await _sched(service.stage_save, definition, activate=activate)

    if set(registered) != set(ATLAS_TOOL_EFFECTS):
        raise GatewayError(f"Atlas tool classification mismatch: {sorted(set(ATLAS_TOOL_EFFECTS) ^ set(registered))}")


# ------------------------------------------------------------------- build

def build_gateway(*, caller: str | None = None, agent: str | None = None, project: str | None = None, mode: str = "codemode",
                  paths: AtlasPaths | None = None, session_id: str | None = None) -> FastMCP:
    if mode not in MODES:
        raise GatewayError(f"--mode must be one of {MODES}")
    if caller is not None and not CALLER_RE.match(caller):
        raise GatewayError("--caller must be a harness id (lowercase letters, digits, '-', '_')")
    from . import home
    paths = paths or AtlasPaths.from_env()
    try:
        home.require(paths)
    except api.AtlasError as e:
        raise GatewayError(str(e)) from e
    paths.ensure_private_dirs()
    try:
        pol = config.policy(paths)
        registry, bad_servers = config.usable_mcp_servers(paths)
    except ValueError as e:
        raise GatewayError(f"invalid configuration: {_short(str(e))}") from e
    cm = {"max_tool_calls": 30, "timeout_seconds": 60, "max_parallel": 4, "max_output_bytes": 16384,
          "enabled": True, **(pol.get("code_mode") or {})}
    if mode == "codemode" and not cm["enabled"]:
        mode = "search"   # owner disabled Code Mode: fall back to BM25 discovery

    grants = None
    agent_permissions = None
    agent_version = None
    if agent:
        try:
            info = api.get_agent(agent)
        except api.AtlasError as e:
            raise GatewayError(f"--agent {agent}: {e}") from e
        if info.get("status") != "active" or not info.get("invokable"):
            raise GatewayError(f"--agent {agent}: not invokable ({info.get('status')}: {info.get('reason')})")
        agent_permissions = (info.get("profile") or {}).get("permissions") or {}
        grants = list(agent_permissions.get("mcp_tools") or [])
        agent_version = info["version"]

    selected_project = None
    if project:
        selected_project, project_reason = _authorized_project(paths, project)
        if selected_project is None:
            selected_project = {"id": project, "_denied": project_reason or "project authorization denied"}
        elif agent and (why := policy.authorize_agent_project(agent, info.get("profile") or {}, selected_project)):
            selected_project = {"id": project, "_denied": why}

    servers: dict[str, dict] = {n: {"status": "not_mounted", "reason": f"invalid entry in mcp/registry.yaml: {why}"} for n, why in bad_servers.items()}
    proxies: dict[str, dict] = {}
    # Wire names are `<server>_<tool>`. Refuse to start if two registry entries
    # (or an Atlas tool) could map to the same wire name: policy would evaluate
    # one tool while FastMCP dispatches another.
    wire: dict[str, str] = {}
    for name, spec in sorted(registry.items()):
        if "_" in name:
            raise GatewayError(f"MCP server name '{name}' must not contain '_' (ambiguous tool names)")
        for tool in (spec.get("tools") or {}):
            w = f"{name}_{tool}"
            if w in wire or w.startswith("atlas_"):
                raise GatewayError(f"ambiguous tool name '{w}' ({wire.get(w, 'atlas tool namespace')} vs {name}.{tool})")
            wire[w] = f"{name}.{tool}"
    if "atlas" in registry:
        raise GatewayError("MCP server name 'atlas' is reserved")
    for name, spec in sorted(registry.items()):
        if _is_hosted(spec) and (reason := _hosted_agent_denial(name, spec, agent_permissions)):
            servers[name] = {"status": "not_mounted", "reason": reason}
            continue
        cfg, st = _proxy_config(paths, name, spec, project=selected_project)
        servers[name] = st
        if cfg is not None:
            proxies[name] = cfg

    mw = AtlasPolicyMiddleware(paths, mode=mode, caller=caller, agent=agent, agent_grants=grants,
                               agent_version=agent_version, mounted={name: registry[name] for name in proxies},
                               code_mode=cm, project=selected_project if not (selected_project or {}).get("_denied") else None,
                               agent_permissions=agent_permissions)
    _sandbox = _LedgerSandbox(limits={"max_feed_duration_secs": float(cm["timeout_seconds"]),
                                      "max_memory": CODE_MODE_MEMORY_BYTES}) if cm.get("enabled", True) else None
    if _sandbox is not None:
        _sandbox.audit = lambda tool, reason: mw._log(tool, "deny", reason, None, True)
    from . import __version__
    gw = FastMCP("atlas", version=__version__, middleware=[mw],
                 instructions="Atlas: specialist agents, skills and registry MCP tools behind owner policy.")
    env_sid = continuity_lease.env_session_id()
    if session_id:
        gw_session_id = f"explicit:{session_id}"
        persist_session = True
        binding_scope = "session_file"
    elif env_sid:
        gw_session_id = f"env:{env_sid}"
        persist_session = True
        binding_scope = "session_file"
    else:
        gw_session_id = "gw_" + secrets.token_hex(16)
        persist_session = False
        binding_scope = "gateway_memory"
    cm_runtime = _check_monty_binary() if cm.get("enabled", True) else {"status": "disabled", "binary": None}
    gateway_info = {"mode": mode, "caller": caller, "agent": agent,
                    "project": selected_project["id"] if selected_project else None,
                    "continuity_binding": binding_scope, "code_mode_runtime": cm_runtime,
                    "servers": servers}
    _register_atlas_tools(gw, caller=caller, gateway_info=gateway_info,
                          session_id=gw_session_id, persist_session=persist_session,
                          binding_scope=binding_scope)
    for name, cfg in proxies.items():
        gw.mount(create_proxy({"mcpServers": {name: cfg}}, name=f"atlas-proxy-{name}"), namespace=name)

    if mode == "codemode":
        gw.add_transform(CodeMode(
            sandbox_provider=_sandbox,
            discovery_tools=[Search(), GetSchemas()],
            max_tool_calls=int(cm["max_tool_calls"]),
            wall_clock_timeout_secs=float(cm["timeout_seconds"]),
        ))
    elif mode == "search":
        gw.add_transform(BM25SearchTransform(max_results=8))

    events.log_event(paths, "mcp.gateway.start", caller=caller, agent=agent, mode=mode,
                     servers={n: s["status"] for n, s in servers.items()})
    gw.atlas_policy = mw          # for diagnostics/tests
    gw.atlas_info = gateway_info
    return gw


class _RedactingFilter(logging.Filter):
    """stderr logging must not carry secrets or tool payloads from tracebacks."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:  # noqa: BLE001
            msg = str(record.msg)
        if record.exc_info and record.exc_info[1] is not None:
            msg += f" ({type(record.exc_info[1]).__name__}: {record.exc_info[1]})"
        record.msg, record.args = _short(msg, 2000), None
        record.exc_info, record.exc_text = None, None
        return True


def _install_log_redaction() -> None:
    f = _RedactingFilter()
    for lg in (logging.getLogger(), logging.getLogger("fastmcp")):
        for h in lg.handlers:
            h.addFilter(f)


def main(argv: list[str] | None = None) -> int:
    from . import require_platform
    require_platform("atlas-mcp")
    ap = argparse.ArgumentParser(prog="atlas-mcp", description="Atlas MCP gateway (stdio)")
    ap.add_argument("--caller", help="harness id (trusted; written by the Atlas installer)")
    ap.add_argument("--agent", help="scope this session to an active agent's MCP grants")
    ap.add_argument("--project", help="explicit authorized project ID for hosted MCP servers")
    ap.add_argument("--mode", choices=MODES, default="codemode")
    ap.add_argument("--home", help="the Atlas home to use, before $ATLAS_HOME (written by the Atlas installer)")
    args = ap.parse_args(argv)
    _install_log_redaction()
    try:
        if args.home is not None:
            use_home(args.home)
        gw = build_gateway(caller=args.caller, agent=args.agent, project=args.project, mode=args.mode)
    except (GatewayError, PathError) as e:
        print(f"atlas-mcp: {redact(str(e))}", file=sys.stderr)
        return 2
    gw.run(show_banner=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
